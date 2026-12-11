import { reports, type Report, type ReportDepth, type EvidenceStrength, type SectionKind, type Section } from './mock';
import { push, setPath, currentRoute } from './router';
import {
  esc,
  fmtTime,
  state,
  setDepthLocked,
  setDepthUI,
  setStatus,
  scrollBottom,
  usageForModel,
  MODEL_LABEL,
  runMode,
} from './common';
import {
  startRealResearch,
  createResearch,
  resumeRealResearch,
  getRealRun,
  getRealState,
  realAction,
  rateRealRun,
  streamRealFollow,
  deleteRealFollowup,
  type ReportRating,
  type RealReport,
  type RealMetrics,
  type RealRunDetail,
  type RealRunState,
  type StageData,
  type MemorySummary,
  type RealFollowup,
  type HitlEvent,
  type RealProgressData,
} from './realApi';
import { loadRealHistory } from './history';
import { fullReportHtml, reportMarkdown } from './report';
import {
  setAssistantHost,
  mountAssistantInto,
  hideAssistantFab,
  openAssistant,
  askAssistant,
  syncPanelHeight,
  jumpToRef,
} from './assistant';
import { buildStages, buildRealStages, type StageDef } from './stages';
import {
  activeConv,
  todaySpend,
  saveConvs,
  refreshSidebar,
  recordConversation,
  setActiveConv,
  setTodaySpend,
  type Conversation,
} from './store';
import {
  welcomeHtml,
  wordWallHtml,
  msgActionsHtml,
  followAgentHtml,
  cardHtml,
  userMsgHtml,
  followStreamHtml,
} from './views';

/* ================================================================
 * 对话区模块（多 Agent 协同 DAG 的交互与流程引擎）
 * ----------------------------------------------------------------
 * 会话存储见 store.ts，五阶段内容构建见 stages.ts。
 * 本模块只负责：
 * 1. 新建调研页（欢迎态 / 文字墙 / 输入框浮沉）
 * 2. 调研主卡片骨架（顶部 Stepper + 拓扑侧栏 + 文档区 + HITL 面板）
 * 3. 五阶段 DAG 流程引擎（流式执行卡片 + 阶段结果 + 用户审批）
 * 4. 阅读模式 / 消息发送 / 聊天区事件委托
 * ================================================================ */

/* ================================================================
 * 二、新建调研页（欢迎态）
 * ================================================================ */
export function dockComposer(): void {
  const main = document.querySelector<HTMLElement>('.main')!;
  const chat = document.getElementById('chat')!;
  const composer = document.getElementById('composer')!;
  if (composer.parentElement !== main) main.appendChild(composer);
  composer.classList.remove('in-welcome');
  composer.classList.add('hidden');
  chat.classList.remove('welcome-mode');
  document.getElementById('wordWall')?.remove();
}

export function floatComposer(): void {
  const chat = document.getElementById('chat')!;
  const composer = document.getElementById('composer')!;
  composer.classList.remove('hidden');
  composer.classList.add('in-welcome');
  chat.appendChild(composer);
  chat.classList.add('welcome-mode');
  if (!document.getElementById('wordWall')) {
    chat.insertAdjacentHTML('afterbegin', wordWallHtml());
  }
  const input = document.getElementById('input') as HTMLTextAreaElement;
  input.placeholder = '输入你想调研的行业或主题…';
  input.style.height = 'auto';
}

export function showWelcome(suggestions: string[]): void {
  const chat = document.getElementById('chat')!;
  dockComposer();
  chat.innerHTML = welcomeHtml(suggestions);
  floatComposer();
  const main = document.querySelector<HTMLElement>('.main');
  if (main) main.scrollTop = 0;
  hideFollowDock();
  lockPageScroll(false);
  threads.clear();
  activeRuntime = null;
  setActiveConv(null);
  setDepthLocked(false);
  refreshSidebar();
  setStatus('待命中', 'idle');
}

/* ================================================================
 * 四、卡片骨架与运行时
 * ================================================================ */
interface CardRuntime {
  card: HTMLElement;
  report: Report;
  depth: ReportDepth;
  stages: StageDef[];
  /** 当前执行到第几阶段 */
  index: number;
  /** 是否停在审批面板等待用户操作 */
  waiting: boolean;
  /** 五阶段是否已全部完成 */
  finished: boolean;
  /** 卡片线程的最后一个元素（追问消息插在它后面，保证顺序） */
  tail: HTMLElement;
  /** 线程标识，追问消息靠它回查所属报告 */
  threadId: string;
  /** HITL 等待的 resolve */
  hitlResolve: ((v: 'confirmed') => void) | null;
  /** 各阶段容器元素 */
  stageEls: HTMLElement[];
  /** 流式卡片自增 id */
  wcSeq: number;
  /** 该卡片的定时器集合（卸载/重渲染时清理） */
  timers: number[];
  /** 已渲染完成的阶段数（0-5），切换会话后据此续跑 */
  resumeStage: number;
  /** 该阶段的审批是否已确认（区分“停在审批”与“已确认继续”） */
  resumeHitlDone: boolean;
  /** 会话中对应 research 消息的下标（用于持久化进度） */
  researchMsgIndex: number;
  /** 所属会话（进度写回它，而非当前查看的会话） */
  conv: Conversation | null;
  /** 阅读模式下暂存的调研过程 HTML（返回时恢复） */
  savedDocHtml: string;
  /** 文档区当前是否展示完整报告 */
  reportShown: boolean;
  /** 用户输入的调研主题（显示在卡片头部「正在深度调研：」之后） */
  query: string;
  /** 是否真实模式卡片（HITL 走真实后端而非 demo 模拟） */
  real?: boolean;
  /** 真实模式 run_id */
  runId?: string;
  /** 真实模式 HITL 决策回调 */
  realOnDecision?: (decision: 'confirm' | 'retry', feedback: string) => void;
  /** 审批历史（后端阶段历史中的用户确认/打回事件），供「审批历史」弹窗展示 */
  hitlEvents?: HitlEvent[];
  /** 审核通过的规划子任务（trim 后），阶段二据此渲染实时检索任务清单 */
  planSubtasks?: string[];
  /** 阶段二检索来源（「查看来源」弹窗的数据源）与已拒收低质来源数量 */
  sources?: NonNullable<StageData['sources']>;
  sourcesRejected?: number;
  /** 追问历史（后端 followups），供追问栏「历史追问」面板展示 */
  followups?: RealFollowup[];
  /** 「继续追问」选中的历史问答，生成新回答时作为上下文 */
  pendingFollowContext?: string;
}

const runtimes = new WeakMap<HTMLElement, CardRuntime>();
const threads = new Map<string, CardRuntime>();
/** 底部追问栏当前指向的调研卡片 */
let activeRuntime: CardRuntime | null = null;
/** 当前挂载中的活跃卡片（用于窗口尺寸变化时重绘拓扑连线） */
const liveCards = new Set<CardRuntime>();

// 窄屏时拓扑侧栏隐藏导致连线坐标为 0，恢复宽屏后需按实际布局重绘
window.addEventListener('resize', () => {
  for (const rt of liveCards) {
    if (!rt.card.isConnected) liveCards.delete(rt);
    else if (!rt.finished) drawLines(rt);
  }
});

/* ---------------- DOM 访问助手（均限定在本卡片内） ---------------- */
function q<T extends Element>(rt: CardRuntime, sel: string): T | null {
  return rt.card.querySelector<T>(sel);
}

function docArea(rt: CardRuntime): HTMLElement | null {
  return q(rt, '.document-area');
}

function footerBtn(rt: CardRuntime): HTMLButtonElement {
  return q(rt, '.card-footer .btn[data-act="reader"]') as HTMLButtonElement;
}

/** 底部「审批历史」按钮（真实模式完成后可见） */
function hitlHistoryBtn(rt: CardRuntime): HTMLButtonElement | null {
  return q(rt, '.card-footer .btn[data-act="hitl-history"]');
}

function setBanner(rt: CardRuntime, text: string, show = true): void {
  const banner = q(rt, '.collab-status-banner');
  const bt = q(rt, '.banner-text');
  if (banner) banner.classList.toggle('show', show);
  if (bt) bt.textContent = text;
}

type StepState = 'idle' | 'active' | 'waiting' | 'completed';

const STEP_STATE_LABEL: Record<StepState, string> = {
  idle: '待开始',
  active: '进行中',
  waiting: '待确认',
  completed: '已完成',
};

function setStepperState(rt: CardRuntime, i: number, state: StepState): void {
  const el = q(rt, `.stepper-item[data-step="${i}"]`);
  if (!el) return;
  const dot = el.querySelector<HTMLElement>('.stepper-dot');
  const status = el.querySelector<HTMLElement>('.stepper-status');
  const line = q(rt, `.stepper-line[data-line="${i}"]`);
  el.classList.remove('active', 'waiting', 'completed');
  if (status) status.textContent = STEP_STATE_LABEL[state];
  if (state === 'active') {
    el.classList.add('active');
    if (dot) dot.textContent = String(i + 1);
    line?.classList.add('active-line');
  } else if (state === 'waiting') {
    el.classList.add('waiting');
    if (dot) dot.textContent = String(i + 1);
  } else if (state === 'completed') {
    el.classList.add('completed');
    if (dot) dot.textContent = '✓';
    if (line) {
      line.classList.remove('active-line');
      line.classList.add('completed');
    }
  } else {
    if (dot) dot.textContent = String(i + 1);
    line?.classList.remove('active-line', 'completed');
  }
}

type NodeState = 'idle' | 'active' | 'waiting';

function setNodeState(rt: CardRuntime, key: string, text: string, st: NodeState): void {
  const node = q(rt, `.wf-node[data-agent="${key}"]`);
  if (!node) return;
  const statusEl = q(rt, `.wf-status[data-status="${key}"]`);
  node.classList.remove('active', 'waiting');
  if (st === 'active') node.classList.add('active');
  if (st === 'waiting') node.classList.add('waiting');
  if (statusEl) statusEl.textContent = text;
}

function setPathState(rt: CardRuntime, pathId: string, st: 'idle' | 'flowing' | 'waiting'): void {
  const path = q(rt, `#${pathId}`);
  if (!path) return;
  path.classList.remove('active', 'flowing', 'waiting-dashed');
  if (st === 'flowing') {
    path.classList.add('active', 'flowing');
    path.setAttribute('marker-end', 'url(#dag-arrow-active)');
  } else if (st === 'waiting') {
    path.classList.add('waiting-dashed');
    path.setAttribute('marker-end', 'url(#dag-arrow-waiting)');
  } else {
    path.setAttribute('marker-end', 'url(#dag-arrow)');
  }
}

function syncHeader(rt: CardRuntime): void {
  const tag = q(rt, '.header-tag');
  const title = q(rt, '.header-title');
  if (!tag || !title) return;
  if (rt.finished) {
    tag.textContent = 'Report Completed';
    tag.classList.add('success');
    title.innerHTML = `${esc(rt.report.topic)}<span class="header-done">✓ 已完成</span>`;
  } else {
    tag.textContent = 'Multi-Agent Topology';
    tag.classList.remove('success');
    title.innerHTML = `正在深度调研：<span>${esc(rt.query || rt.report.domain)}</span>`;
  }
}

/** 写入卡片底部的生成时间 */
function syncMeta(rt: CardRuntime, time: string): void {
  const el = q(rt, '.card-footer .agent-time');
  if (el) el.textContent = time;
}

/** 流程结束后：绑定助手面板上下文（助手入口只在报告页显示，这里不弹悬浮按钮） */
function showFollowUp(rt: CardRuntime): void {
  activeRuntime = rt;
  bindAssistant(rt);
}

/** 新建 / 首页 / 新一轮调研时收起追问栏 */
function hideFollowDock(): void {
  document.getElementById('followDock')?.classList.add('hidden');
  hideAssistantFab();
}

/* ---------------- 追问历史同步（助手面板读取后端记录） ---------------- */
/** 从后端拉取追问历史，写入运行时状态 */
async function syncFollowHistory(rt: CardRuntime): Promise<void> {
  if (!rt.runId) return;
  const detail = await getRealRun(rt.runId);
  if (!detail || !alive(rt)) return;
  rt.followups = detail.followups || [];
}

/** 供控制台等外部视图查询：当前是否仍有调研在跑 */
export function isResearchRunning(): boolean {
  return activeRuntime !== null && !activeRuntime.finished;
}

/** 供控制台关闭后恢复追问栏（仅当活跃卡片已完成） */
export function restoreFollowDock(): void {
  if (activeRuntime?.finished) showFollowUp(activeRuntime);
}

function openPanel(rt: CardRuntime, hint: string): void {
  const panel = q(rt, '.interaction-panel');
  const title = q(rt, '.interaction-title');
  if (!panel || !title) return;
  title.textContent = hint;
  panel.classList.add('show');
  scrollDoc(rt);
}

function closePanel(rt: CardRuntime): void {
  q(rt, '.interaction-panel')?.classList.remove('show');
}

function scrollDoc(rt: CardRuntime): void {
  const doc = docArea(rt);
  if (doc) doc.scrollTo({ top: doc.scrollHeight, behavior: 'smooth' });
}

/* ================================================================
 * 五、拓扑图绘制 + 流式执行卡片 + HITL
 * ================================================================ */
function sleep(rt: CardRuntime, ms: number): Promise<void> {
  return new Promise((resolve) => {
    const t = window.setTimeout(resolve, ms);
    rt.timers.push(t);
  });
}

function mmss(sec: number): string {
  // 统一入口：所有耗时展示只保留整数秒（后端恢复的 startSec 可能带一位小数，如 7.5）
  const total = Math.max(0, Math.round(sec));
  const m = String(Math.floor(total / 60)).padStart(2, '0');
  const s = String(total % 60).padStart(2, '0');
  return `${m}:${s}`;
}

/** 绘制本卡片拓扑连线（按节点实际位置计算 SVG 路径） */
function drawLines(rt: CardRuntime): void {
  const svg = q(rt, '.workflow-svg');
  const container = q(rt, '.workflow-container');
  if (!svg || !container) return;
  const nodes = {
    m: q(rt, '.wf-node[data-agent="m"]') as HTMLElement,
    s: q(rt, '.wf-node[data-agent="s"]') as HTMLElement,
    w: q(rt, '.wf-node[data-agent="w"]') as HTMLElement,
  };
  const cRect = container.getBoundingClientRect();
  const rect = (el: HTMLElement) => {
    const r = el.getBoundingClientRect();
    return {
      x: r.left - cRect.left, y: r.top - cRect.top, w: r.width, h: r.height,
      cx: r.left - cRect.left + r.width / 2, cy: r.top - cRect.top + r.height / 2,
    };
  };
  const m = rect(nodes.m), s = rect(nodes.s), w = rect(nodes.w);

  /* 线性流水线拓扑：规划 → 检索 → 撰写 */
  const paths = [
    { id: 'path-m-s', d: `M ${m.cx} ${m.y + m.h} L ${s.cx} ${s.y}` },
    { id: 'path-s-w', d: `M ${s.cx} ${s.y + s.h} L ${w.cx} ${w.y}` },
  ];

  svg.innerHTML = `
    <defs>
      <marker id="dag-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#E0DDD5" /></marker>
      <marker id="dag-arrow-active" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="var(--dag-primary)" /></marker>
      <marker id="dag-arrow-waiting" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="var(--dag-warning)" /></marker>
    </defs>
    ${paths.map((p) => `<path id="${p.id}" class="path-line" d="${p.d}" marker-end="url(#dag-arrow)"/>`).join('')}
  `;
}

/** 流式执行卡片：逐条日志 + 进度条 + 实时耗时，完成后转绿 ✓ */
function runWorkCard(rt: CardRuntime, title: string, steps: string[], totalMs: number, container: HTMLElement): Promise<void> {
  return new Promise((resolve) => {
    const uid = `wc-${rt.wcSeq++}`;
    container.insertAdjacentHTML('beforeend', `
      <div class="work-card" data-wc="${uid}">
        <div class="work-head"><div class="dag-spinner" data-el="sp"></div><div class="work-title">${esc(title)}</div><div class="work-elapsed" data-el="t">00:00</div></div>
        <div class="work-progress"><div class="work-progress-fill" data-el="p"></div></div>
        <div class="work-log" data-el="l"></div>
      </div>
    `);
    const card = container.querySelector<HTMLElement>(`[data-wc="${uid}"]`)!;
    const logEl = card.querySelector<HTMLElement>('[data-el="l"]')!;
    const progEl = card.querySelector<HTMLElement>('[data-el="p"]')!;
    const timeEl = card.querySelector<HTMLElement>('[data-el="t"]')!;
    scrollDoc(rt);

    const start = Date.now();
    const tick = window.setInterval(() => {
      if (!rt.card.isConnected) { window.clearInterval(tick); return; }
      timeEl.textContent = mmss(Math.floor((Date.now() - start) / 1000));
    }, 500);
    rt.timers.push(tick);

    const stepMs = totalMs / (steps.length + 1);
    let i = 0;
    const emit = () => {
      if (!rt.card.isConnected) return;
      if (i >= steps.length) return;
      const elapsed = mmss(Math.floor((Date.now() - start) / 1000));
      logEl.insertAdjacentHTML('beforeend', `<div class="log-line"><span class="log-time">[${elapsed}]</span>${steps[i]}</div>`);
      progEl.style.width = `${Math.round(((i + 1) / (steps.length + 1)) * 100)}%`;
      i++;
      scrollDoc(rt);
      const t = window.setTimeout(emit, stepMs);
      rt.timers.push(t);
    };
    const t0 = window.setTimeout(emit, stepMs);
    rt.timers.push(t0);

    const done = window.setTimeout(() => {
      window.clearInterval(tick);
      if (!rt.card.isConnected) { resolve(); return; }
      progEl.style.width = '100%';
      card.classList.add('done');
      const sp = card.querySelector('[data-el="sp"]');
      if (sp) sp.outerHTML = '<div class="work-check">✓</div>';
      resolve();
    }, totalMs);
    rt.timers.push(done);
  });
}

/** HITL：弹出审批面板，等待用户「确认」 */
function waitForHuman(rt: CardRuntime, hint: string): Promise<'confirmed'> {
  openPanel(rt, hint);
  return new Promise((resolve) => { rt.hitlResolve = resolve; });
}

function handleConfirm(rt: CardRuntime): void {
  if (rt.real) {
    rt.realOnDecision?.('confirm', '');
    return;
  }
  if (!rt.hitlResolve) return;
  closePanel(rt);
  const r = rt.hitlResolve;
  rt.hitlResolve = null;
  r('confirmed');
}

/** 人工干预记录块：把用户填的修改意见持久显示在阶段区（可回看，不随重算消失） */
function feedbackNoteHtml(label: string, feedback: string): string {
  return `<div class="hitl-note-block">
    <div class="hitl-note-head">人工干预 · ${esc(label)}修改意见</div>
    <div class="hitl-note-text">${esc(feedback || '（未填写具体意见，按默认策略重做）')}</div>
  </div>`;
}

/** 把人工干预记录插到阶段标题下方（重做后新内容会追加在它下面） */
function insertFeedbackNote(rt: CardRuntime, i: number, label: string, feedback: string): void {
  const el = rt.stageEls[i];
  if (!el) return;
  const head = el.querySelector('.doc-h2');
  const html = feedbackNoteHtml(label, feedback);
  if (head) head.insertAdjacentHTML('afterend', html);
  else el.insertAdjacentHTML('afterbegin', html);
}

/** 打回重写：暂存当前阶段内容，覆盖 Loading，重算后恢复并再次等待确认 */
async function handleRetry(rt: CardRuntime): Promise<void> {
  if (rt.real) {
    const input = q(rt, '.interaction-input') as HTMLInputElement | null;
    const feedback = (input?.value ?? '').trim();
    if (input) input.value = '';
    rt.realOnDecision?.('retry', feedback);
    return;
  }
  if (!rt.hitlResolve) return;
  const input = q(rt, '.interaction-input') as HTMLInputElement | null;
  const feedback = (input?.value ?? '').trim();
  if (input) input.value = '';
  closePanel(rt);

  const stageEl = rt.stageEls[rt.index];
  if (!stageEl) return;
  const current = stageEl.innerHTML;
  stageEl.innerHTML = `
    <div class="doc-text" style="color:var(--dag-warning);font-size:13px;border-left:2px solid var(--dag-warning);padding-left:10px;margin-bottom:16px;">
      <em>收到指令：“${esc(feedback || '重新处理')}”。Agent 正在重算...</em>
    </div>
    <div class="loading-bar-container"><div class="loading-bar"></div><div class="loading-bar short"></div></div>`;
  scrollDoc(rt);

  await sleep(rt, 2000);
  if (!rt.card.isConnected) return;

  stageEl.innerHTML = current;
  // 保留用户填的意见（重算结束后仍可回看）
  insertFeedbackNote(rt, rt.index, `第 ${rt.index + 1} 阶段`, feedback);
  openPanel(rt, '已重新生成，请确认，或继续输入修改意见。');
}

/* ================================================================
 * 六、五阶段 DAG 流程引擎
 * ================================================================ */
function alive(rt: CardRuntime): boolean {
  return rt.card.isConnected;
}

function startStage(rt: CardRuntime, i: number): HTMLElement {
  const doc = docArea(rt)!;
  doc.insertAdjacentHTML('beforeend', `<div class="doc-content" data-stage="${i}"><div class="doc-h2">${esc(rt.stages[i].title)}</div></div>`);
  const el = q(rt, `.doc-content[data-stage="${i}"]`) as HTMLElement;
  rt.stageEls[i] = el;
  rt.index = i;
  scrollDoc(rt);
  return el;
}

/** 恢复已完成阶段：只渲染标题 + 结果摘要（无执行卡片动画） */
function restoreStage(rt: CardRuntime, i: number): void {
  const el = startStage(rt, i);
  el.insertAdjacentHTML('beforeend', rt.stages[i].result);
}

/** 把进度写回所属会话的 research 消息（切换会话后可续跑） */
function saveStageProgress(rt: CardRuntime, n: number, hitlDone: boolean): void {
  rt.resumeStage = n;
  rt.resumeHitlDone = hitlDone;
  const m = rt.conv?.messages[rt.researchMsgIndex];
  if (m?.type === 'research') {
    m.stage = n;
    m.hitlDone = hitlDone;
    saveConvs();
  }
}

const HITL_BANNERS = [
  '任务计划已生成，等待用户审批...',
  '数据检索完毕，等待用户审批...',
  '深度分析完毕，等待用户审批...',
];

/** 停在某阶段审批点：置 waiting 态并弹出审批面板 */
function enterHitl(rt: CardRuntime, i: number): Promise<'confirmed'> {
  setStepperState(rt, i, 'waiting');
  if (i === 0) {
    setNodeState(rt, 'm', '等待审批', 'waiting');
    setNodeState(rt, 's', '暂停等待', 'waiting');
    setNodeState(rt, 'a', '暂停等待', 'waiting');
    setPathState(rt, 'path-m-s', 'waiting');
    setPathState(rt, 'path-m-a', 'waiting');
  } else {
    setNodeState(rt, 'a', '等待审批', 'waiting');
  }
  setBanner(rt, HITL_BANNERS[i]);
  setStatus('等待用户审批', 'idle');
  return waitForHuman(rt, rt.stages[i].hitl!);
}

/** 执行第 i 阶段：横幅 / 节点状态 / 流式卡片 / 结果摘要 */
async function runStage(rt: CardRuntime, i: number): Promise<void> {
  setStepperState(rt, i, 'active');
  const st = rt.stages[i];

  /* 简单模式：三阶段轻量管线的编排 */
  if (rt.depth === 'simple') {
    if (i === 0) {
      setStatus('规划与检索…', 'busy');
      setBanner(rt, 'Master 快速拆解任务，Scout 同步检索...');
      setNodeState(rt, 'm', '规划中...', 'active');
      const el = startStage(rt, 0);
      await runWorkCard(rt, st.cards[0].title, st.cards[0].logs, st.cards[0].ms, el);
      if (!alive(rt)) return;
      setBanner(rt, '计划就绪，Scout 正在检索关键数据...');
      setPathState(rt, 'path-m-s', 'flowing');
      setNodeState(rt, 'm', '计划就绪', 'idle');
      setNodeState(rt, 's', '检索中...', 'active');
      await runWorkCard(rt, st.cards[1].title, st.cards[1].logs, st.cards[1].ms, el);
      if (!alive(rt)) return;
      el.insertAdjacentHTML('beforeend', st.result);
      scrollDoc(rt);
      setPathState(rt, 'path-m-s', 'idle');
      setNodeState(rt, 's', '检索完成', 'idle');
      await sleep(rt, 600);
      return;
    }
    if (i === 1) {
      setStatus('速览分析…', 'busy');
      setBanner(rt, 'Scout 数据交给 Analyst，开始速览分析...');
      setPathState(rt, 'path-s-a', 'flowing');
      setNodeState(rt, 'a', '速览分析...', 'active');
      const el = startStage(rt, 1);
      await runWorkCard(rt, st.cards[0].title, st.cards[0].logs, st.cards[0].ms, el);
      if (!alive(rt)) return;
      el.insertAdjacentHTML('beforeend', st.result);
      scrollDoc(rt);
      setPathState(rt, 'path-s-a', 'idle');
      setNodeState(rt, 'a', '分析完成', 'idle');
      return;
    }
    // i === 2
    setStatus('核验与报告…', 'busy');
    setBanner(rt, 'Analyst 结论交由 Critic 快速核验...');
    setPathState(rt, 'path-a-c', 'flowing');
    setNodeState(rt, 'c', '快速核验...', 'active');
    const el = startStage(rt, 2);
    await runWorkCard(rt, st.cards[0].title, st.cards[0].logs, st.cards[0].ms, el);
    if (!alive(rt)) return;
    setBanner(rt, '核验通过，Master 正在整合报告...');
    setPathState(rt, 'path-a-c', 'idle');
    setPathState(rt, 'path-c-m', 'flowing');
    setNodeState(rt, 'c', '核验通过', 'idle');
    setNodeState(rt, 'm', '排版中...', 'active');
    await runWorkCard(rt, st.cards[1].title, st.cards[1].logs, st.cards[1].ms, el);
    if (!alive(rt)) return;
    el.insertAdjacentHTML('beforeend', st.result);
    scrollDoc(rt);
    setPathState(rt, 'path-c-m', 'idle');
    await sleep(rt, 800);
    return;
  }

  if (i === 0) {
    setBanner(rt, '系统初始化，Master 正在拆解调研任务...');
    setNodeState(rt, 'm', '正在拆解任务...', 'active');
    const el = startStage(rt, 0);
    await runWorkCard(rt, st.cards[0].title, st.cards[0].logs, st.cards[0].ms, el);
    if (!alive(rt)) return;
    el.insertAdjacentHTML('beforeend', st.result);
    scrollDoc(rt);
    await sleep(rt, 800);
    if (!alive(rt)) return;
    setBanner(rt, 'Master 分析完毕，正在将任务分发给下游 Agent...');
    setNodeState(rt, 'm', '正在分发任务...', 'active');
    setPathState(rt, 'path-m-s', 'flowing');
    setPathState(rt, 'path-m-a', 'flowing');
    setNodeState(rt, 's', '接收任务...', 'active');
    setNodeState(rt, 'a', '接收任务...', 'active');
    await sleep(rt, 1500);
    return;
  }

  if (i === 1) {
    setBanner(rt, '用户已确认。Scout 正在全速检索数据...');
    setStatus('数据检索…', 'busy');
    setPathState(rt, 'path-m-s', 'flowing');
    setPathState(rt, 'path-m-a', 'idle');
    setNodeState(rt, 'm', '执行中', 'idle');
    setNodeState(rt, 's', '检索中...', 'active');
    setNodeState(rt, 'a', '待命', 'idle');
    const el = startStage(rt, 1);
    await runWorkCard(rt, st.cards[0].title, st.cards[0].logs, st.cards[0].ms, el);
    if (!alive(rt)) return;

    setBanner(rt, 'Scout 检索完成，正将数据传给 Analyst...');
    setPathState(rt, 'path-m-s', 'idle');
    setPathState(rt, 'path-s-a', 'flowing');
    setNodeState(rt, 's', '交接完成', 'idle');
    setNodeState(rt, 'a', '整理数据...', 'active');
    await runWorkCard(rt, st.cards[1].title, st.cards[1].logs, st.cards[1].ms, el);
    if (!alive(rt)) return;

    el.insertAdjacentHTML('beforeend', st.result);
    scrollDoc(rt);
    setPathState(rt, 'path-s-a', 'idle');
    return;
  }

  if (i === 2) {
    setBanner(rt, '用户已确认。Analyst 正在构建 SWOT 模型...');
    setStatus('深度分析…', 'busy');
    setNodeState(rt, 'a', '分析中...', 'active');
    const el = startStage(rt, 2);
    await runWorkCard(rt, st.cards[0].title, st.cards[0].logs, st.cards[0].ms, el);
    if (!alive(rt)) return;
    el.insertAdjacentHTML('beforeend', st.result);
    scrollDoc(rt);
    return;
  }

  if (i === 3) {
    setBanner(rt, '用户已确认。Analyst 提交结论，Critic 正在审查逻辑...');
    setStatus('交叉审查…', 'busy');
    setPathState(rt, 'path-a-c', 'flowing');
    setNodeState(rt, 'c', '正在寻找漏洞...', 'active');
    setNodeState(rt, 'a', '待命', 'idle');
    const el = startStage(rt, 3);
    await runWorkCard(rt, st.cards[0].title, st.cards[0].logs, st.cards[0].ms, el);
    if (!alive(rt)) return;
    el.insertAdjacentHTML('beforeend', st.result);
    scrollDoc(rt);
    setBanner(rt, 'Critic 审查完毕，已抄送 Master...');
    setPathState(rt, 'path-a-c', 'idle');
    setPathState(rt, 'path-c-m', 'flowing');
    setNodeState(rt, 'c', '审查完毕', 'idle');
    setNodeState(rt, 'm', '接收反馈', 'active');
    await sleep(rt, 1500);
    return;
  }

  // i === 4
  setBanner(rt, 'Master 正在整合最终报告...');
  setStatus('生成报告…', 'busy');
  setPathState(rt, 'path-c-m', 'idle');
  setNodeState(rt, 'm', '排版中...', 'active');
  const el = startStage(rt, 4);
  await runWorkCard(rt, st.cards[0].title, st.cards[0].logs, st.cards[0].ms, el);
  if (!alive(rt)) return;
  el.insertAdjacentHTML('beforeend', st.result);
  scrollDoc(rt);
  await sleep(rt, 1000);
}

async function runDag(rt: CardRuntime): Promise<void> {
  drawLines(rt);
  const n = rt.stages.length;
  for (let i = 0; i < n; i++) setStepperState(rt, i, 'idle');

  // 恢复此前已完成的阶段（切换会话后回来续跑）；旧数据按新阶段数裁剪
  const from = Math.min(rt.resumeStage, n);
  for (let k = 0; k < from; k++) {
    restoreStage(rt, k);
    setStepperState(rt, k, 'completed');
  }
  if (from > 0) markNodesDone(rt);

  // 上次停在审批点：直接恢复审批面板，不重跑已完成阶段
  if (from >= 1 && from < n && rt.stages[from - 1].hitl && !rt.resumeHitlDone) {
    await enterHitl(rt, from - 1);
    if (!alive(rt)) return;
    saveStageProgress(rt, from, true);
  }

  for (let i = from; i < n; i++) {
    await runStage(rt, i);
    if (!alive(rt)) return;

    const hitl = rt.stages[i].hitl;
    saveStageProgress(rt, i + 1, false);
    if (hitl) {
      await enterHitl(rt, i);
      if (!alive(rt)) return;
      saveStageProgress(rt, i + 1, true);
    }
    setStepperState(rt, i, 'completed');
  }

  finishCard(rt);
}

function finishCard(rt: CardRuntime): void {
  rt.finished = true;
  rt.waiting = false;
  saveStageProgress(rt, 5, true);
  setStepperState(rt, rt.stages.length - 1, 'completed');
  setBanner(rt, '', false);
  setNodeState(rt, 'm', '生成完毕', 'idle');
  closePanel(rt);
  const btn = footerBtn(rt);
  if (btn) {
    btn.className = 'btn btn-ready';
    btn.textContent = '阅读完整报告';
  }
  syncHeader(rt);
  syncMeta(rt, fmtTime(new Date()));
  if (activeRuntime === rt) {
    lockPageScroll(false);
    showFollowUp(rt);
  }
  setStatus('已完成', 'ok');
  scrollDoc(rt);
}

/* ---------------- 阅读模式（卡片内切换：调研过程 <-> 完整报告） ---------------- */

/* ---------------- 独立报告页（路由 /report/:id） ---------------- */

/** 文件名安全化：去掉 Windows/URL 非法字符，并限制长度。 */
function safeFileName(name: string): string {
  const cleaned = name
    .replace(/[\\/:*?"<>|\r\n]+/g, '_')
    .replace(/\s+/g, ' ')
    .trim();
  return cleaned.slice(0, 60) || '报告';
}

/** 触发浏览器下载一段文本（不依赖后端接口）。 */
function downloadTextFile(name: string, text: string, mime: string): void {
  const url = URL.createObjectURL(new Blob([text], { type: `${mime};charset=utf-8` }));
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/**
 * 渲染独立报告页：从后端取回报告整页展示，不依赖卡片内存态。
 * 价值：URL 可分享、刷新直达、浏览器前进后退可用。
 * 顶栏左侧是标题，右侧是导出与返回操作。
 */
export async function openReportPage(runId: string): Promise<void> {
  const chat = document.getElementById('chat')!;
  // 复用路由铺好的骨架，避免「骨架 → 整块替换」的二次跳变
  if (!chat.querySelector('[data-view="report"]')) chat.innerHTML = '';
  const host = chat.querySelector<HTMLElement>('[data-view="report"]') ?? document.createElement('div');
  if (!host.isConnected) {
    host.dataset.view = 'report';
    chat.appendChild(host);
  }
  const detail = await getRealRun(runId);
  if (!detail?.report) {
    host.innerHTML =
      '<div class="research-card"><div class="main-card"><div class="document-area" style="padding:24px;color:var(--ink-dim);">报告不存在或尚未生成完成。</div></div></div>';
    setStatus('报告不可用', 'idle');
    setAssistantHost(null);   // 报告不可用：助手按钮也应隐藏
    return;
  }
  const depth: ReportDepth = detail.depth === 'simple' ? 'simple' : 'deep';
  const mapped = mapRealReport(
    runId, detail.report.topic || '真实调研', depth, detail.report, detail.plan, detail.outline,
  );
  let body: string;
  try {
    body = fullReportHtml(mapped, depth);
  } catch (err) {
    console.error('[openReportPage] 报告渲染失败', err);
    body = `<div class="report-render-error" style="padding:40px;color:#b04a3a;">报告渲染失败：${esc(String((err as Error)?.message ?? err))}</div>`;
  }
  host.innerHTML = `
    <div class="research-card" data-report-page="${esc(runId)}">
      <div class="main-card">
        <div class="report-page-bar">
          ${ratingBarHtml(detail.rating || null)}
          <div class="report-page-actions">
            <button class="back-btn" data-act="export-md" title="下载 Markdown 文件">
              <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path><polyline points="14 2 14 8 20 8"></polyline><line x1="16" y1="13" x2="8" y2="13"></line><line x1="16" y1="17" x2="8" y2="17"></line></svg>
              导出 MD
            </button>
            <button class="back-btn" data-act="export-pdf" title="在打印对话框中选择「另存为 PDF」">
              <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9V2h12v7"></path><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"></path><rect x="6" y="14" width="12" height="8"></rect></svg>
              导出 PDF
            </button>
            <button class="back-btn back-primary" data-act="back-to-research">
              <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="19" y1="12" x2="5" y2="12"></line><polyline points="12 19 5 12 12 5"></polyline></svg>
              返回调研过程
            </button>
          </div>
        </div>
        <div class="document-area">${body}</div>
      </div>
    </div>
    <div class="ai-layer" id="aiLayer"></div>`;
  const baseName = `${safeFileName(mapped.topic || '调研报告')}-${runId}`;
  host.querySelector('[data-act="export-md"]')?.addEventListener('click', () => {
    downloadTextFile(`${baseName}.md`, reportMarkdown(mapped, depth), 'text/markdown');
    setStatus('已导出 Markdown', 'ok');
  });
  host.querySelector('[data-act="export-pdf"]')?.addEventListener('click', () => {
    window.print();
  });
  host.querySelector('[data-act="back-to-research"]')?.addEventListener('click', () => {
    push({ name: 'research', id: runId });
  });
  bindRatingBar(host, runId);
  // 摘要内的参考角标：跳转到文末参考资料列表对应条目
  host.querySelector('.document-area')?.addEventListener('click', (e) => {
    const ref = (e.target as HTMLElement).closest<HTMLElement>('[data-ai-ref]');
    if (!ref) return;
    e.preventDefault();                              // 阻止改 hash，避免干扰 SPA 路由
    jumpToRef(ref.dataset.aiRef ?? '');
  });
  // 助手与报告页绑定：直接访问/刷新也能看到入口并正常追问
  bindAssistantForReport(runId, mapped);
  const layer = host.querySelector<HTMLElement>('#aiLayer');
  if (layer) mountAssistantInto(layer);
  syncPanelHeight();
  setStatus('报告阅读', 'ok');
}

/** 报告质量评价栏：好 / 一般 / 差，点击即写库并高亮当前选择。 */
function ratingBarHtml(current: string | null): string {
  const opts: { key: ReportRating; emoji: string; text: string }[] = [
    { key: 'bad', emoji: '😞', text: '差' },
    { key: 'normal', emoji: '😐', text: '一般' },
    { key: 'good', emoji: '😄', text: '好' },
  ];
  const btns = opts
    .map(
      (o) =>
        `<button class="rate-btn${current === o.key ? ' is-active' : ''}" data-rate="${o.key}">` +
        `<span class="rate-emoji">${o.emoji}</span>${o.text}</button>`,
    )
    .join('');
  return `<div class="report-rate"><span class="report-rate-label">报告质量</span><div class="rate-group">${btns}</div></div>`;
}

/** 评价提交成功后，全屏播放对应档位的巨型 emoji 动画（非阻塞、播完自动清理）。 */
function playRateEmojiBurst(rating: ReportRating): void {
  const emojiMap: Record<ReportRating, string> = { bad: '😞', normal: '😐', good: '😄' };
  const emoji = emojiMap[rating] || '😄';
  const particleMap: Record<ReportRating, string[]> = {
    bad: ['😭', '💧'],
    normal: ['🤔', '💭'],
    good: ['🎉', '✨'],
  };
  const particles = particleMap[rating] || particleMap.good;
  const layer = document.createElement('div');
  layer.className = 'rate-burst';
  const main = document.createElement('div');
  main.className = 'rate-burst-emoji';
  main.textContent = emoji;
  layer.appendChild(main);
  const count = 8;
  for (let i = 0; i < count; i += 1) {
    const p = document.createElement('div');
    p.className = 'rate-burst-particle';
    p.textContent = particles[i % particles.length];
    const angle = (Math.PI * 2 * i) / count + Math.random() * 0.4;
    const dist = 28 + Math.random() * 18;
    p.style.left = '50%';
    p.style.top = '50%';
    p.style.setProperty('--dx', `${Math.cos(angle) * dist}vw`);
    p.style.setProperty('--dy', `${Math.sin(angle) * dist}vh`);
    p.style.animationDelay = `${Math.random() * 0.12}s`;
    layer.appendChild(p);
  }
  document.body.appendChild(layer);
  window.setTimeout(() => layer.remove(), 1300);
}

/** 绑定评价按钮：点击后调用后端写库，成功则刷新高亮与状态提示。 */
function bindRatingBar(root: HTMLElement, runId: string): void {
  const bar = root.querySelector<HTMLElement>('.report-rate');
  if (!bar) return;
  bar.addEventListener('click', async (e) => {
    const btn = (e.target as HTMLElement).closest<HTMLElement>('[data-rate]');
    if (!btn) return;
    const rating = btn.dataset.rate as ReportRating | undefined;
    if (!rating) return;
    bar.classList.add('is-submitting');
    const res = await rateRealRun(runId, rating);
    bar.classList.remove('is-submitting');
    if (!res) {
      setStatus('评价提交失败', 'idle');
      return;
    }
    const target = bar.querySelector<HTMLElement>(`[data-rate="${res.rating}"]`);
    if (target) {
      bar.querySelectorAll('.rate-btn').forEach((el) => el.classList.remove('is-active'));
      target.classList.add('is-active');
    }
    playRateEmojiBurst(res.rating as ReportRating);
    setStatus('已提交评价', 'ok');
  });
}

function enterReader(rt: CardRuntime): void {
  if (!rt.finished) return;
  // 真实模式：跳独立报告页（URL 可分享、可刷新直达）
  if (rt.real && rt.runId) {
    push({ name: 'report', id: rt.runId });
    return;
  }
  rt.card.classList.add('reader-mode');
  closePanel(rt);
  const doc = docArea(rt);
  if (doc) {
    if (!rt.reportShown) {
      rt.savedDocHtml = doc.innerHTML;
      try {
        doc.innerHTML = fullReportHtml(rt.report, rt.depth);
      } catch (err) {
        console.error('[enterReader] 报告渲染失败', err);
        doc.innerHTML = `<div class="report-render-error" style="padding:40px;color:#b04a3a;">报告渲染失败：${esc(String((err as Error)?.message ?? err))}</div>`;
      }
      rt.reportShown = true;
    }
    window.setTimeout(() => doc.scrollTo({ top: 0 }), 260);
  }
  setStatus('阅读模式', 'ok');
}

function exitReader(rt: CardRuntime): void {
  // 真实模式：报告是独立路由，返回即回到调研过程路由（已在调研路由则不重复渲染）
  if (rt.real && rt.runId) {
    const cur = currentRoute();
    if (cur.name === 'research' && cur.id === rt.runId) return;
    push({ name: 'research', id: rt.runId });
    return;
  }
  rt.card.classList.remove('reader-mode');
  const doc = docArea(rt);
  if (doc && rt.reportShown) {
    doc.innerHTML = rt.savedDocHtml ?? '';
    rt.reportShown = false;
    rt.stageEls = rt.stages.map((_, i) => q(rt, `.doc-content[data-stage="${i}"]`) as HTMLElement);
  }
  window.setTimeout(() => scrollDoc(rt), 260);
  setStatus('已完成', 'ok');
}

/* ---------------- toast ---------------- */
let toastTimer: number | undefined;

function toast(text: string): void {
  let t = document.getElementById('toast');
  if (!t) {
    t = document.createElement('div');
    t.id = 'toast';
    document.body.appendChild(t);
  }
  t.textContent = text;
  t.classList.add('show');
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => t!.classList.remove('show'), 1600);
}

/* ---------------- 挂载卡片 ---------------- */
interface MountOpts {
  /** 已完成阶段数（0-5），>0 且 <5 时从该处续跑 */
  stage?: number;
  hitlDone?: boolean;
  /** 所属会话与 research 消息下标（进度持久化目标） */
  conv?: Conversation | null;
  msgIndex?: number;
  /** 用户输入的调研主题（卡片头部展示用，缺省回退到行业域） */
  query?: string;
}

function mountCard(report: Report, depth: ReportDepth, finished: boolean, metaTime?: string, opts: MountOpts = {}): CardRuntime {
  const chat = document.getElementById('chat')!;
  const id = `${report.id}-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
  chat.insertAdjacentHTML('beforeend', cardHtml(id, report, depth, opts.query));
  const card = chat.querySelector<HTMLElement>(`.research-card[data-card="${id}"]`)!;
  const resumeStage = Math.min(Math.max(opts.stage ?? 0, 0), 5);
  const rt: CardRuntime = {
    card, report, depth, stages: buildStages(report, depth), index: 0, waiting: false, finished: false,
    tail: card, threadId: id, hitlResolve: null, stageEls: [], wcSeq: 0, timers: [],
    resumeStage, resumeHitlDone: opts.hitlDone ?? false,
    researchMsgIndex: opts.msgIndex ?? -1, conv: opts.conv ?? null,
    savedDocHtml: '', reportShown: false, query: opts.query ?? '',
  };
  runtimes.set(card, rt);
  threads.set(id, rt);
  liveCards.add(rt);
  activeRuntime = rt;

  if (finished || resumeStage >= 5) {
    renderDone(rt, metaTime);
  } else {
    /* 调研未完成（含断点续跑）：收起追问栏并锁定整页滚动，报告生成后由 finishCard 解锁 */
    hideFollowDock();
    lockPageScroll(true);
    window.setTimeout(() => runDag(rt), 300);
  }
  return rt;
}

/** 回放 / 续跑恢复时，把四个 Agent 节点标为已完成态（避免显示「待命」） */
function markNodesDone(rt: CardRuntime): void {
  setNodeState(rt, 's', '检索完成', 'idle');
  setNodeState(rt, 'a', '分析完成', 'idle');
  setNodeState(rt, 'c', rt.depth === 'simple' ? '核验通过' : '审查完毕', 'idle');
  setNodeState(rt, 'm', '生成完毕', 'idle');
}

/** 回放：直接渲染为全部完成态（拓扑 + 五阶段结果） */
function renderDone(rt: CardRuntime, metaTime?: string): void {
  drawLines(rt);
  const doc = docArea(rt);
  if (!doc) return;
  const h1 = `<div class="doc-content"><div class="doc-h1">${esc(rt.report.topic)}深度洞察</div></div>`;
  doc.innerHTML = h1 + rt.stages.map((st, i) =>
    `<div class="doc-content" data-stage="${i}"><div class="doc-h2">${esc(st.title)}</div>${st.result}</div>`,
  ).join('');
  for (let i = 0; i < rt.stages.length; i++) setStepperState(rt, i, 'completed');
  markNodesDone(rt);
  rt.index = rt.stages.length;
  rt.finished = true;
  rt.waiting = false;
  const btn = footerBtn(rt);
  if (btn) {
    btn.className = 'btn btn-ready';
    btn.textContent = '阅读完整报告';
  }
  syncHeader(rt);
  syncMeta(rt, metaTime || fmtTime(new Date()));
  lockPageScroll(false);
  showFollowUp(rt);
}

/* ================================================================
 * 七、消息发送与回放
 * ================================================================ */
/* ---------------- 追问：插在卡片线程尾部 ---------------- */
function appendAfter(rt: CardRuntime, html: string): void {
  rt.tail.insertAdjacentHTML('afterend', html);
  const el = rt.tail.nextElementSibling;
  if (el instanceof HTMLElement) rt.tail = el;
}

/** 追问本地模板回复（demo 路径；真实模式的追问走后端流式接口 streamRealFollow） */
async function followReply(r: Report, q0: string, model: string): Promise<{ label: string; bullets: string[] }> {
  return {
    label: `追问 · ${r.domain} · ${MODEL_LABEL[model] ?? model}`,
    bullets: [
      `关于「${q0}」，由 ${MODEL_LABEL[model] ?? model} 结合 ${r.domain} 的最新公开数据作答：该议题仍处快速演进阶段，短期存在口径分歧。`,
      `建议下一步：拉取近 12 个月的相关来源，并对头部厂商的公开口径做交叉核对（完整回复需接入实时数据源）。`,
    ],
  };
}

/** 把 LLM 的 markdown 式回答转成 HTML：加粗 **x**、行首编号、换行分段。 */
function formatStreamAnswer(text: string): string {
  const lines = text.split('\n');
  const html = lines
    .map((line) => {
      let s = line.trim();
      if (!s) return '';
      // 去掉 LLM 自带的无序符号（用 CSS 段落排版，避免与列表序号叠加）
      s = s.replace(/^[-*•]\s+/, '');
      // 先转义 HTML，再把 **xxx** / __xxx__ 还原成加粗标签
      s = esc(s)
        .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
        .replace(/__(.+?)__/g, '<strong>$1</strong>');
      return `<p>${s}</p>`;
    })
    .filter(Boolean)
    .join('');
  return html;
}

/** 真实模式流式追问：把空回答卡插在 afterEl 后面并逐块填充，返回回答卡元素。 */
async function insertStreamingFollow(
  rt: CardRuntime,
  question: string,
  time: string,
  model: string,
  afterEl: HTMLElement,
  replaceIndex?: number,
): Promise<HTMLElement | null> {
  afterEl.insertAdjacentHTML(
    'afterend',
    followStreamHtml('追问 · 基于本次调研材料（生成中…）', time, model, rt.threadId),
  );
  const replyEl = afterEl.nextElementSibling;
  if (!(replyEl instanceof HTMLElement)) return null;
  if (replaceIndex !== undefined) replyEl.dataset.followIndex = String(replaceIndex);
  if (rt.tail === afterEl) rt.tail = replyEl;

  const answerEl = replyEl.querySelector<HTMLElement>('.follow-stream-text');
  const headEl = replyEl.querySelector<HTMLElement>('.agent-domain');
  let full = '';
  const context = rt.pendingFollowContext || '';
  rt.pendingFollowContext = '';
  const answer = await streamRealFollow(rt.runId ?? '', question, (delta) => {
    full += delta;
    if (answerEl) answerEl.innerHTML = formatStreamAnswer(full) + '<span class="stream-cursor"></span>';
    scrollBottom();
  }, replaceIndex, context);
  if (answerEl) answerEl.innerHTML = formatStreamAnswer(full || '追问失败，请稍后重试。');
  if (headEl) headEl.textContent = answer ? '追问 · 基于本次调研材料' : '追问失败 · 请稍后重试';
  scrollBottom();
  return replyEl;
}

async function askFollowUp(rt: CardRuntime, raw: string): Promise<void> {
  if (!rt.finished) return;
  const q0 = raw.trim();
  if (!q0) return;
  // 追问统一走右侧助手面板（保留完整对话记录）
  bindAssistant(rt);
  await openAssistant();
  await askAssistant(q0);
}

/* ---------------- AI 助手面板（右侧抽屉） ---------------- */
/** 给助手面板注入当前调研上下文：提问能力 + 报告主题 */
function bindAssistant(rt: CardRuntime): void {
  setAssistantHost({
    runId: rt.runId,
    topic: rt.report.domain || rt.report.topic,
    suggestions: rt.report.followUpHints?.length
      ? rt.report.followUpHints
      : ['这份报告的核心结论是什么？', '报告里的关键数据有哪些？', '有哪些风险值得关注？'],
    ask: async (question, onDelta, opts) => {
      if (!rt.real) {
        // demo 模式：本地模板回复（按段落模拟流式）
        const reply = await followReply(rt.report, question, state.model);
        const text = reply.bullets.join('\n');
        onDelta(text);
        return text;
      }
      return streamRealFollow(
        rt.runId ?? '',
        question,
        onDelta,
        opts.replaceIndex,
        opts.context ?? '',
        opts.thread ?? '',
      );
    },
  });
}

/** 报告页专用：仅凭 runId + 报告数据绑定助手（不依赖卡片运行时） */
function bindAssistantForReport(runId: string, report: Report): void {
  setAssistantHost({
    runId,
    topic: report.domain || report.topic,
    suggestions: report.followUpHints?.length
      ? report.followUpHints
      : ['这份报告的核心结论是什么？', '报告里的关键数据有哪些？', '有哪些风险值得关注？'],
    ask: (question, onDelta, opts) =>
      streamRealFollow(runId, question, onDelta, opts.replaceIndex, opts.context ?? '', opts.thread ?? ''),
  });
}

/* ---------------- 追问消息操作实现 ---------------- */
/** 消息在会话数组里的下标，删改后顺移后续 DOM 标记 */
function shiftMsgIndices(from: number, delta: number): void {
  document.querySelectorAll<HTMLElement>('#chat .msg[data-msg-index]').forEach((el) => {
    const i = Number(el.dataset.msgIndex);
    if (!Number.isNaN(i) && i >= from) el.dataset.msgIndex = String(i + delta);
  });
}

function fallbackCopy(text: string, done: () => void): void {
  const ta = document.createElement('textarea');
  ta.value = text;
  document.body.appendChild(ta);
  ta.select();
  document.execCommand('copy');
  ta.remove();
  done();
}

function copyMessage(msg: HTMLElement): void {
  const text = (msg.querySelector('.user-bubble')?.textContent ?? msg.querySelector('.follow-body')?.textContent ?? '').trim();
  if (!text) return;
  const done = () => toast('已复制到剪贴板');
  if (navigator.clipboard?.writeText) {
    navigator.clipboard.writeText(text).then(done).catch(() => fallbackCopy(text, done));
  } else {
    fallbackCopy(text, done);
  }
}

function deleteFollowMessage(msg: HTMLElement, rt: CardRuntime): void {
  const idx = Number(msg.dataset.msgIndex);
  let count = 1;
  let refund = 0;

  const self = activeConv?.messages[idx];
  if (self?.type === 'follow-agent') refund += usageForModel(self.model ?? 'pro').cost;

  // 删除追问问题时，连同它下面的 Agent 回复一起删
  const reply = msg.nextElementSibling;
  if (
    msg.dataset.role === 'follow-user' &&
    reply instanceof HTMLElement &&
    reply.dataset.role === 'follow-agent'
  ) {
    const rm = activeConv?.messages[idx + 1];
    if (rm?.type === 'follow-agent') refund += usageForModel(rm.model ?? 'pro').cost;
    count = 2;
    if (rt.tail === reply) rt.tail = msg;
    reply.remove();
  }

  const prev = msg.previousElementSibling;
  msg.remove();
  if (rt.tail === msg) rt.tail = prev instanceof HTMLElement ? prev : rt.card;

  // 真实模式：同步删除后端已保存的追问记录，并把后续追问的索引前移一位
  if (rt.real && msg.dataset.followIndex !== undefined) {
    const removed = Number(msg.dataset.followIndex);
    void deleteRealFollowup(rt.runId ?? '', removed).then(() => syncFollowHistory(rt));
    rt.card.querySelectorAll<HTMLElement>('.msg[data-follow-index]').forEach((el) => {
      const i = Number(el.dataset.followIndex);
      if (i > removed) el.dataset.followIndex = String(i - 1);
    });
  }

  if (activeConv && idx >= 0) {
    activeConv.messages.splice(idx, count);
    shiftMsgIndices(idx + count, -count);
  }
  setTodaySpend(Math.max(0, todaySpend - refund));
  saveConvs();
  refreshSidebar();
  toast('已删除');
}

function editFollowMessage(msg: HTMLElement, rt: CardRuntime): void {
  const bubble = msg.querySelector('.user-bubble');
  if (!bubble) return;
  const oldText = bubble.textContent ?? '';
  const idx = Number(msg.dataset.msgIndex);
  const restore = (text: string) => {
    msg.innerHTML = `<div class="user-bubble">${esc(text)}</div>${msgActionsHtml(true)}`;
  };

  msg.querySelector('.msg-actions')?.remove();
  bubble.outerHTML = `
    <div class="edit-row">
      <textarea class="edit-input" rows="1">${esc(oldText)}</textarea>
      <div class="edit-btns">
        <button class="edit-save">保存</button>
        <button class="edit-cancel">取消</button>
      </div>
    </div>`;
  const input = msg.querySelector('.edit-input') as HTMLTextAreaElement;
  input.focus();
  msg.querySelector('.edit-cancel')!.addEventListener('click', () => restore(oldText));
  msg.querySelector('.edit-save')!.addEventListener('click', async () => {
    const newText = input.value.trim();
    if (!newText) return;
    restore(newText);

    const model = state.model;
    const oldReply = activeConv?.messages[idx + 1];
    const oldModel = oldReply?.type === 'follow-agent' ? (oldReply.model ?? 'pro') : model;

    // 移除旧回复，再按新问题 + 当前模型重新生成一条
    const replyEl = msg.nextElementSibling;
    if (replyEl instanceof HTMLElement && replyEl.dataset.role === 'follow-agent') {
      if (rt.tail === replyEl) rt.tail = msg;
      replyEl.remove();
      if (activeConv && idx >= 0) {
        activeConv.messages.splice(idx + 1, 1);
        shiftMsgIndices(idx + 2, -1);
      }
    }

    const time = fmtTime(new Date());

    // 真实模式：按修改后的提问重新走后端流式追问（不是 demo 模板）
    if (rt.real) {
      const followIndex = msg.dataset.followIndex !== undefined ? Number(msg.dataset.followIndex) : undefined;
      await insertStreamingFollow(rt, newText, time, model, msg, followIndex);
      void syncFollowHistory(rt);
      toast('已修改并重新生成');
      return;
    }

    const reply = await followReply(rt.report, newText, model);
    if (activeConv && idx >= 0) {
      shiftMsgIndices(idx + 1, 1);
      activeConv.messages[idx] = { type: 'follow-user', text: newText };
      activeConv.messages.splice(idx + 1, 0, {
        type: 'follow-agent',
        label: reply.label,
        bullets: reply.bullets,
        time,
        model,
      });
    }
    msg.insertAdjacentHTML(
      'afterend',
      followAgentHtml(reply.label, reply.bullets, time, model, idx >= 0 ? idx + 1 : -1, rt.threadId),
    );
    const newReplyEl = msg.nextElementSibling;
    if (rt.tail === msg && newReplyEl instanceof HTMLElement) rt.tail = newReplyEl;

    setTodaySpend(Math.max(0, todaySpend + usageForModel(model).cost - usageForModel(oldModel).cost));
    saveConvs();
    refreshSidebar();
    scrollBottom();
    toast('已修改并重新生成');
  });
}

/** 页面滚动到调研卡片头部：保证「正在深度调研：××」主题始终可见 */
function scrollToCard(): void {
  document
    .querySelector<HTMLElement>('.research-card .research-header')
    ?.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

/** 调研进行中锁定整页滚动（右侧滚动条），报告生成后解锁 */
function lockPageScroll(lock: boolean): void {
  document.querySelector<HTMLElement>('.main')?.classList.toggle('scroll-locked', lock);
}

export async function sendMessage(text: string): Promise<void> {
  const query = text.trim();
  if (!query) return;

  // 真实模式：走真实后端 /research（LLM + Tavily），与 demo DAG 流程完全独立
  if (runMode.current === 'real') {
    await sendRealResearch(query);
    return;
  }

  dockComposer();
  document.getElementById('welcome')?.remove();
  /* 用户输入不再单独渲染气泡，直接展示在卡片头部「正在深度调研：」之后 */

  // 报告匹配（demo 路径）：从本地已注入的报告容器中取
  const report = Object.values(reports)[0] ?? null;
  if (!report) {
    setStatus('后端未连接', 'idle');
    return;
  }
  const depth = state.depth;
  const conv = recordConversation(report, depth);
  conv.messages.push({ type: 'user', text: query });
  conv.messages.push({ type: 'research', reportId: report.id, depth, stage: 0 });
  saveConvs();

  setDepthLocked(true);
  hideFollowDock();
  mountCard(report, depth, false, undefined, {
    stage: 0, conv, msgIndex: conv.messages.length - 1, query,
  });
  scrollToCard();
}

/* ================================================================
 * 真实模式：复用 demo 的 DAG 卡片骨架与流程引擎，用真实后端事件驱动
 * ---------------------------------------------------------------- */
const REAL_STEP_LABELS = ['规划拆解', '检索抓取', '生成报告'];
const REAL_STAGE_INDEX: Record<string, number> = { align: 0, collect: 1, synthesize: 2 };
const REAL_STAGE_NODE = ['m', 's', 'w'] as const;
const REAL_STAGE_DONE = ['规划完成', '检索完成', '生成完毕'] as const;
const KNOWN_KINDS: SectionKind[] = ['prose', 'bullets', 'chart', 'bars', 'swot', 'risk', 'markdown'];

function toStrength(s?: string): EvidenceStrength {
  return s === 'solid' || s === 'inferred' || s === 'consensus' || s === 'divided' ? s : 'inferred';
}

function makePlaceholderReport(runId: string, query: string): Report {
  return {
    id: runId, topic: query, domain: query,
    updatedAt: new Date().toLocaleDateString('zh-CN'),
    tags: [],
    dims: [],
    headline: { label: '调研维度', value: '—' },
    metric2: { label: '时间范围', value: '—' },
    metric3: { label: '引用来源', value: '—' },
    summary: '', takeaways: [], followUpHints: [], citations: [], sections: [],
  };
}

/** 旧记录兼容：把末尾独立的「参考文献」清单合并进正文里的「参考资料」章节。
 *
 *  新报告由后端直接输出合并后的清单，这里只处理历史数据
 *  （旧数据里两个块并存：正文里的「参考资料」+ 末尾的「参考文献 REFERENCES」）。
 */
function mergeLegacyReferences(sections: Section[]): Section[] {
  const refIdx = sections.findIndex((s) => (s.paragraphs ?? []).some((p) => p.includes('ref-list')));
  if (refIdx < 0) return sections;

  const refDoc = new DOMParser().parseFromString(
    (sections[refIdx].paragraphs ?? []).join(''),
    'text/html',
  );
  const refList = refDoc.querySelector('.ref-list ol');
  const refItems = refList ? Array.from(refList.children) : [];
  if (!refItems.length) return sections;

  // 正文里的「参考资料」章节（标题段落 + 其后的列表）
  const bodyIdx = sections.findIndex(
    (s, i) => i !== refIdx && (s.paragraphs ?? []).some((p) => /参考资料|參考文獻/.test(p)),
  );
  if (bodyIdx < 0) return sections;

  const bodyDoc = new DOMParser().parseFromString(
    (sections[bodyIdx].paragraphs ?? []).join(''),
    'text/html',
  );
  const titleEl = Array.from(bodyDoc.querySelectorAll('p, h1, h2, h3, h4')).find((el) =>
    /^(参考文献|參考文獻|参考资料)\s*$/.test((el.textContent || '').trim()),
  );
  const bodyList = titleEl?.nextElementSibling;
  if (!titleEl || !bodyList || bodyList.tagName !== 'OL') return sections;

  // 合并：以带锚点的参考清单为主干，条目文字换成正文里的详细版本
  const bodyItems = Array.from(bodyList.children);
  const used = new Set<number>();
  refItems.forEach((li) => {
    const label = (li.cloneNode(true) as HTMLElement).textContent || '';
    const org = label.split(/[,，;；]/)[0].trim();
    if (org.length < 2) return;
    const hit = bodyItems.find(
      (b, i) => !used.has(i) && (b.textContent || '').replace(/\s+/g, '').includes(org.replace(/\s+/g, '')),
    );
    if (!hit) return;
    used.add(bodyItems.indexOf(hit));
    const link = li.querySelector('.ref-link');
    const date = li.querySelector('.ref-date');
    // 正文条目自带链接时不再重复挂「原文」，否则保留原来的原文链接
    li.innerHTML =
      (hit as HTMLElement).innerHTML +
      (hit.querySelector('a') ? '' : link?.outerHTML || '') +
      (date?.outerHTML || '');
  });
  // 正文里没被覆盖的条目：追加到清单末尾
  bodyItems.forEach((b, i) => {
    if (used.has(i)) return;
    const li = refDoc.createElement('li');
    li.innerHTML = (b as HTMLElement).innerHTML;
    refList?.appendChild(li);
  });

  // 去掉正文里的「参考资料」章节，末尾清单统一改名
  titleEl.remove();
  bodyList.remove();
  const refTitle = refDoc.querySelector('.ref-title');
  if (refTitle) refTitle.textContent = '参考资料 SOURCES';

  const out = sections.map((s, i) => {
    if (i === bodyIdx) return { ...s, paragraphs: [bodyDoc.body.innerHTML] };
    if (i === refIdx) {
      return { ...s, heading: '参考资料', paragraphs: [refDoc.body.innerHTML] };
    }
    return s;
  });
  return out;
}

/** 头部指标用的调研计划：维度来自规划，时间范围来自维度/大纲里的年份区间。
 *  调研范围要求覆盖「过去 10 年 + 未来 5 年」：若正文年份区间不足，按当前年为基准
 *  补足到 [当前-10, 当前+5]，避免只显示 1-2 年的窄区间误导读者。 */
function timeRangeOf(texts: string[], fallbackYear: string): string {
  const years = (texts.join(' ').match(/(19|20)\d{2}/g) || [])
    .map((y) => parseInt(y, 10))
    .filter((y) => y >= 1990 && y <= 2100);
  const now = parseInt(fallbackYear, 10);
  const wantedStart = now - 10;
  const wantedEnd = now + 5;
  if (!years.length) return `${wantedStart}-${wantedEnd}`;
  const min = Math.min(...years, wantedStart);
  const max = Math.max(...years, wantedEnd);
  return min === max ? `${min} 年` : `${min}-${max}`;
}

/** 真实报告 → demo Report（两边字段本就对齐，只补装饰字段 + 强度兜底）
 *  plan / outline 为调研卡片里的中间产物，用于生成报告头部的「调研维度 / 时间范围」。 */
function mapRealReport(
  runId: string,
  query: string,
  _depth: ReportDepth,
  r: RealReport,
  plan?: { dims?: string[]; subtasks?: string[]; deliverables?: string[] } | null,
  outline?: string[] | null,
): Report {
  const sections = mergeLegacyReferences(
    (r.sections || []).map((s) => {
      const raw = s.kind || '';
      const kind: SectionKind = KNOWN_KINDS.includes(raw as SectionKind)
        ? (raw as SectionKind)
        : (s.bullets && s.bullets.length ? 'bullets' : 'prose');
      return {
        heading: s.heading || '',
        kind,
        paragraphs: s.paragraphs || [],
        bullets: s.bullets || [],
        series: (s.series || []).map((p) => ({ year: p.year || '', value: p.value || 0 })),
        unit: s.unit || '',
        bars: (s.bars || []).map((b) => ({ name: b.name || '', pct: b.pct || 0 })),
        swot: s.swot
          ? { strengths: s.swot.strengths || [], weaknesses: s.swot.weaknesses || [], opportunities: s.swot.opportunities || [], threats: s.swot.threats || [] }
          : undefined,
        risks: (s.risks || []).map((rk) => ({
          name: rk.name || '',
          likelihood: (rk.likelihood || 1) as 1 | 2 | 3 | 4 | 5,
          impact: (rk.impact || 1) as 1 | 2 | 3 | 4 | 5,
        })),
      };
    }),
  );
  // 引用：按 URL 去重，title 与 source 相同时置空（渲染时只留一个可跳转链接）
  const seenUrls = new Set<string>();
  const citations = (r.citations || [])
    .filter((c) => {
      const u = c.source || '';
      if (!u) return true;
      if (seenUrls.has(u)) return false;
      seenUrls.add(u);
      return true;
    })
    .map((c) => {
      const source = c.source || '';
      const title = c.title && c.title !== source ? c.title : '';
      return { title, source, date: c.date || '', strength: toStrength(c.strength) };
    });
  // 头部指标：调研维度（规划）+ 时间范围（维度/大纲中的年份）+ 引用来源条数
  const dimNames = (plan?.dims || []).filter((d) => String(d).trim());
  const outlineNames = (outline || []).filter((d) => String(d).trim());
  const yearTexts = [
    ...(plan?.dims || []),
    ...(plan?.deliverables || []),
    ...(outline || []),
    r.topic || query,
    r.summary || '',
    ...sections.flatMap((s) => [s.heading, ...(s.series || []).map((p) => String(p.year || ''))]),
  ];
  const year = String(new Date().getFullYear());
  return {
    id: runId,
    topic: r.topic || query,
    domain: r.topic || query,
    updatedAt: new Date().toLocaleDateString('zh-CN'),
    tags: [],
    dims: dimNames.length ? dimNames : outlineNames,
    headline: { label: '调研维度', value: dimNames.length ? `${dimNames.length} 个维度` : '—' },
    metric2: { label: '时间范围', value: timeRangeOf(yearTexts, year) },
    metric3: { label: '引用来源', value: `${citations.length} 条` },
    summary: r.summary || '',
    takeaways: (r.takeaways || []).map((t) => ({ text: t.text || '', strength: toStrength(t.strength), refs: t.refs || [] })),
    followUpHints: [],
    citations,
    sections,
    charts: r.charts?.length ? r.charts : undefined,
    structure: r.structure,
  };
}

/** 真实模式工作卡控制器：运行中显示 spinner + 进度，done() 才转绿 ✓（不按固定时长自动转绿） */
interface RealWorkCtrl {
  log: (msg: string) => void;
  /** 真实进度（0~1）：设置后停用自动假推进 */
  progress: (frac: number) => void;
  /** 不确定态动画（该阶段无可测进度信号时使用，不展示假百分比） */
  indeterminate: (on: boolean) => void;
  /** 用后端上报的真实阶段耗时校准计时（秒）：阶段在途期间持续校准，起点随之平移 */
  syncElapsed: (seconds: number) => void;
  done: () => void;
  /** 回填历史过程日志（重新访问时恢复审查过程，时间戳标记为 * 不伪造当前时间） */
  restore: (lines: string[]) => void;
}

/** 阶段文档区内的元素分区（按视觉顺序）：
 *  阶段标题(0) → 产出卡片(1) → 实时检索清单(2) → 工作卡(3) → 收尾动作/结果(4)。
 *  同一个阶段统一呈现为：阶段标题 → 任务/产出 → 进度条(工作卡+日志) → 收尾结果。
 *  「收尾结果」是阶段完成时追加的内容（阶段一确认后的正式任务清单、各阶段的完成提示等），
 *  必须排在进度条之后，否则会出现「任务卡 → 结果卡 → 进度条」的错位。
 *  标题单独占分区 0，保证任何产出都插在标题之后、绝不会跑到阶段标题上方。 */
const STAGE_PART = { title: 0, output: 1, collect: 2, work: 3, tail: 4 } as const;

function insertByPart(container: HTMLElement, html: string, part: number): void {
  const children = Array.from(container.children) as HTMLElement[];
  const partOf = (el: HTMLElement): number => {
    if (el.classList.contains('doc-h2')) return STAGE_PART.title;
    if (el.classList.contains('work-card')) return STAGE_PART.work;
    if (el.dataset.el === 'collect-tasks') return STAGE_PART.collect;
    if (el.dataset.part === 'tail') return STAGE_PART.tail;
    return STAGE_PART.output;
  };
  // 找到第一个「分区靠后或同分区」的兄弟节点，插到它前面，保证同分区内新元素在前
  const before = children.find((el) => partOf(el) >= part);
  if (before) before.insertAdjacentHTML('beforebegin', html);
  else container.insertAdjacentHTML('beforeend', html);
}

function insertWorkCard(container: HTMLElement, html: string): void {
  insertByPart(container, html, STAGE_PART.work);
}

function startRealWorkCard(
  rt: CardRuntime,
  title: string,
  container: HTMLElement,
  startSec = 0,
  doneTitle?: string,
): RealWorkCtrl {
  const uid = `wc-${rt.wcSeq++}`;
  const html = `<div class="work-card" data-wc="${uid}">
      <div class="work-head"><div class="dag-spinner" data-el="sp"></div><div class="work-title">${esc(title)}</div><div class="work-elapsed" data-el="t">${mmss(startSec)}</div></div>
      <div class="work-progress"><div class="work-progress-fill" data-el="p"></div></div>
      <div class="work-log" data-el="l"></div>
    </div>`;
  // 统一插入锚点：work-card 永远排在实时任务清单之前、阶段产出卡片之后，
  // 保证各阶段视觉顺序一致：标题 → 产出卡片 → 进度条(工作卡) → 实时检索清单
  insertWorkCard(container, html);
  const card = container.querySelector<HTMLElement>(`[data-wc="${uid}"]`)!;
  const logEl = card.querySelector<HTMLElement>('[data-el="l"]')!;
  const progEl = card.querySelector<HTMLElement>('[data-el="p"]')!;
  const timeEl = card.querySelector<HTMLElement>('[data-el="t"]')!;
  scrollDoc(rt);
  let start = Date.now() - startSec * 1000; // 从后端累计耗时继续计时；校准后平移起点
  let prog = 0;
  let manual = false; // 一旦外部提供真实进度/不确定态，停用自动假推进
  const tick = window.setInterval(() => {
    if (!rt.card.isConnected) {
      window.clearInterval(tick);
      return;
    }
    timeEl.textContent = mmss(Math.floor((Date.now() - start) / 1000));
    // 未提供真实进度时才缓慢推进（封顶 90%），真实完成时由 done() 置 100%
    if (!manual && prog < 90) {
      prog = Math.min(90, prog + 3);
      progEl.style.width = `${prog}%`;
    }
  }, 700);
  rt.timers.push(tick);
  return {
    log: (msg: string) => {
      logEl.insertAdjacentHTML(
        'beforeend',
        `<div class="log-line"><span class="log-time">[${mmss(Math.floor((Date.now() - start) / 1000))}]</span>${esc(msg)}</div>`,
      );
      scrollDoc(rt);
    },
    syncElapsed: (seconds: number) => {
      const sec = Math.max(0, Math.round(seconds || 0));
      start = Date.now() - sec * 1000;
      timeEl.textContent = mmss(sec);
    },
    progress: (frac: number) => {
      manual = true;
      progEl.classList.remove('indeterminate');
      prog = Math.max(0, Math.min(100, Math.round(frac * 100)));
      progEl.style.width = `${prog}%`;
    },
    indeterminate: (on: boolean) => {
      if (!on) return;
      manual = true;
      progEl.style.width = '100%';
      progEl.classList.add('indeterminate');
    },
    done: () => {
      window.clearInterval(tick);
      progEl.classList.remove('indeterminate');
      progEl.style.width = '100%';
      card.classList.add('done');
      if (doneTitle) {
        const titleEl = card.querySelector<HTMLElement>('.work-title');
        if (titleEl) titleEl.textContent = doneTitle;
      }
      const sp = card.querySelector('[data-el="sp"]');
      if (sp) sp.outerHTML = '<div class="work-check">✓</div>';
    },
    /** 恢复历史日志：不占当前计时，用后端持久化的过程文案回填（如审查过程） */
    restore: (lines: string[]) => {
      for (const msg of lines) {
        logEl.insertAdjacentHTML(
          'beforeend',
          `<div class="log-line"><span class="log-time">*</span>${esc(msg)}</div>`,
        );
      }
      card.classList.add('restored');
    },
  };
}

/** 阶段二实时检索任务清单的运行态 */
interface CollectTaskState {
  /** 清单容器 */
  el: HTMLElement;
  /** 计数文本节点 "X / Y" */
  countEl: HTMLElement;
  /** 已完成数 */
  done: number;
  /** 总任务数 */
  total: number;
  /** 是否已构建（幂等） */
  built: boolean;
  /** 归一化任务文本 → 对应 <li>，便于按后端推送的 query 精确匹配 */
  items: Map<string, HTMLElement>;
  /** 全部条目按清单顺序排列：后端子任务 query 与规划文本常不一致时按顺序兜底点亮 */
  ordered: HTMLElement[];
  /** 顺序兜底游标：已按顺序分配到的条目下标 */
  cursor: number;
  /** 当前「进行中」的条目：start 占用、done 优先复用，保证事件配对不错位 */
  active?: HTMLElement;
}

/** 阶段三报告审查清单的运行态 */
interface ReviewTaskState {
  /** 清单容器 */
  el: HTMLElement;
  /** 计数文本节点 "X / Y" */
  countEl: HTMLElement;
  /** 已完成数 */
  done: number;
  /** 总检查项数 */
  total: number;
  /** 是否已构建（幂等） */
  built: boolean;
  /** 检查项 key → 对应 <li> */
  items: Map<string, HTMLElement>;
  /** 全部条目按顺序排列 */
  ordered: HTMLElement[];
}

/** 阶段三审查检查项清单：顺序固定，前端按后端 review 里程碑逐项推进。
 *  覆盖引用格式、数值主张、结构完整、图表渲染、语义核验、返工重写等交付前必查项。 */
const REVIEW_CHECKS: { key: string; label: string }[] = [
  { key: 'citation', label: '校验引用编号与来源格式' },
  { key: 'claims', label: '核对数值主张与检索证据' },
  { key: 'structure', label: '检查报告结构完整性' },
  { key: 'charts', label: '校验图表渲染与数据有效性' },
  { key: 'semantic', label: '核验承重结论的证据支撑' },
  { key: 'rework', label: '汇总问题并触发返工（如有）' },
];

/** 真实阶段的运行态（每卡片一份）：启动/完成标记 + 工作卡控制器 */
interface RealStageState {
  started: boolean[];
  done: boolean[];
  work: (RealWorkCtrl | null)[];
  /** 阶段二实时任务清单（collect 阶段启动后构建） */
  collect?: CollectTaskState;
  /** 阶段三报告审查清单（报告生成后构建，逐项点亮审查进度） */
  review?: ReviewTaskState;
  /** 阶段三大纲章节圆圈的点亮定时器（完成/重做时需清理，避免残留空转） */
  sectionTick?: number;
  /** 阶段二「已落盘基数」耗时（秒）：重试/补检索/轮询前已消耗、后端本轮累计不包含的部分 */
  collectBase?: number;
  /** 阶段二当前已显示的真实累计耗时（秒），阶段二完成时用它覆盖工作卡计时 */
  collectElapsed?: number;
}
const realStates = new WeakMap<CardRuntime, RealStageState>();

function realState(rt: CardRuntime): RealStageState {
  let s = realStates.get(rt);
  if (!s) {
    s = { started: [], done: [], work: [] };
    realStates.set(rt, s);
  }
  return s;
}

/** 开始某阶段：置「运行中」（spinner + 缓慢进度），不转绿——转绿由 finishRealStage 触发 */
function startRealStage(rt: CardRuntime, i: number, startSec = 0): void {
  const S = realState(rt);
  if (S.started[i] || !alive(rt)) return;
  S.started[i] = true;
  setStepperState(rt, i, 'active');
  const st = rt.stages[i];
  const node = REAL_STAGE_NODE[i];
  setBanner(rt, st.title + '…');
  setNodeState(rt, node, '执行中...', 'active');
  // 若审批阶段已预建标题节点则复用，避免重复插入
  const el = rt.stageEls[i] || startStage(rt, i);
  const card = st.cards[0];
  // 阶段二：若已有落盘的累计耗时（断点续跑 / 审批前已检索过），从这里起算，不回到 00:00
  const beginSec = i === 1 ? Math.max(startSec, S.collectBase || 0) : startSec;
  const ctrl = startRealWorkCard(rt, card?.title || st.title, el, beginSec, card?.doneTitle);
  S.work[i] = ctrl;
  // 阶段二（检索）：在工作卡下方立即渲染实时任务清单，后端 progress 事件会逐项打勾
  if (i === 1) {
    ensureCollectTasks(rt);
    const total = realState(rt).collect?.total ?? 0;
    if (total) ctrl.log(`共 ${total} 项检索子任务，开始逐项检索`);
  }
  // 阶段三（撰写）：大纲章节圆圈进度随撰写推进
  if (i === 2) startSectionTicks(rt);
  // 规划/撰写阶段无可测进度信号：进度条用不确定态动画（不展示假百分比）；
  // 日志不再使用预置文案，只输出真实事件（progress / stage / 审批）
  if (i === 0 || i === 2) ctrl.indeterminate(true);
}

/** 完成某阶段：工作卡转绿 ✓ + 节点/步进完成（幂等） */
function finishRealStage(rt: CardRuntime, i: number): void {
  const S = realState(rt);
  if (S.done[i] || !alive(rt)) return;
  if (!S.started[i]) startRealStage(rt, i);
  S.done[i] = true;
  const st = rt.stages[i];
  const node = REAL_STAGE_NODE[i];
  const ctrl = S.work[i];
  if (ctrl) {
    // 阶段二：用已累计的真实耗时（含基数）收敛计时，避免完成瞬间回落到本地较短时钟
    if (i === 1 && S.collectElapsed) ctrl.syncElapsed(S.collectElapsed);
    ctrl.done();
    S.work[i] = null;
  }
  const el = rt.stageEls[i];
  if (el) {
    // 阶段二完成：兜底把所有检索任务项置为 ✓（个别 done 事件缺失时不残留 0 / N）
    if (i === 1) {
      const S2 = realState(rt).collect;
      if (S2) {
        S2.ordered.forEach((li) => {
          if (li.classList.contains('ct-done')) return;
          li.classList.remove('ct-pending', 'ct-running');
          li.classList.add('ct-done');
          const mark = li.querySelector('.ct-mark');
          if (mark) mark.textContent = '✓';
        });
        S2.done = S2.total;
        S2.active = undefined;
        S2.countEl.textContent = `${S2.total} / ${S2.total}`;
      }
    }
    // 阶段三完成：大纲章节圆圈全部点亮为 ✓，避免残留「撰写中」状态
    if (i === 2) {
      completeReviewTasks(rt);
      const S = realState(rt);
      if (S.sectionTick) {
        window.clearInterval(S.sectionTick);
        S.sectionTick = undefined;
      }
      el.querySelectorAll<HTMLElement>('.sec-item').forEach((li) => {
        li.classList.remove('sec-pending', 'sec-running');
        li.classList.add('sec-done');
        const dot = li.querySelector('.sec-dot');
        if (dot) dot.textContent = '✓';
      });
    }
    // 完成结果行追加到末尾（必然排在进度条之后）。
    // 阶段二：把「查看来源」按钮嵌在「检索完成，已获取真实来源。」这句话的右侧同一行。
    if (i === 1 && rt.sources?.length) {
      el.insertAdjacentHTML(
        'beforeend',
        `<div class="stage-result-inline" data-part="stage-result">
          <span class="stage-result-text">检索完成，已获取真实来源。</span>
          ${sourcesButtonHtml()}
        </div>`,
      );
    } else {
      el.insertAdjacentHTML('beforeend', `<div data-part="stage-result">${st.result}</div>`);
    }
    scrollDoc(rt);
  }
  setStepperState(rt, i, 'completed');
  setNodeState(rt, node, REAL_STAGE_DONE[i], 'idle');
}

function finishRealStages(rt: CardRuntime): void {
  for (let k = 0; k < rt.stages.length; k++) finishRealStage(rt, k);
}

/** 重置某阶段为「进行中」：retry 时重新显示进度条（清空旧内容/旧工作卡）。 */
function restartRealStage(rt: CardRuntime, i: number, startSec = 0): void {
  const S = realState(rt);
  const old = S.work[i];
  if (old) { try { old.done(); } catch { /* ignore */ } }
  // 重做阶段二：清掉旧的任务清单，待工作卡重建后再按新数据懒构建（保持「进度条 → 清单」顺序）
  if (i <= 1 && S.collect) S.collect = undefined;
  // 重做时该阶段从头计时：清掉落盘基线，避免旧耗时叠加到新一轮
  if (i === 1) {
    S.collectBase = 0;
    S.collectElapsed = 0;
  }
  // 重做阶段三：清掉旧的章节点亮定时器（其绑定的 DOM 即将被重建）
  if (S.sectionTick) {
    window.clearInterval(S.sectionTick);
    S.sectionTick = undefined;
  }
  S.started[i] = false;
  S.done[i] = false;
  S.work[i] = null;
  // 清空该阶段及之后的内容节点（重新生成时旧产出失效）
  for (let k = i; k < rt.stages.length; k++) {
    const el = rt.stageEls[k];
    if (el) el.remove();
    rt.stageEls[k] = undefined as unknown as HTMLElement;
    S.started[k] = false;
    S.done[k] = false;
    S.work[k] = null;
    if (k === 1) {
      // 阶段文档区已重建：任务清单的 DOM 引用已失效，一并重置以便懒重建
      S.collect = undefined;
    }
    setStepperState(rt, k, 'idle');
  }
  startRealStage(rt, i, startSec);
}

/** 把真实中间数据渲染进对应阶段文档区（按数据内容定位阶段，防黑盒） */
function renderStageOutput(rt: CardRuntime, data: StageData | undefined): void {
  if (!data || !alive(rt)) return;
  // 报告大纲 → 阶段三（撰写）；调研规划 → 阶段一；来源 → 阶段二
  if (data.kind === 'outline') {
    appendStageOutput(rt, 2, outlineHtml(data));
    return;
  }
  if ((data.subtasks?.length || 0) > 0 || (data.companies?.length || 0) > 0) {
    appendStageOutput(rt, 0, planHtml(data));
    // 记下审核通过的子任务（阶段二实时任务清单的数据源）
    rt.planSubtasks = (data.subtasks || [])
      .map((t) => (typeof t === 'string' ? t : t.question || t.dim || ''))
      .map((s) => s.trim())
      .filter(Boolean);
  }
  if ((data.sources?.length || 0) > 0) {
    // 来源改为「检索任务」卡片内的「查看来源」按钮（点击弹窗展示），不再单独占一张卡片
    sourcesHtml(rt, data);
  }
  // 只有真正抽取出结论时才渲染「已核查结论」卡片
  // （后端不再下发占位 coverage，避免出现「覆盖度 10% / 已核查结论 0 条」这类假数据）
  if ((data.claims?.length || 0) > 0) {
    appendStageOutput(rt, 2, claimsHtml(data));
  }
}

function appendStageOutput(rt: CardRuntime, i: number, html: string): void {
  const el = rt.stageEls[i];
  if (!el) return;
  // 产出卡片固定排在进度条(工作卡)与实时清单之前，后补的来源/结论不会跑到工作卡下方
  insertByPart(el, html, STAGE_PART.output);
  scrollDoc(rt);
}

/** 归一化任务文本（trim + 合并空白），用于前端任务与后端 progress 事件的精确匹配 */
function normQ(s: string | undefined): string {
  return (s || '').trim().replace(/\s+/g, ' ');
}

/** 阶段二：在检索阶段文档区构建实时任务清单（幂等）。
 *  任务 = 审核通过的子任务（HITL 计划已覆盖原始主题，后端不会再跑原始 query）。
 *  清单建好后等待后端 progress 事件逐项打勾，让长检索期间有真实进度而非空转进度条。 */
function ensureCollectTasks(rt: CardRuntime): void {
  if (!alive(rt)) return;
  const S = realState(rt);
  if (S.collect?.built) return;
  const el = rt.stageEls[1];
  if (!el) return;
  const plan = (rt.planSubtasks || []).filter(Boolean);
  const tasks: string[] = [];
  for (const t of plan) {
    const q = normQ(t);
    if (q && !tasks.includes(q)) tasks.push(q);
  }
  if (!tasks.length) return;
  const total = tasks.length;
  const body = [
    `  <ul class="collect-tasks-list">`,
    ...tasks.map(
      (t) =>
        `    <li class="ct-item ct-pending" data-q="${esc(t)}"><span class="ct-mark">○</span><span class="ct-body"><span class="ct-text">${esc(t)}</span></span></li>`,
    ),
    `  </ul>`,
  ].join('\n');
  const cardHtml = stageCard('检索任务', `0 / ${total}`, '', body).replace(
    'class="stage-card"',
    'class="stage-card collect-tasks" data-el="collect-tasks"',
  );
  // 检索清单分区排在工作卡之前（标题 → 检索任务 → 进度条）
  insertByPart(el, cardHtml, STAGE_PART.collect);
  const wrap = el.querySelector<HTMLElement>('[data-el="collect-tasks"]');
  if (!wrap) return;
  const countEl = wrap.querySelector<HTMLElement>('.stage-card-tag');
  const items = new Map<string, HTMLElement>();
  wrap.querySelectorAll<HTMLElement>('li.ct-item').forEach((li) => {
    const q = normQ(li.dataset.q);
    if (q) items.set(q, li);
  });
  const ordered = Array.from(wrap.querySelectorAll<HTMLElement>('li.ct-item'));
  S.collect = { el: wrap, countEl: countEl || wrap, done: 0, total, built: true, items, ordered, cursor: 0 };
  scrollDoc(rt);
}

/** 阶段三：审查进度统一入口。构建审查清单、推进对应检查项，并把审查文案记入工作卡日志。 */
function handleReviewProgress(rt: CardRuntime, detail: string): void {
  if (!alive(rt)) return;
  ensureReviewTasks(rt);
  const synth = realState(rt).work[2];
  if (synth && detail) synth.log(detail);
  if (detail) advanceReviewByDetail(rt, detail);
  scrollDoc(rt);
}

/** 阶段三：构建「报告审查」清单卡（幂等）。
 *  报告撰写完成后出现，复用检索任务卡的视觉风格；后端 review 里程碑会逐项推进。 */
function ensureReviewTasks(rt: CardRuntime): void {
  if (!alive(rt)) return;
  const S = realState(rt);
  if (S.review?.built) return;
  const el = rt.stageEls[2];
  if (!el) return;
  const total = REVIEW_CHECKS.length;
  const body = [
    `  <ul class="collect-tasks-list">`,
    ...REVIEW_CHECKS.map(
      (c) =>
        `    <li class="ct-item ct-pending" data-check="${c.key}"><span class="ct-mark">○</span><span class="ct-body"><span class="ct-text">${esc(c.label)}</span></span></li>`,
    ),
    `  </ul>`,
  ].join('\n');
  const cardHtml = stageCard('报告审查', `0 / ${total}`, '', body).replace(
    'class="stage-card"',
    'class="stage-card collect-tasks review-tasks" data-el="review-tasks"',
  );
  // 审查清单排在工作卡（进度条）之前：标题 → 审查清单 → 进度条
  insertByPart(el, cardHtml, STAGE_PART.collect);
  const wrap = el.querySelector<HTMLElement>('[data-el="review-tasks"]');
  if (!wrap) return;
  const countEl = wrap.querySelector<HTMLElement>('.stage-card-tag');
  const items = new Map<string, HTMLElement>();
  wrap.querySelectorAll<HTMLElement>('li.ct-item').forEach((li) => {
    const k = li.dataset.check;
    if (k) items.set(k, li);
  });
  const ordered = Array.from(wrap.querySelectorAll<HTMLElement>('li.ct-item'));
  S.review = { el: wrap, countEl: countEl || wrap, done: 0, total, built: true, items, ordered };
  scrollDoc(rt);
}

/** 阶段三：把一个检查项标记为已完成（幂等 + 更新计数）。 */
function markReviewDone(rt: CardRuntime, key: string): void {
  const R = realState(rt).review;
  if (!R) return;
  const li = R.items.get(key);
  if (!li || li.classList.contains('ct-done')) return;
  li.classList.remove('ct-pending', 'ct-running');
  li.classList.add('ct-done');
  const mark = li.querySelector('.ct-mark');
  if (mark) mark.textContent = '✓';
  R.done = Math.min(R.total, R.done + 1);
  R.countEl.textContent = `${R.done} / ${R.total}`;
}

/** 阶段三：把某个检查项置为「进行中」（未完成前不重复置灰已完成项）。 */
function markReviewRunning(rt: CardRuntime, key: string): void {
  const R = realState(rt).review;
  if (!R) return;
  const li = R.items.get(key);
  if (!li || li.classList.contains('ct-done') || li.classList.contains('ct-running')) return;
  li.classList.remove('ct-pending');
  li.classList.add('ct-running');
  const mark = li.querySelector('.ct-mark');
  if (mark) mark.textContent = '◐';
}

/** 阶段三：审查完成（或历史恢复为已完成）时，全部检查项打勾、计数满值。 */
function completeReviewTasks(rt: CardRuntime): void {
  const R = realState(rt).review;
  if (!R) return;
  R.ordered.forEach((li) => {
    if (li.classList.contains('ct-done')) return;
    li.classList.remove('ct-pending', 'ct-running');
    li.classList.add('ct-done');
    const mark = li.querySelector('.ct-mark');
    if (mark) mark.textContent = '✓';
  });
  R.done = R.total;
  R.countEl.textContent = `${R.total} / ${R.total}`;
}

/** 阶段三：根据后端 review 进度文案推断当前正在执行的检查项并推进清单。
 *  机械层先跑（引用/数值/结构），语义层随后（含定向补检）；无法识别时逐项顺序推进。 */
function advanceReviewByDetail(rt: CardRuntime, detail: string): void {
  ensureReviewTasks(rt);
  const R = realState(rt).review;
  if (!R) return;
  const text = (detail || '').toLowerCase();
  let key = '';
  if (/机械层体检/.test(text)) key = '';
  else if (/引用|编号|来源格式|citation|ref/.test(text)) key = 'citation';
  else if (/数值|主张|数字|claim|evidence/.test(text)) key = 'claims';
  else if (/结构|章节|要素|structure/.test(text)) key = 'structure';
  else if (/图表|chart|渲染/.test(text)) key = 'charts';
  else if (/语义|证据|支撑|核对|semantic|补充检索/.test(text)) key = 'semantic';
  else if (/返工|重写|rework|致命/.test(text)) key = 'rework';
  if (key) {
    // 推进到该检查项：它前面的项全部标记完成，本身置为「进行中」（表示当前正在做这一项）
    const idx = REVIEW_CHECKS.findIndex((c) => c.key === key);
    REVIEW_CHECKS.slice(0, idx).forEach((c) => markReviewDone(rt, c.key));
    markReviewRunning(rt, key);
  }
  scrollDoc(rt);
}

/** 阶段二：为一次子任务事件挑选清单条目。
 *  后端子任务 query 与规划文本常不一致，故 start/done 按「当前活动条目」配对：
 *  start 占一个未完成条目并记为活动；done 优先复用活动条目，否则再按精确/顺序兜底。 */
function pickCollectItem(S: CollectTaskState, q: string | undefined): HTMLElement | undefined {
  const exact = S.items.get(normQ(q));
  if (exact && !exact.classList.contains('ct-done')) return exact;
  return S.ordered.find((li) => !li.classList.contains('ct-done'));
}

/** 阶段二：处理后端 progress 事件，实时更新任务清单（开始→进行中，完成→打勾 + 计数）。 */
function handleCollectProgress(rt: CardRuntime, data: RealProgressData): void {
  if (!alive(rt) || !data || !data.kind) return;
  // 报告审查阶段：构建并推进独立的「报告审查」清单，同时保留审查文案到工作卡日志
  if (data.kind === 'review') {
    handleReviewProgress(rt, data.detail || '');
    return;
  }
  // 跨会话记忆沉淀：本次验收结果已写入同主题记忆，提示「下次可增量续研」
  if (data.kind === 'memory') {
    const synth = realState(rt).work[2];
    if (synth) synth.log(data.detail || '本次结果已沉淀为同主题调研记忆，下次可直接增量续研');
    scrollDoc(rt);
    return;
  }
  if (data.kind === 'collect_timing') {
    // 阶段二实时计时：后端上报「从进入检索到此刻」的累计秒数，直接校准工作卡计时，
    // 不再依赖前端从点击确认那一刻开始数的本地时钟（本地时钟会漏掉审批前的检索/重试耗时）。
    applyCollectTiming(rt, data.seconds);
    return;
  }
  // 懒构建：极端时序下 collect 阶段已启动但清单尚未建好时，先补建
  if (!realState(rt).collect?.built) ensureCollectTasks(rt);
  const S = realState(rt).collect;
  if (!S) return;
  if (data.kind === 'subquery_start') {
    const li = pickCollectItem(S, data.query);
    if (!li || li.classList.contains('ct-done')) return;
    S.active = li;
    li.classList.remove('ct-pending');
    li.classList.add('ct-running');
    const mark = li.querySelector('.ct-mark');
    if (mark) mark.textContent = '◐';
    setCollectSub(rt, li, '检索中…', 'ct-sub-running');
  } else if (data.kind === 'subquery_done') {
    const S2 = realState(rt).collect;
    if (!S2) return;
    const li =
      (S2.active && !S2.active.classList.contains('ct-done') && S2.active) ||
      pickCollectItem(S2, data.query);
    if (!li) return;
    S2.active = undefined;
    markCollectDone(rt, li);
    const ok = !!data.has_content;
    const text = data.summary ? data.summary : ok ? '已完成' : '未找到相关内容';
    setCollectSub(rt, li, text, ok ? 'ct-sub-done' : 'ct-sub-empty');
    // 真实进度条：已完成子任务数 / 总子任务数（覆盖假推进）
    const ctrl = realState(rt).work[1];
    if (ctrl && S2.total > 0) ctrl.progress(S2.done / S2.total);
    // 真实日志：本任务检索结论
    if (ctrl) ctrl.log(text);
  }
  scrollDoc(rt);
}

/** 阶段二：按后端 query 定位对应清单条目。
 *  后端子任务 query 来自 DeepResearch 生成的短查询，与规划阶段的长子任务文本常不一致，
 *  因此先按文本精确匹配；匹配不到则按事件顺序兜底（取第一个未完成的条目），
 *  保证计数与打勾总能推进，不会卡在 0 / N。 */
function findCollectItem(S: CollectTaskState, q: string | undefined): HTMLElement | undefined {
  const exact = S.items.get(normQ(q));
  if (exact && !exact.classList.contains('ct-done')) return exact;
  const pending = S.ordered.find((li) => !li.classList.contains('ct-done'));
  return exact || pending;
}

/** 阶段二：把指定任务标记为已完成（打勾 + 计数），幂等。
 *  实时 progress 事件与历史恢复（restoreCollectTasks）共用，避免重复逻辑。 */
function markCollectDone(rt: CardRuntime, target: string | HTMLElement | undefined): boolean {
  const S = realState(rt).collect;
  if (!S) return false;
  const li =
    typeof target === 'string' || target === undefined ? findCollectItem(S, target) : target;
  if (!li || li.classList.contains('ct-done')) return false;
  li.classList.remove('ct-pending', 'ct-running');
  li.classList.add('ct-done');
  const mark = li.querySelector('.ct-mark');
  if (mark) mark.textContent = '✓';
  S.done = Math.min(S.total, S.done + 1);
  S.countEl.textContent = `${S.done} / ${S.total}`;
  return true;
}

/** 阶段二：在指定任务项下写入/更新动态子行（「检索中…」/「搜到 N 条来源…」）。
 *  子行挂在 .ct-body 内与任务标题上下排列；用 textContent 避免后端摘要里的尖括号注入。 */
function setCollectSub(rt: CardRuntime, target: string | HTMLElement | undefined, text: string, cls = ''): void {
  const S = realState(rt).collect;
  if (!S) return;
  const li = typeof target === 'string' || target === undefined ? findCollectItem(S, target) : target;
  if (!li) return;
  const body = li.querySelector<HTMLElement>('.ct-body') || li;
  let sub = body.querySelector<HTMLElement>('.ct-sub');
  if (!sub) {
    sub = document.createElement('div');
    sub.className = 'ct-sub';
    body.appendChild(sub);
  }
  sub.className = 'ct-sub' + (cls ? ' ' + cls : '');
  sub.textContent = text;
}

/** 由后端详情里的规划数据回填「审核通过的子任务」，作为阶段二任务清单的数据源。
 *  审批恢复 skip='plan' 时规划卡片不渲染，若不回填则任务清单无数据源、collect_done 无处可落。 */
function hydratePlanSubtasks(rt: CardRuntime, detail: RealRunDetail | null): void {
  if (rt.planSubtasks?.length) return;
  const planTasks = detail?.plan?.subtasks as Array<unknown> | undefined;
  const stageTasks = detail?.stage_data?.kind === 'plan'
    ? (detail.stage_data.subtasks || []) as Array<unknown>
    : undefined;
  const src: Array<unknown> = planTasks?.length ? planTasks : (stageTasks || []);
  const tasks = src
    .map((s) => typeof s === 'string' ? s : (s as { question?: string; dim?: string }).question || (s as { dim?: string }).dim || '')
    .map((s) => s.trim())
    .filter(Boolean);
  if (tasks.length) rt.planSubtasks = tasks;
}

/** 阶段二：加载历史时按后端持久化的 collect_done 恢复任务清单打勾态。
 *  数据源是审核通过的 plan 子任务；若 plan 未渲染（审批恢复 skip='plan'）
 *  则无清单数据源，直接跳过——此时检索阶段尚未开始，collect_done 也应为空。 */
function restoreCollectTasks(rt: CardRuntime, detail: RealRunDetail | null): void {
  if (!alive(rt)) return;
  const done = Array.isArray(detail?.collect_done) ? detail.collect_done : [];
  if (!done.length) return;
  hydratePlanSubtasks(rt, detail);
  if (!rt.planSubtasks?.length) return;
  if (!realState(rt).collect?.built) ensureCollectTasks(rt);
  const summaries = detail?.collect_summaries || {};
  for (const q of done) {
    markCollectDone(rt, q);
    const s = summaries[q] || summaries[normQ(q)];
    if (s) setCollectSub(rt, q, s, 'ct-sub-done');
  }
  scrollDoc(rt);
}

/** 阶段三：重新访问时恢复报告审查过程。
 *  后端把审查里程碑落盘在 progress.details['review']（最近一条在 stage_details.review），
 *  这里回填到阶段三工作卡的日志区，避免「审查做了什么」在刷新后彻底丢失。 */
function restoreReviewProcess(rt: CardRuntime, state: RealRunState | null): void {
  if (!alive(rt)) return;
  const lines = (state?.progress?.details?.review || []).filter(Boolean);
  const latest = state?.progress?.stage_details?.review || '';
  if (!lines.length && !latest) return;
  const S = realState(rt);
  if (!S.started[2]) startRealStage(rt, 2);
  const ctrl = S.work[2];
  if (!ctrl) return;
  const shown = lines.length ? lines : [latest];
  ctrl.restore(
    shown.map((t) => (t === latest && S.done[2] ? `审查完成：${t}` : t)),
  );
  // 同步恢复「报告审查」清单：已完成会话全部打勾，进行中按最后一条文案定位当前检查项
  ensureReviewTasks(rt);
  if (S.done[2]) completeReviewTasks(rt);
  else if (latest) advanceReviewByDetail(rt, latest);
  scrollDoc(rt);
}

/** 阶段产出卡片外壳：左侧强调条 + 标题/标签 + 可选元信息 + 主体内容。
 *  内容一律完整展开，不做内部滚动条（避免子任务被裁切）。 */
function stageCard(title: string, tag: string, meta: string, body: string): string {
  return `<div class="stage-card">
    <div class="stage-card-head">
      <div class="stage-card-title">${esc(title)}</div>
      ${tag ? `<div class="stage-card-tag">${esc(tag)}</div>` : ''}
    </div>
    ${meta ? `<div class="stage-card-meta">${meta}</div>` : ''}
    ${body}
  </div>`;
}

/** 元信息行：左标签 + 右内容 */
function stageMetaRow(key: string, valueHtml: string): string {
  return `<div class="stage-meta-row"><span class="stage-meta-key">${esc(key)}</span><span class="stage-meta-val">${valueHtml}</span></div>`;
}

/** 短枚举用胶囊标签展示（调研对象 / 调研维度） */
function stageChips(items: string[]): string {
  return `<span class="stage-chips">${items.map((i) => `<span class="stage-chip">${esc(i)}</span>`).join('')}</span>`;
}

/** 有序条目列表（子任务 / 章节 / 来源 / 结论），完整展示不裁切 */
function stageList(items: string[]): string {
  if (!items.length) return '<div class="stage-empty">暂无内容</div>';
  return `<ol class="stage-list">${items
    .map((t, i) => `<li><span class="stage-no">${i + 1}</span><span class="stage-text">${t}</span></li>`)
    .join('')}</ol>`;
}

function planHtml(data: StageData): string {
  const dims = (data.dims || []).filter(Boolean);
  const subs = data.subtasks || [];
  const memHtml = memoryMetaRow(data.memory, 'links');
  const meta = stageMetaRow('调研维度', dims.length ? stageChips(dims) : esc('—')) + memHtml;
  const body = `<div class="stage-card-subtitle">子任务</div>${stageList(
    subs.map((t) => esc(t.question || t.dim || '')),
  )}`;
  return stageCard('调研规划', `${subs.length} 项子任务`, meta, body);
}

/** 记忆命中行：同主题此前已验收运行被召回时，展示增量续研的复用情况（让用户感知「专业 agent 记忆」）。
 *  mode='links'：第一阶段只展示可沿用的检索链接（其余靠新检索补充）；
 *  mode='sections'：第三阶段只展示可参考的历史章节名。 */
function memoryMetaRow(mem: MemorySummary | null | undefined, mode: 'links' | 'sections'): string {
  if (!mem) return '';
  const reuse = mem.reuse || 0;
  const stale = mem.stale || 0;
  const sections = mem.sections || 0;
  const claims = mem.claims || 0;
  if (reuse + stale + sections + claims <= 0) return '';
  const topic = (mem.topic || '').trim();
  const when = (mem.updated_at || '').trim();
  const whenDate = when ? new Date(when.replace(' ', 'T') + (when.length <= 10 ? 'T00:00:00' : '')) : null;
  const whenText = whenDate && !isNaN(whenDate.getTime())
    ? `${whenDate.getMonth() + 1}月${whenDate.getDate()}日 ${fmtTime(whenDate)}`
    : '';
  const badge = `<span class="stage-memory-badge">🧠 命中历史调研</span>`;
  const topicText = topic
    ? `<div class="stage-memory-meta"><span class="stage-memory-topic">「${esc(topic)}」</span>${whenText ? `<span class="stage-memory-when">上次 ${esc(whenText)} 验收通过</span>` : ''}</div>`
    : '';
  const reuseSrcs = (mem.reuse_sources || []).filter((s) => s && s.url);
  const staleSrcs = (mem.stale_sources || []).filter((s) => s && s.url);
  const titleList = (mem.section_titles || []).filter(Boolean);

  if (mode === 'links') {
    // 第一阶段：优先展示可沿用链接；无 fresh 来源时也展示历史来源（标注需复核时效），避免空着
    const shown = reuseSrcs.length ? reuseSrcs : staleSrcs;
    if (!shown.length) return '';
    const isReuse = reuseSrcs.length > 0;
    const linkRows = shown
      .map((s) => {
        const name = esc(s.title || s.url || '');
        return `<a class="stage-memory-link" href="${esc(s.url || '#')}" target="_blank" rel="noopener noreferrer">${name}</a>`;
      })
      .join('');
    const stat = isReuse
      ? `${shown.length} 条可沿用来源`
      : `${shown.length} 条历史来源`;
    const note = isReuse
      ? '<span class="stage-memory-note">以上链接直接沿用，其余维度由新检索补充</span>'
      : '<span class="stage-memory-note">历史来源时效待复核，本次将重新检索确认后再引用</span>';
    return `<div class="stage-meta-row stage-memory-row"><span class="stage-meta-key">${isReuse ? '沿用检索' : '历史来源'}</span><span class="stage-meta-val stage-memory-val">
  <div class="stage-memory-head">${badge}<span class="stage-memory-stat">${stat}</span></div>
  ${topicText}
  <div class="stage-memory-links">${linkRows}</div>
  ${note}
</span></div>`;
  }

  // 第三阶段：只展示可参考的历史章节名（结合新资料重新整理）
  if (!titleList.length) return '';
  const titleRows = titleList
    .map((t, i) => `<span class="stage-memory-sec"><span class="stage-memory-sec-no">${i + 1}</span>${esc(String(t))}</span>`)
    .join('');
  const note = '<span class="stage-memory-note">参考上述章节结构，结合本次新资料重新整理</span>';
  return `<div class="stage-meta-row stage-memory-row"><span class="stage-meta-key">参考章节</span><span class="stage-meta-val stage-memory-val">
  <div class="stage-memory-head">${badge}<span class="stage-memory-stat">${titleList.length} 个历史章节</span></div>
  ${topicText}
  <div class="stage-memory-secs">${titleRows}</div>
  ${note}
</span></div>`;
}

function outlineHtml(data: StageData): string {
  const sections = data.subtasks || [];
  const memHtml = memoryMetaRow(data.memory, 'sections');
  // 章节圆圈进度：每个章节前有一个状态圆圈（待撰写○ / 撰写中◐ / 已完成✓），
  // 撰写阶段由 startSectionTicks 按时序推进点亮，确认完成后全部点亮。
  const sectionItems = sections.map((t, i) =>
    `<li class="sec-item sec-pending" data-sec="${i}"><span class="sec-dot">○</span><span class="stage-text">${esc(t.question || t.dim || '')}</span></li>`
  ).join('');
  const body = `<div class="stage-card-subtitle">章节</div><ol class="stage-list sec-list">${sectionItems}</ol>`;
  return stageCard('报告大纲', `${sections.length} 章`, memHtml, body);
}

/** 本章进度点亮器：后端无章节级流式事件，按「撰写耗时」对大纲圆圈做视觉推进，
 *  只为让用户看到「正在写第 N 章」的节奏；全部完成由 finishRealStage 强制点亮。 */
function startSectionTicks(rt: CardRuntime): void {
  const el = rt.stageEls[2];
  if (!el || !alive(rt)) return;
  const items = Array.from(el.querySelectorAll<HTMLElement>('.sec-item'));
  if (!items.length) return;
  const S = realState(rt);
  // 幂等：重复启动（审批确认 + stage 事件）只保留一个定时器
  if (S.sectionTick) window.clearInterval(S.sectionTick);
  const total = items.length;
  let cur = 0;
  const light = (i: number, cls: 'sec-running' | 'sec-done') => {
    const li = items[i];
    if (!li || li.classList.contains('sec-done')) return;
    li.classList.remove('sec-pending', 'sec-running');
    li.classList.add(cls);
    const dot = li.querySelector('.sec-dot');
    if (dot) dot.textContent = cls === 'sec-done' ? '✓' : '◐';
  };
  light(0, 'sec-running');
  const timer = window.setInterval(() => {
    if (!alive(rt) || !el.isConnected) {
      window.clearInterval(timer);
      return;
    }
    if (cur < total - 1) {
      light(cur, 'sec-done');
      cur += 1;
      light(cur, 'sec-running');
    }
  }, 2400);
  rt.timers.push(timer);
  S.sectionTick = timer;
}

/** 「查看来源」小按钮：嵌在「检索完成，已获取真实来源。」这句话右侧同一行，点击弹窗查看完整来源列表。 */
function sourcesButtonHtml(): string {
  return `<button type="button" class="sources-open-btn sources-open-sm" data-act="open-sources">
    <svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"></path><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"></path></svg>
    查看来源
  </button>`;
}

/** 阶段二来源数据登记：数据写入 runtime 供弹窗读取。
 *  按钮不单独占位，随阶段完成的「检索完成，已获取真实来源。」结果行一起渲染（见 finishRealStage）。 */
function sourcesHtml(rt: CardRuntime, data: StageData): string {
  rt.sources = data.sources || [];
  rt.sourcesRejected = data.sources_rejected?.length || 0;
  return '';
}

/** 「查看来源」弹窗：复用审批历史弹窗的 modal 样式，列表带滚动条容纳大量来源。 */
function openSourcesModal(rt: CardRuntime): void {
  const srcs = rt.sources || [];
  document.getElementById('sourcesModal')?.remove();
  const rejected = rt.sourcesRejected || 0;
  const body = srcs.length
    ? `<div class="stage-list-scroll sources-modal-list">${stageList(
        srcs.map(
          (s) =>
            `<a href="${esc(s.url || '#')}" target="_blank" rel="noopener noreferrer">${esc(s.title || s.url || '')}</a>${
              s.grade
                ? `<b class="src-grade" title="${esc(s.grade_reason || '')}">${esc(s.grade)}</b>`
                : ''
            }`,
        ),
      )}</div>${
        rejected ? `<div class="sources-modal-note">另有 ${rejected} 条低质来源已在准入阶段被拒收</div>` : ''
      }`
    : '<div class="hitl-empty">暂无检索来源。</div>';

  const overlay = document.createElement('div');
  overlay.className = 'modal-overlay';
  overlay.id = 'sourcesModal';
  overlay.innerHTML = `
    <div class="modal modal-wide">
      <div class="modal-head">
        <div class="modal-title">检索来源 <span class="modal-sub">SOURCES · ${esc(String(srcs.length))} 条</span></div>
        <button class="close-btn" data-act="close-sources">✕ 关闭</button>
      </div>
      ${body}
    </div>`;
  document.body.appendChild(overlay);

  const close = () => overlay.remove();
  overlay.querySelector('[data-act="close-sources"]')?.addEventListener('click', close);
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) close();
  });
  const onKey = (e: KeyboardEvent) => {
    if (e.key === 'Escape') {
      close();
      window.removeEventListener('keydown', onKey);
    }
  };
  window.addEventListener('keydown', onKey);
}

function claimsHtml(data: StageData): string {
  const claims = data.claims || [];
  const meta =
    data.coverage != null ? stageMetaRow('覆盖度', `${Math.round((data.coverage || 0) * 100)}%`) : '';
  const body = stageList(
    claims.map(
      (c) =>
        `<span class="stage-strength">${esc(c.strength || '—')}</span>${esc(c.text || '')}`,
    ),
  );
  return stageCard('已核查结论', `${claims.length} 条`, meta, body);
}

/** 进行中：token/花费 显示为「—」占位（不展示 demo 的假值） */
function resetRealCost(rt: CardRuntime): void {
  const foot = q(rt, '.card-footer .msg-foot');
  if (!foot) return;
  const chips = foot.querySelectorAll<HTMLElement>('.msg-cost');
  if (chips[0]) chips[0].textContent = 'token —';
  if (chips[1]) chips[1].textContent = '¥—';
}

/** 报告完成后把卡片底部的 token/花费 改成真实值 */
function updateRealCost(rt: CardRuntime, m: RealMetrics): void {
  const foot = q(rt, '.card-footer .msg-foot');
  if (!foot) return;
  const chips = foot.querySelectorAll<HTMLElement>('.msg-cost');
  const tokens = m.token_consumed_total || 0;
  const cost = m.cost || 0;
  const tokLabel = tokens >= 1000 ? `${(tokens / 1000).toFixed(1)}k` : `${tokens}`;
  if (chips[0]) chips[0].textContent = `token ${tokLabel}`;
  if (chips[1]) chips[1].textContent = `¥${cost.toFixed(2)}`;
  if (chips[3]) {
    chips[3].textContent =
      m.elapsed_seconds != null ? `耗时 ${mmss(Math.round(m.elapsed_seconds))}` : '耗时 —';
  }
  // 阶段真实耗时（回放时覆盖本地动画计时）
  if (m.stage_seconds) applyStageDurations(rt, m.stage_seconds);
}

/** 把后端记录的真实阶段耗时写入 work card（回放时覆盖本地动画计时） */
function applyStageDurations(rt: CardRuntime, stageSeconds: Record<string, number>): void {
  const idxByStage: Record<string, number> = { align: 0, collect: 1, synthesize: 2 };
  const S = realState(rt);
  for (const key of Object.keys(stageSeconds)) {
    const i = idxByStage[key];
    if (i == null) continue;
    const seconds = Math.round(stageSeconds[key] || 0);
    // 在途阶段：用工作卡的 syncElapsed 平移起点，避免被 700ms 心跳立即覆盖回旧值
    const ctrl = S.work[i];
    if (ctrl && !S.done[i]) {
      ctrl.syncElapsed(seconds);
      continue;
    }
    const el = rt.stageEls[i]?.querySelector<HTMLElement>('[data-el="t"]');
    if (el) el.textContent = mmss(seconds);
  }
}

/** 阶段二实时计时校准：后端累计耗时 = 已落盘基数 + 本轮在途耗时。
 *  在线订阅时后端上报「本轮从进入检索到此刻」的秒数，恢复/续跑时 state 里已有落盘值，
 *  两者叠加才是阶段二该显示的真实总耗时（含审批前的检索、空结果重试、补检索）。 */
function applyCollectTiming(rt: CardRuntime, seconds: number | undefined): void {
  if (!alive(rt) || seconds == null) return;
  const S = realState(rt);
  const base = S.collectBase || 0;
  const total = base + Math.max(0, seconds);
  const ctrl = S.work[1];
  if (ctrl) {
    ctrl.syncElapsed(total);
  } else {
    const el = rt.stageEls[1]?.querySelector<HTMLElement>('[data-el="t"]');
    if (el) el.textContent = mmss(Math.round(total));
  }
  S.collectElapsed = total;
}

function mountRealCard(report: Report, depth: ReportDepth, query: string, runId: string): CardRuntime {
  const chat = document.getElementById('chat')!;
  const id = `${report.id}-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
  chat.insertAdjacentHTML('beforeend', cardHtml(id, report, depth, query, REAL_STEP_LABELS));
  const card = chat.querySelector<HTMLElement>(`.research-card[data-card="${id}"]`)!;
  const rt: CardRuntime = {
    card, report, depth, stages: buildRealStages(depth), index: 0, waiting: false, finished: false,
    tail: card, threadId: id, hitlResolve: null, stageEls: [], wcSeq: 0, timers: [],
    resumeStage: 0, resumeHitlDone: false, researchMsgIndex: -1, conv: null,
    savedDocHtml: '', reportShown: false, query, real: true, runId,
  };
  runtimes.set(card, rt);
  threads.set(id, rt);
  liveCards.add(rt);
  activeRuntime = rt;
  hideFollowDock();
  lockPageScroll(true);
  resetRealCost(rt); // 进行中先不显示假的 token/花费
  window.setTimeout(() => drawLines(rt), 300);
  return rt;
}

/** 两级 HITL 审批流程：调研规划审核 → 报告大纲审核。
 *
 * 返回的 awaitDecision(round) 弹出对应审批面板；用户 confirm / retry 后 resume SSE，
 * 收到下一个 approval 事件则递归进入下一轮审核，直到 done。 */
function createDecisionFlow(
  rt: CardRuntime,
  runId: string,
  stageData?: StageData | null,
): (round: 'plan' | 'outline', data?: StageData | null, stageSeconds?: Record<string, number>) => Promise<void> {
  const awaitDecision = (
    round: 'plan' | 'outline',
    data?: StageData | null,
    stageSeconds?: Record<string, number>,
  ): Promise<void> =>
    new Promise<void>((resolve) => {
      if (round === 'outline') {
        finishRealStage(rt, 1); // collect 检索完成
        // 审批期间只显示阶段三标题（不启动工作卡/计时器），确认后再真正开始撰写
        if (!rt.stageEls[2]) {
          const el = startStage(rt, 2);
          rt.stageEls[2] = el;
          setStepperState(rt, 2, 'idle');
        }
        openPanel(rt, '报告大纲已生成，请确认是否继续？');
        setBanner(rt, '报告大纲已生成，等待用户审批...');
      } else {
        finishRealStage(rt, 0); // align 规划已完成
        openPanel(rt, '调研计划已生成，请确认是否继续？');
        setBanner(rt, '调研计划已生成，等待用户审批...');
      }
      // ★ 渲染待审内容：大纲需在 stageEls[2] 启动后渲染，规划在 stageEls[0]
      const payload = data ?? stageData;
      if (payload) renderStageOutput(rt, payload);
      if (stageSeconds) applyStageDurations(rt, stageSeconds);
      setStatus('等待用户审批', 'idle');
      rt.realOnDecision = async (decision, feedback) => {
        closePanel(rt);
        setBanner(rt, decision === 'confirm' ? '已确认，继续执行...' : '已打回，正在重新生成...');
        if (decision === 'retry') {
          // 打回重做：把当前阶段重置为「进行中」，重新显示进度条
          const idx = round === 'plan' ? 0 : 2;
          restartRealStage(rt, idx);
          // 立刻把用户填的修改意见写在阶段标题下（重做结果追加在其后）
          insertFeedbackNote(rt, idx, round === 'plan' ? '调研规划' : '报告大纲', feedback);
        }
        const res = await realAction(runId, decision, feedback);
        // 后端 action 端点只改状态、不执行阶段；按返回的 next_action 决定是否续跑
        if (!res || res.next_action !== 'resume') {
          setBanner(rt, '审批未生效，未继续执行');
          return;
        }
        // 确认大纲后立即启动撰写工作卡：进度条随报告生成实时走，
        // 不再等后端写完才由 synthesize 事件创建（那样会显示 00:00）
        if (decision === 'confirm' && round === 'outline') {
          startRealStage(rt, 2);
          startSectionTicks(rt);
        }
        // confirm 与 retry 都要 resume：后端按 action 决定推进下一阶段还是重新生成当前内容
        resumeRealResearch(runId, (ev) => {
          if (ev.type === 'stage') {
            const idx = REAL_STAGE_INDEX[ev.stage] ?? -1;
            if (idx < 0) return;
            for (let k = 0; k < idx; k++) finishRealStage(rt, k);
            startRealStage(rt, idx);
            renderStageOutput(rt, ev.data);
          } else if (ev.type === 'progress') {
            handleCollectProgress(rt, ev.data);
          } else if (ev.type === 'review') {
            handleReviewProgress(rt, ev.data.detail || '');
          } else if (ev.type === 'approval') {
            const next = ev.hint === 'outline' ? 'outline' : 'plan';
            void awaitDecision(next, ev.data, ev.stage_seconds).then(resolve);
          } else if (ev.type === 'done') {
            resolve();
          } else if (ev.type === 'error') {
            resolve();
          }
        });
      };
    });
  return awaitDecision;
}

async function sendRealResearch(query: string): Promise<string | null> {
  dockComposer();
  document.getElementById('welcome')?.remove();
  hideFollowDock();
  setDepthLocked(true);

  const chat = document.getElementById('chat')!;
  const depth = state.depth;
  const model = state.model === 'pro' ? 'pro' : 'flash';
  // 会话由后端创建（run_id 由服务端生成，避免前端自造 id 冲突）
  const created = await createResearch({ intent: query, depth, model });
  if (!created) {
    setStatus('创建失败', 'idle');
    return null;
  }
  const runId = created.run_id;

  const placeholder = makePlaceholderReport(runId, query);
  chat.insertAdjacentHTML('beforeend', userMsgHtml(query));
  const rt = mountRealCard(placeholder, depth, query, runId);
  // 第一次进入即显示完整卡片 + 阶段一进行中进度条（不等 SSE）
  startRealStage(rt, 0);
  setStatus('正在规划调研…', 'busy');
  scrollToCard();

  const finishReal = async (): Promise<void> => {
    if (!alive(rt)) return;
    const detail = await getRealRun(runId);
    // 后端仍在审批等待中：不提前标记完成，避免关闭待审面板
    if (detail?.status === 'waiting_approval') return;
    closePanel(rt); // 确保审批面板关闭（如跳过大纲审批直接 done）
    if (detail?.report) {
      rt.report = mapRealReport(runId, query, depth, detail.report, detail.plan, detail.outline);
    }
    finishRealStages(rt);
    finishCard(rt);
    if (detail?.metrics) updateRealCost(rt, detail.metrics);
    void showHitlInfo(rt, runId); // 最终面板固定展示 HITL（无干预也显式说明）
    void loadRealHistory(); // 完成后刷新后端历史
  };

  // 两级 HITL：调研规划审核 → 报告大纲审核
  const awaitDecision = createDecisionFlow(rt, runId);

  const close = startRealResearch(runId, (ev) => {
    if (ev.type === 'stage') {
      const idx = REAL_STAGE_INDEX[ev.stage] ?? -1;
      if (idx < 0) return;
      // SSE 的 stage 事件表示「该阶段开始」（上一阶段已结束）：把之前阶段标完成，当前阶段置运行中
      for (let k = 0; k < idx; k++) finishRealStage(rt, k);
      startRealStage(rt, idx);
      // 把真实产出（计划/来源/结论）写进对应阶段，让用户看到中间过程
      renderStageOutput(rt, ev.data);
    } else if (ev.type === 'progress') {
      handleCollectProgress(rt, ev.data);
    } else if (ev.type === 'review') {
      const synth = realState(rt).work[2];
      if (synth) synth.log(ev.data.detail || '报告审查中…');
      scrollDoc(rt);
    } else if (ev.type === 'approval') {
      // 待审内容（调研规划 / 报告大纲）由 createDecisionFlow 渲染到对应阶段
      const round = ev.hint === 'outline' ? 'outline' : 'plan';
      void awaitDecision(round, ev.data, ev.stage_seconds).then(finishReal);
    } else if (ev.type === 'done') {
      close();
      void finishReal();
    } else if (ev.type === 'error') {
      close();
      setStatus('运行异常', 'idle');
    }
  });

  // 启动后延迟刷新一次后端历史（让「进行中」尽快出现在侧栏）
  window.setTimeout(() => void loadRealHistory(), 1000);
  // 静默同步地址（视图已在渲染中，不触发路由恢复）：刷新后仍能直达该会话
  setPath({ name: 'research', id: runId });
  return runId;
}

/** 内部阶段 → 前端三步阶段下标：plan→0，research→1，outline/report/done→2。 */
function realStageIndexFromState(state: RealRunState | null): number {
  const st = state?.progress?.stage || '';
  if (st === 'plan') return 0;
  if (st === 'research') return 1;
  if (st === 'outline' || st === 'report' || st === 'done') return 2;
  return 0;
}

/** 按 artifacts 索引 + 详情中的产物本体恢复各阶段中间产物（兼容无索引的旧记录）。
 *  skip 用于审批恢复：待审内容由 createDecisionFlow 渲染，避免重复。 */
function restoreArtifacts(
  rt: CardRuntime,
  detail: RealRunDetail | null,
  skip?: 'plan' | 'outline',
): void {
  // 阶段文档区是懒创建的：先按阶段顺序建好已有产物的节点，否则 appendStageOutput 会丢失内容，
  // 且晚建的阶段会被追加到文档末尾。审批恢复只建到上一阶段，待审阶段由 createDecisionFlow 建。
  const originalIndex = rt.index;
  const lastNeeded = skip ? (skip === 'outline' ? 1 : 0) : rt.stages.length - 1;
  for (let i = 0; i <= lastNeeded; i++) {
    if (!rt.stageEls[i]) startStage(rt, i);
  }
  rt.index = originalIndex;
  // HITL 反馈回显：把用户当初填的修改意见还原到对应阶段。
  // plan_feedback / outline_feedback 是「覆盖写」，多轮打回只剩最后一条；
  // 优先按 hitl_events 逐轮还原，避免多轮意见在 UI 上也丢失。
  const retryFeedback = (stage: string): string[] =>
    (detail?.hitl_events || [])
      .filter((e) => e.stage === stage && e.action === 'retry')
      .map((e) => (e.feedback || '').trim())
      .filter(Boolean);
  const planRounds = retryFeedback('plan');
  const planFeedback = planRounds.length ? planRounds : [(detail?.plan_feedback || '').trim()].filter(Boolean);
  planFeedback.forEach((fb) => {
    if (rt.stageEls[0]) insertFeedbackNote(rt, 0, '调研规划', fb);
  });
  const outlineRounds = retryFeedback('outline');
  const outlineFeedback = outlineRounds.length ? outlineRounds : [(detail?.outline_feedback || '').trim()].filter(Boolean);
  outlineFeedback.forEach((fb) => {
    if (rt.stageEls[2]) insertFeedbackNote(rt, 2, '报告大纲', fb);
  });
  // 产物本体（detail.plan/sources/outline）才是事实源；artifacts 只是索引，老记录没有索引也要能显示
  let planShown = false;
  if (skip !== 'plan' && detail?.plan && ((detail.plan.subtasks || []).length || (detail.plan.dims || []).length)) {
    renderStageOutput(rt, {
      kind: 'plan',
      dims: detail.plan.dims || [],
      subtasks: (detail.plan.subtasks || []).map((s) => ({ question: s, status: 'pending' })),
      sources: [], claims: [], claims_count: 0,
      memory: detail.stage_data?.kind === 'plan' ? (detail.stage_data.memory ?? detail.memory ?? null) : (detail.memory ?? null),
    });
    planShown = true;
  }
  if (!planShown && skip !== 'plan' && detail?.stage_data?.kind === 'plan') {
    renderStageOutput(rt, { ...detail.stage_data, memory: detail.stage_data.memory ?? detail.memory ?? null });
    planShown = true;
  }
  const sources = detail?.sources || [];
  if (sources.length) {
    renderStageOutput(rt, {
      kind: 'sources',
      sources: sources.map((s) => ({ title: s.title, url: s.url })),
      claims_count: sources.length,
    });
  }
  const sections = detail?.outline || [];
  if (skip !== 'outline') {
    if (sections.length) {
      renderStageOutput(rt, {
        kind: 'outline',
        dims: sections,
        subtasks: sections.map((s) => ({ question: s, status: 'pending' })),
        sources: [], claims: [], claims_count: 0,
        memory: detail?.memory ?? null,
      });
    } else if (detail?.stage_data?.kind === 'outline') {
      renderStageOutput(rt, { ...detail.stage_data, memory: detail.stage_data.memory ?? detail.memory ?? null });
    }
  }
  // 恢复阶段二实时任务清单的打勾态（已完成子任务持久化在后端 collect_done）
  restoreCollectTasks(rt, detail);
}

/** 审批记录（阶段 / 动作 / 用户输入），同一阶段可有多条 */
type HitlRecord = HitlEvent;

/** 内部阶段 → 展示名（后端老记录没有 stage_label 时兜底） */
const HITL_STAGE_LABEL: Record<string, string> = {
  plan: '调研规划',
  outline: '报告大纲',
};
const HITL_ACTION_LABEL: Record<string, string> = {
  confirm: '确认通过',
  retry: '打回重做',
};

/** 老记录没有结构化事件时，从阶段历史 note 里解析出审批记录 */
function parseHitlNotes(history: { at?: string; note?: string }[]): HitlRecord[] {
  return history
    .filter((h) => /用户|审批/.test(h.note || ''))
    .map((h) => {
      const note = h.note || '';
      const stageKey = (note.match(/(plan|outline)/) || [])[1] || '';
      const feedback = note.includes('：') ? note.split('：').slice(1).join('：').trim() : '';
      return {
        at: h.at || '',
        stage: stageKey,
        stage_label: HITL_STAGE_LABEL[stageKey] || '人工审批',
        action: /打回|重做/.test(note) ? 'retry' : 'confirm',
        feedback,
      };
    });
}

/** 拉取审批记录：优先用后端结构化事件，老记录回退到阶段历史解析 */
async function fetchHitlEvents(rt: CardRuntime): Promise<HitlRecord[]> {
  let events: HitlRecord[] = rt.hitlEvents ?? [];
  if (rt.runId) {
    const st = await getRealState(rt.runId);
    if (st?.hitl_events?.length) {
      events = st.hitl_events;
      rt.hitlEvents = events;
    } else if (st?.progress?.history?.length) {
      events = parseHitlNotes(st.progress.history);
      rt.hitlEvents = events;
    }
  }
  return events;
}

/** 调研结束后：开放「审批历史」入口（记录详情放在弹窗里，不再占用卡片版面） */
async function showHitlInfo(rt: CardRuntime, runId: string, fallback?: RealRunState | null): Promise<void> {
  if (!alive(rt)) return;
  const st = (await getRealState(runId)) || fallback;
  if (!alive(rt)) return;
  rt.hitlEvents =
    st?.hitl_events?.length ? st.hitl_events : st?.progress?.history?.length ? parseHitlNotes(st.progress.history) : rt.hitlEvents || [];
  const btn = hitlHistoryBtn(rt);
  if (btn) btn.hidden = false;
}

/** 打开「审批历史」弹窗：按阶段列出人工确认 / 打回记录与用户输入 */
async function openHitlHistory(rt: CardRuntime): Promise<void> {
  document.getElementById('hitlHistoryModal')?.remove();
  const events = await fetchHitlEvents(rt);
  const body = events.length
    ? `<ul class="hitl-records">${events
        .map((e) => {
          const stage = e.stage_label || HITL_STAGE_LABEL[e.stage || ''] || e.stage || '人工审批';
          const action = HITL_ACTION_LABEL[e.action || ''] || e.action || '审批';
          const retry = e.action === 'retry';
          const text = (e.feedback || '').trim();
          return `<li class="hitl-record">
            <div class="hitl-record-head">
              <span class="hitl-record-stage">${esc(stage)}</span>
              <span class="hitl-record-action ${retry ? 'is-retry' : 'is-confirm'}">${esc(action)}</span>
              <span class="hitl-record-time">${esc(e.at || '')}</span>
            </div>
            ${text ? `<div class="hitl-record-text">${esc(text)}</div>` : ''}
          </li>`;
        })
        .join('')}</ul>`
    : '<div class="hitl-empty">本次调研全程自动完成，未触发人工确认环节。</div>';

  const overlay = document.createElement('div');
  overlay.className = 'modal-overlay';
  overlay.id = 'hitlHistoryModal';
  overlay.innerHTML = `
    <div class="modal modal-wide">
      <div class="modal-head">
        <div class="modal-title">审批历史 <span class="modal-sub">APPROVAL HISTORY · HITL</span></div>
        <button class="close-btn" id="closeHitl">✕ 关闭</button>
      </div>
      ${body}
    </div>`;
  document.body.appendChild(overlay);

  const close = () => overlay.remove();
  overlay.querySelector('#closeHitl')?.addEventListener('click', close);
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) close();
  });
  const onKey = (e: KeyboardEvent) => {
    if (e.key === 'Escape') {
      close();
      window.removeEventListener('keydown', onKey);
    }
  };
  window.addEventListener('keydown', onKey);
}


/** 回放时从已保存的阶段耗时恢复计时（老记录缺 synthesize 时用总耗时反推）。 */
function restoredStageSeconds(detail: RealRunDetail | null): Record<string, number> {
  const saved = detail?.metrics?.stage_seconds || detail?.stage_seconds || {};
  const align = saved.align || 0;
  const collect = saved.collect || 0;
  const synthesize = saved.synthesize || Math.max(0, (detail?.elapsed_seconds || 0) - align - collect);
  return { align, collect, synthesize };
}

/** 阶段二已落盘的实时耗时（progress.stage_seconds.collect）：续跑/轮询前的累计基数。
 *  与 metrics 里的最终 collect 不同，它在阶段二在途期间就已写入，用于在线计时基线。 */
function restoredCollectBase(state: RealRunState | null): number {
  const perStage = state?.progress?.stage_seconds;
  return Math.max(0, Math.round((perStage?.collect || 0) || 0));
}

/** 恢复阶段二计时基线：把已落盘的累计耗时写进 State，阶段二在途时作为起始秒数，
 *  后续在线 collect_timing 事件在此基础上继续叠加，避免「刷新后计时从 0 重来」。 */
function restoreCollectProcessTiming(rt: CardRuntime, state: RealRunState | null): void {
  const S = realState(rt);
  const base = restoredCollectBase(state);
  S.collectBase = base;
  if (!base) return;
  S.collectElapsed = base;
  const ctrl = S.work[1];
  if (ctrl && !S.done[1]) ctrl.syncElapsed(base);
}

/** 点击会话卡片：加载全局状态 → 按 next_action 渲染报告 / 恢复审批 / 从保存阶段断点续跑。 */
export async function openRealRun(runId: string): Promise<void> {
  // 先把 composer 移出 chat，避免清空 chat 时误删
  dockComposer();
  const chat = document.getElementById('chat')!;
  // 路由已铺好骨架时直接复用（根元素加 data-view="research" 供过渡编排识别）；
  // 若被其它入口直接调用（chat 里是上一份内容），则先清空并准备挂载点。
  if (!chat.querySelector('[data-view="research"]')) chat.innerHTML = '';
  const host = chat.querySelector<HTMLElement>('[data-view="research"]') ?? document.createElement('div');
  if (!host.isConnected) {
    host.dataset.view = 'research';
    chat.appendChild(host);
  }
  // 卡片点击即并行拉取详情与全局状态（阶段 / 进度 / 中间产物注册表）
  const [detail, state] = await Promise.all([getRealRun(runId), getRealState(runId)]);
  if (!detail) {
    // 后端已无此记录（被删除 / 服务重启后丢失）：刷新历史清掉失效条目
    void loadRealHistory();
    host.innerHTML = `<div class="research-card"><div class="main-card"><div class="document-area" style="padding:24px;color:var(--ink-dim);">该调研记录已不存在（可能已删除，或后端服务曾重启导致记录丢失）。请从左侧列表选择现有记录，或发起新的调研。</div></div></div>`;
    setStatus('记录已失效', 'idle');
    return;
  }
  document.getElementById('welcome')?.remove();
  host.innerHTML = '';
  hideFollowDock();
  setDepthLocked(true);
  // 恢复任务自身的深度（不再硬编码 deep），并显示对应 UI
  const depth: ReportDepth = (detail.depth || state?.meta.depth) === 'simple' ? 'simple' : 'deep';
  setDepthUI(depth);

  // 以全局状态的 next_action 为准；旧后端无该字段时按 status 推导
  const nextAction = state?.next_action ?? (
    detail.status === 'completed' ? 'report'
      : detail.status === 'waiting_approval' ? 'approval'
        : detail.status === 'failed' ? 'error' : 'resume'
  );
  const elapsed = detail.elapsed_seconds ?? 0;
  // 追问历史：供追问栏「历史追问」面板使用（面板在 finishCard 里渲染）
  const loadedFollowups = detail.followups || [];

  if (nextAction === 'report' && detail.report) {
    const mapped = mapRealReport(
      runId, detail.report.topic || '真实调研', depth, detail.report, detail.plan, detail.outline,
    );
    const rt = mountRealCard(mapped, depth, mapped.topic, runId);
    rt.followups = loadedFollowups;
    restoreArtifacts(rt, detail);
    // 用已保存的真实阶段耗时启动工作卡，避免回放时全部显示 00:00
    const secs = restoredStageSeconds(detail);
    const perStage = [secs.align, secs.collect, secs.synthesize];
    for (let i = 0; i < rt.stages.length; i++) startRealStage(rt, i, perStage[i] || 0);
    // 已完成会话：先回填审查过程，再统一收尾（否则收尾会清掉工作卡）
    restoreReviewProcess(rt, state);
    finishRealStages(rt);
    finishCard(rt);
    updateRealCost(rt, { ...(detail.metrics || {}), stage_seconds: secs });
    void showHitlInfo(rt, runId, state);
    scrollToCard();
    return;
  }

  if (nextAction === 'approval') {
    // 恢复中断态：展示卡片 + 审批面板 + 待审内容（调研规划或报告大纲）
    const placeholder = makePlaceholderReport(runId, '真实调研（待审批）');
    const rt = mountRealCard(placeholder, depth, '真实调研（待审批）', runId);
    rt.followups = loadedFollowups;
    const round = (state?.meta.awaiting || detail.awaiting) === 'outline' ? 'outline' : 'plan';
    // 先按顺序建好阶段文档并回填已完成产物（阶段一规划、阶段二来源），否则待审轮次结束后
    // 阶段一会被后续 stage 事件懒创建到文档末尾；待审产物本身交给 createDecisionFlow 渲染
    restoreArtifacts(rt, detail, round);
    if (round === 'outline') finishRealStage(rt, 0); // 规划阶段在恢复时即标记完成，不留到收尾
    restoreCollectProcessTiming(rt, state);
    const awaitDecision = createDecisionFlow(rt, runId, detail.stage_data);
    // awaitDecision 的同步部分会建好阶段卡片，并用后端真实耗时覆盖本地计时
    void awaitDecision(round, detail.stage_data, detail.stage_seconds).then(async () => {
      const d2 = await getRealRun(runId);
      if (d2?.report) {
        rt.report = mapRealReport(runId, '真实调研', depth, d2.report, d2.plan, d2.outline);
      }
      finishRealStages(rt);
      finishCard(rt);
      if (d2?.metrics) updateRealCost(rt, d2.metrics);
      void showHitlInfo(rt, runId);
      void loadRealHistory();
    });
    updateRealCost(rt, {
      elapsed_seconds: detail.elapsed_seconds,
      stage_seconds: detail.stage_seconds,
    });
    scrollToCard();
    return;
  }

  // 断点续跑：按全局状态保存的阶段恢复 UI，再订阅 SSE 继续推进（pending 视为尚未启动的续跑）
  if (nextAction === 'resume') {
    const isPending = detail.status === 'pending';
    const label = isPending ? '真实调研（待启动）' : '真实调研（进行中）';
    const placeholder = makePlaceholderReport(runId, label);
    const rt = mountRealCard(placeholder, depth, label, runId);
    rt.followups = loadedFollowups;
    restoreArtifacts(rt, detail);
    const idx = Math.min(realStageIndexFromState(state), rt.stages.length - 1);
    // 已完成阶段用保存的真实耗时起表，回放不再显示 00:00
    const secs = restoredStageSeconds(detail);
    const perStage = [secs.align, secs.collect, secs.synthesize];
    for (let k = 0; k < idx; k++) {
      startRealStage(rt, k, perStage[k] || 0);
      finishRealStage(rt, k);
    }
    startRealStage(rt, idx, elapsed);
    // 断点续跑：把已落盘的阶段二打勾态与阶段三审查过程先恢复，再继续订阅 SSE
    restoreCollectTasks(rt, detail);
    restoreCollectProcessTiming(rt, state);
    restoreReviewProcess(rt, state);
    if (elapsed > 0 || detail.stage_seconds) {
      updateRealCost(rt, { elapsed_seconds: elapsed, stage_seconds: secs });
    }
    setStatus(isPending ? '准备中' : '调研进行中', 'busy');
    setBanner(rt, `${rt.stages[idx]?.title || '调研'}（从断点继续）…`);
    resumeRealResearch(runId, (ev) => {
      if (ev.type === 'stage') {
        const i = REAL_STAGE_INDEX[ev.stage] ?? -1;
        if (i < 0) return;
        for (let k = 0; k < i; k++) finishRealStage(rt, k);
        startRealStage(rt, i, elapsed);
        if (ev.data) renderStageOutput(rt, ev.data);
      } else if (ev.type === 'progress') {
        handleCollectProgress(rt, ev.data);
      } else if (ev.type === 'review') {
        // 报告已生成 → 审查开工：构建「报告审查」清单并推进，审查文案同步记入日志
        handleReviewProgress(rt, ev.data.detail || '');
      } else if (ev.type === 'approval') {
        // 续跑途中到达审核点（调研规划或报告大纲）：门控仍由审批面板承担
        const awaitDecision = createDecisionFlow(rt, runId, ev.data ?? detail.stage_data);
        void awaitDecision(ev.hint === 'outline' ? 'outline' : 'plan', ev.data, ev.stage_seconds).then(async () => {
          const d2 = await getRealRun(runId);
          if (d2?.report) {
            rt.report = mapRealReport(runId, '真实调研', depth, d2.report, d2.plan, d2.outline);
          }
          finishRealStages(rt);
          finishCard(rt);
          if (d2?.metrics) updateRealCost(rt, d2.metrics);
          void showHitlInfo(rt, runId);
          void loadRealHistory();
        });
      } else if (ev.type === 'done') {
        void (async () => {
          const d2 = await getRealRun(runId);
          if (d2?.report) {
            rt.report = mapRealReport(runId, '真实调研', depth, d2.report, d2.plan, d2.outline);
          }
          finishRealStages(rt);
          finishCard(rt);
          if (d2?.metrics) updateRealCost(rt, d2.metrics);
          void showHitlInfo(rt, runId);
              void loadRealHistory();
        })();
      } else if (ev.type === 'error') {
        setBanner(rt, '调研失败：' + (ev.message || '未知错误'));
        setStatus('运行异常', 'idle');
      }
    });
    scrollToCard();
    return;
  }

  // 失败 / 无可用状态：状态占位（带上状态快照里的最后一条事件）
  const label: Record<string, string> = { pending: '排队中', failed: '失败', none: '无状态' };
  const lastNote = (state?.progress?.history || []).slice(-1)[0]?.note || '';
  chat.insertAdjacentHTML(
    'beforeend',
    `<div class="research-card"><div class="main-card"><div class="document-area" style="padding:24px;color:var(--ink-dim);">该任务状态：${esc(label[detail.status] || detail.status)}${lastNote ? `（${esc(lastNote)}）` : ''}（run_id: ${esc(runId)}）</div></div></div>`,
  );
}

export function replayConversation(conv: Conversation): void {
  const chat = document.getElementById('chat')!;
  dockComposer();
  document.getElementById('welcome')?.remove();
  chat.innerHTML = '';
  hideFollowDock();

  setActiveConv(conv);
  state.depth = conv.depth;
  setDepthUI(conv.depth);
  setDepthLocked(true);

  if (!conv.messages || conv.messages.length === 0) {
    conv.messages = [
      { type: 'user', text: reports[conv.reportId].topic },
      { type: 'research', reportId: conv.reportId, depth: conv.depth },
    ];
    saveConvs();
  }

  let thread: CardRuntime | null = null;
  let lastQuery = '';
  for (let i = 0; i < conv.messages.length; i++) {
    const msg = conv.messages[i];
    const threadId = thread?.threadId ?? '';
    if (msg.type === 'user') {
      /* 调研主题不再渲染气泡，暂存给紧随的 research 卡片头部展示 */
      lastQuery = msg.text;
      thread = null;
    } else if (msg.type === 'follow-user') {
      const html = userMsgHtml(msg.text, 'follow-user', i, threadId);
      if (thread) appendAfter(thread, html);
      else chat.insertAdjacentHTML('beforeend', html);
    } else if (msg.type === 'follow-agent') {
      const html = followAgentHtml(msg.label, msg.bullets, msg.time || conv.time, msg.model ?? 'pro', i, threadId);
      if (thread) appendAfter(thread, html);
      else chat.insertAdjacentHTML('beforeend', html);
    } else {
      const report = reports[msg.reportId];
      if (!report) continue;
      const stage = msg.stage ?? 5;
      // 未完成的历史卡片：从已保存的阶段续跑；已完成则直接渲染完成态
      thread = mountCard(report, msg.depth, stage >= 5, conv.time, {
        stage, hitlDone: msg.hitlDone ?? false, conv, msgIndex: i, query: lastQuery,
      });
      lastQuery = '';
    }
  }
  setStatus('已完成', 'ok');
  refreshSidebar();
  scrollToCard();
}

/* ================================================================
 * 八、聊天区事件委托
 * ================================================================ */
function runtimeOf(el: HTMLElement | null): CardRuntime | undefined {
  const card = el?.closest<HTMLElement>('.research-card');
  return card ? runtimes.get(card) : undefined;
}

/** 追问消息在卡片外，靠 data-thread 回查所属报告；底部追问栏回退到当前活跃卡片 */
function runtimeFor(el: HTMLElement | null): CardRuntime | undefined {
  const inCard = runtimeOf(el);
  if (inCard) return inCard;
  const threadId = el?.closest<HTMLElement>('[data-thread]')?.dataset.thread;
  if (threadId) {
    const rt = threads.get(threadId);
    if (rt) return rt;
  }
  return activeRuntime ?? undefined;
}

export function bindChatEvents(): void {
  // 委托到 .main：既覆盖聊天区卡片，也覆盖挂在页面底部的追问栏
  const root = document.querySelector<HTMLElement>('.main')!;

  root.addEventListener('click', (e) => {
    const target = e.target as HTMLElement;

    // 追问消息的操作栏：复制 / 修改 / 删除
    const actBtn = target.closest<HTMLElement>('.ma-btn');
    if (actBtn) {
      const msg = actBtn.closest<HTMLElement>('.msg');
      const rt = runtimeFor(actBtn);
      if (msg && rt) {
        const act = actBtn.dataset.act;
        if (act === 'copy') copyMessage(msg);
        else if (act === 'edit') editFollowMessage(msg, rt);
        else if (act === 'del') deleteFollowMessage(msg, rt);
      }
      return;
    }

    const chip = target.closest<HTMLElement>('.chip');
    if (chip) {
      sendMessage(chip.dataset.query ?? '');
      return;
    }

    // 追问提示词
    const followChip = target.closest<HTMLElement>('.follow-chip');
    if (followChip) {
      const rt = runtimeFor(followChip);
      if (rt) askFollowUp(rt, followChip.dataset.q ?? '');
      return;
    }

    const btn = target.closest<HTMLElement>('[data-act]');
    if (!btn) return;
    const rt = runtimeFor(btn);
    if (!rt) return;

    switch (btn.dataset.act) {
      case 'confirm':
        handleConfirm(rt);
        break;
      case 'retry':
        handleRetry(rt);
        break;
      case 'reader':
        enterReader(rt);
        break;
      case 'hitl-history':
        void openHitlHistory(rt);
        break;
      case 'open-sources':
        openSourcesModal(rt);
        break;
      case 'exit-reader':
        exitReader(rt);
        break;
      case 'follow': {
        const input = document.querySelector<HTMLInputElement>('#followDock .follow-input');
        askFollowUp(rt, input?.value ?? '');
        break;
      }
      case 'assistant':
        void openAssistant();
        break;
      case 'export':
        toast('模拟导出 PDF');
        break;
      case 'share':
        toast('模拟分享链接');
        break;
      default:
        break;
    }
  });

  // 修改意见输入框内回车 = 打回重写；底部追问栏回车 = 追问
  root.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    const input = (e.target as HTMLElement).closest<HTMLInputElement>('.interaction-input, .follow-input');
    if (!input) return;
    e.preventDefault();
    const rt = runtimeFor(input);
    if (!rt) return;
    if (input.classList.contains('follow-input')) askFollowUp(rt, input.value);
    else handleRetry(rt);
  });

  // 追问栏与顶部输入框共用 state.model，两处下拉框互相同步
  root.addEventListener('change', (e) => {
    const target = e.target as HTMLElement;
    const dockSelect = document.getElementById('followModelSelect') as HTMLSelectElement | null;
    const composerSelect = document.getElementById('modelSelect') as HTMLSelectElement | null;
    if (target.id === 'followModelSelect') {
      state.model = (target as HTMLSelectElement).value;
      if (composerSelect) {
        composerSelect.value = state.model;
        composerSelect.dispatchEvent(new Event('change'));
      }
    } else if (target.id === 'modelSelect') {
      if (dockSelect) dockSelect.value = state.model;
    }
  });
}