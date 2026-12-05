import { esc } from './common';
import { realHistory, loadRealHistory } from './history';
import { isResearchRunning, restoreFollowDock, dockComposer } from './dialog';
import { setAssistantHost } from './assistant';
import { push } from './router';

/* ================================================================
 * 用户控制台 · 调研台账（独立页面视图，复用 .main 布局与顶栏）
 * ----------------------------------------------------------------
 * 视觉方向：编辑风「台账 / 铅账」——衬线大数字、mono 小字、双细线
 * 分隔、壹贰叁小节编号，与全站暖纸色报告风格同源。
 * 数据源：后端 TaskStore 的真实调研记录（含真实 token / 成本 / 耗时），
 * 不再用 demo 本地会话做估算。
 * ================================================================ */

/** 控制台是否正在显示（由路由 /console 驱动，不再是 overlay 状态） */
let consoleActive = false;
/** Esc 返回首页的监听器（进出页面时挂载 / 解绑） */
let escHandler: ((e: KeyboardEvent) => void) | null = null;
/** 进入控制台前的 document.title，离开时还原 */
let prevTitle = '';

export function isConsoleOpen(): boolean {
  return consoleActive;
}

interface RunStat {
  /** 后端 run_id：台账行点击可跳转对应调研过程页 */
  runId: string;
  topic: string;
  depth: 'deep' | 'simple';
  model: string;
  status: string;
  stage: string;
  time: string;
  /** 真实成本（人民币） */
  cost: number;
  /** 真实成本（美元） */
  costUsd: number;
  tokenIn: number;
  tokenOut: number;
  tokenTotal: number;
  elapsed: number;
  sources: number;
  followups: number;
}

const STATUS_LABEL: Record<string, string> = {
  completed: '已完成',
  running: '进行中',
  pending: '排队中',
  waiting_approval: '待审批',
  failed: '失败',
};

const STAGE_LABEL: Record<string, string> = {
  plan: '任务规划',
  research: '数据检索',
  outline: '大纲设计',
  report: '报告生成',
  done: '已完成',
};

const MODEL_LABEL: Record<string, string> = {
  flash: 'flash（快）',
  pro: 'pro（强推理）',
};

function isToday(iso: string): boolean {
  if (!iso) return false;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return false;
  const now = new Date();
  return (
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate()
  );
}

function fmtDuration(sec: number): string {
  if (!sec || sec <= 0) return '—';
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return m > 0 ? `${m} 分 ${s} 秒` : `${s} 秒`;
}

function fmtTokens(n: number): string {
  if (!n) return '0';
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n);
}

/** 把后端历史汇总成台账行 */
function collectStats(): RunStat[] {
  return realHistory.map((r) => {
    const tokenIn = r.input_tokens ?? 0;
    const tokenOut = r.output_tokens ?? 0;
    return {
      runId: r.run_id,
      topic: r.intent || '(未命名)',
      depth: r.depth === 'simple' ? 'simple' : 'deep',
      model: r.model ?? 'flash',
      status: r.status,
      stage: r.stage ?? '',
      time: (r.created_at || '').replace('T', ' ').slice(0, 16),
      cost: r.cost ?? 0,
      costUsd: r.cost_usd ?? 0,
      tokenIn,
      tokenOut,
      tokenTotal: r.token_consumed_total ?? tokenIn + tokenOut,
      elapsed: r.elapsed_seconds ?? 0,
      sources: r.total_calls ?? 0,
      followups: r.followups ?? 0,
    };
  });
}

function distRow(name: string, count: number, total: number, cost: number, accent: string): string {
  const pct = total > 0 ? Math.round((count / total) * 100) : 0;
  return `
    <div class="cd-row">
      <span class="cd-name">${esc(name)}</span>
      <span class="cd-bar"><i style="width:${pct}%;background:${accent}"></i></span>
      <span class="cd-num">${count} 次</span>
      <span class="cd-cost">¥${cost.toFixed(2)}</span>
    </div>`;
}

function activityRow(s: RunStat, i: number): string {
  const label = STATUS_LABEL[s.status] ?? s.status;
  const cls = s.status === 'completed' ? 'done' : s.status === 'failed' ? 'failed' : 'running';
  const stage = s.status === 'completed' ? '' : ` · ${STAGE_LABEL[s.stage] ?? s.stage}`;
  return `
    <div class="ca-row" data-run="${esc(s.runId)}" role="link" tabindex="0" title="查看这次调研的过程与报告">
      <span class="ca-idx">${String(i + 1).padStart(2, '0')}</span>
      <div class="ca-main">
        <div class="ca-topic">${esc(s.topic)}</div>
        <div class="ca-meta">${esc(s.time)} · ${s.depth === 'deep' ? '深度' : '简版'} · ${esc(MODEL_LABEL[s.model] ?? s.model)} · ${fmtTokens(s.tokenTotal)} token · ${s.sources ? `${s.sources} 来源 · ` : ''}${s.followups ? `${s.followups} 追问 · ` : ''}${fmtDuration(s.elapsed)}${esc(stage)}</div>
      </div>
      <span class="ca-status ${cls}">${esc(label)}</span>
      <span class="ca-cost">¥${s.cost.toFixed(2)}</span>
    </div>`;
}

function consoleHtml(stats: RunStat[]): string {
  const total = stats.length;
  const totalCost = stats.reduce((s, x) => s + x.cost, 0);
  const totalUsd = stats.reduce((s, x) => s + x.costUsd, 0);
  const avgCost = total > 0 ? totalCost / total : 0;
  const todayCost = stats.filter((s) => isToday(s.time)).reduce((s, x) => s + x.cost, 0);
  const totalToken = stats.reduce((s, x) => s + x.tokenTotal, 0);
  const deep = stats.filter((s) => s.depth === 'deep');
  const simple = stats.filter((s) => s.depth === 'simple');
  const running = stats.filter((s) => s.status !== 'completed' && s.status !== 'failed').length;

  const byModel = new Map<string, { count: number; cost: number }>();
  for (const s of stats) {
    const key = MODEL_LABEL[s.model] ?? s.model;
    const d = byModel.get(key) ?? { count: 0, cost: 0 };
    d.count += 1;
    d.cost += s.cost;
    byModel.set(key, d);
  }
  const modelRows = [...byModel.entries()].sort((a, b) => b[1].cost - a[1].cost);
  const palette = ['var(--accent)', 'var(--agent-a, #8B6FAE)', 'var(--success)', 'var(--gold)'];

  return `
    <div class="console">
      <header class="console-head">
        <div>
          <div class="console-kicker">USER CONSOLE · 真实数据</div>
          <h1 class="console-title">调研台账</h1>
          <p class="console-desc">每一次调研行为与成本发生，皆有账可查。</p>
        </div>
        <button class="console-back" id="consoleBack">← 返回调研台</button>
      </header>

      ${
        total === 0
          ? '<div class="console-empty">暂无调研记录，先发起一次行业调研吧。</div>'
          : `
      <section class="ledger-strip">
        <div class="ls-cell">
          <span class="ls-label">累计调研</span>
          <span class="ls-value">${total}<i>次</i></span>
          <span class="ls-sub">${running > 0 ? `${running} 项进行中` : '全部已完成'}</span>
        </div>
        <div class="ls-cell">
          <span class="ls-label">累计花费</span>
          <span class="ls-value">¥${totalCost.toFixed(2)}</span>
          <span class="ls-sub">$${totalUsd.toFixed(4)} 原始计价</span>
        </div>
        <div class="ls-cell">
          <span class="ls-label">今日花费</span>
          <span class="ls-value">¥${todayCost.toFixed(2)}</span>
          <span class="ls-sub">当日口径</span>
        </div>
        <div class="ls-cell">
          <span class="ls-label">平均单次</span>
          <span class="ls-value">¥${avgCost.toFixed(2)}</span>
          <span class="ls-sub">累计 ÷ 次数</span>
        </div>
        <div class="ls-cell">
          <span class="ls-label">累计 token</span>
          <span class="ls-value">${fmtTokens(totalToken)}</span>
          <span class="ls-sub">输入 + 输出</span>
        </div>
      </section>

      <div class="ledger-cols">
        <section class="ledger-panel">
          <h2 class="lp-head">调研行为分布</h2>
          ${distRow('深度调研', deep.length, total, deep.reduce((s, x) => s + x.cost, 0), palette[0])}
          ${distRow('简版调研', simple.length, total, simple.reduce((s, x) => s + x.cost, 0), palette[2])}
          ${modelRows
            .map(([name, d], i) => distRow(name, d.count, total, d.cost, palette[i % palette.length]))
            .join('')}
        </section>
        <section class="ledger-panel">
          <h2 class="lp-head">成本构成</h2>
          ${modelRows
            .map(([name, d]) => {
              const pct = totalCost > 0 ? Math.round((d.cost / totalCost) * 100) : 0;
              return `
              <div class="cd-row">
                <span class="cd-name">${esc(name)}</span>
                <span class="cd-bar"><i style="width:${pct}%;background:var(--gold)"></i></span>
                <span class="cd-num">${pct}%</span>
                <span class="cd-cost">¥${d.cost.toFixed(2)}</span>
              </div>`;
            })
            .join('')}
          <div class="cp-note">成本由后端按实际 token 与模型费率核算（人民币展示，美元为原始计价）</div>
        </section>
      </div>

      <section class="ledger-panel">
        <h2 class="lp-head">最近调研行为</h2>
        <div class="ca-list">${stats.map(activityRow).join('')}</div>
      </section>`
      }
    </div>`;
}

/* ---------------- 路由页面 ---------------- */

/** 控制台骨架：台账数据到位前的最简占位，随后被 paint() 原位替换 */
function consoleSkeletonHtml(): string {
  return `
    <div class="console-skeleton" aria-busy="true">
      <div class="console-head-skeleton">
        <div class="sk-bar sk-lg"></div>
        <div class="sk-bar" style="width:28%"></div>
      </div>
      <div class="sk-card">
        <div class="sk-bar" style="width:38%"></div>
        <div class="sk-bar" style="width:74%"></div>
        <div class="sk-bar" style="width:64%"></div>
      </div>
      <div class="sk-card">
        <div class="sk-bar" style="width:46%"></div>
        <div class="sk-bar" style="width:88%"></div>
      </div>
    </div>`;
}

function bindEsc(): void {
  unbindEsc();
  escHandler = (e: KeyboardEvent) => {
    if (e.key === 'Escape') goBackFromConsole();
  };
  document.addEventListener('keydown', escHandler);
}

function unbindEsc(): void {
  if (!escHandler) return;
  document.removeEventListener('keydown', escHandler);
  escHandler = null;
}

/** 离开控制台：统一回主页（不按历史回退，避免退回来路的不一致） */
function goBackFromConsole(): void {
  push({ name: 'home' });
}

/** 把台账渲染进主区（#chat），并绑定页内交互 */
function paint(): void {
  const chat = document.getElementById('chat');
  if (!chat) return;
  chat.classList.remove('welcome-mode');
  chat.innerHTML = `<section class="console-view" id="consoleView">${consoleHtml(collectStats())}</section>`;

  chat.querySelector<HTMLElement>('#consoleBack')?.addEventListener('click', goBackFromConsole);

  // 台账行走路由：/research/:id，支持浏览器前进后退与刷新直达
  const list = chat.querySelector<HTMLElement>('.ca-list');
  const runOf = (target: EventTarget | null): string | undefined =>
    (target as HTMLElement | null)?.closest<HTMLElement>('.ca-row')?.dataset.run;
  list?.addEventListener('click', (e) => {
    const id = runOf(e.target);
    if (id) push({ name: 'research', id });
  });
  list?.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const id = runOf(e.target);
    if (!id) return;
    e.preventDefault();
    push({ name: 'research', id });
  });
}

/**
 * 渲染控制台页（路由 /console 的视图入口）。
 * 控制台是全页视图：隐藏输入区与追问栏，把台账放进 #chat，进出由路由统一驱动。
 * 首次（页面不在控制台时）先铺骨架再异步加载，避免「空白 → 整块出现」的跳变；
 * 控制台内的重绘（loadRealHistory 完成后的刷新）保持返回 Promise，供路由等待。
 */
export function renderConsolePage(): Promise<void> {
  const chat = document.getElementById('chat');
  const composer = document.getElementById('composer');
  const main = document.querySelector<HTMLElement>('.main');
  if (!chat) return Promise.resolve();

  const entering = !chat.querySelector('#consoleView');
  if (entering) {
    if (composer && chat.contains(composer)) dockComposer();
    chat.classList.remove('welcome-mode');
    chat.innerHTML = `<section class="console-view" id="consoleView">${consoleSkeletonHtml()}</section>`;
  }

  consoleActive = true;
  if (composer && !chat.contains(composer)) composer.style.display = 'none';
  document.getElementById('followDock')?.classList.add('hidden');
  setAssistantHost(null);   // 助手只与调研/报告绑定，控制台不显示入口
  main?.classList.remove('scroll-locked');

  document.getElementById('consoleBtn')?.classList.add('active');
  const crumb = main?.querySelector<HTMLElement>('.crumb');
  if (crumb) {
    crumb.dataset.prev = crumb.textContent ?? '';
    crumb.textContent = '调研台 / 用户控制台';
  }
  prevTitle = document.title;
  document.title = '用户控制台 · 研小报';

  bindEsc();
  paint();
  if (main) main.scrollTop = 0;

  // 台账以最新落盘数据为准（成本 / 耗时 / 状态）；重绘时保留用户当前滚动位置
  return loadRealHistory().then(() => {
    if (consoleActive) paint();
  });
}

/** 离开控制台页（路由切换到其它视图前调用）：恢复对话页被改动的状态 */
export function leaveConsole(): void {
  if (!consoleActive) return;
  consoleActive = false;
  unbindEsc();

  const composer = document.getElementById('composer');
  composer?.style.removeProperty('display');
  document.getElementById('consoleBtn')?.classList.remove('active');

  const main = document.querySelector<HTMLElement>('.main');
  const crumb = main?.querySelector<HTMLElement>('.crumb');
  if (crumb && crumb.dataset.prev !== undefined) {
    crumb.textContent = crumb.dataset.prev;
    delete crumb.dataset.prev;
  }
  document.title = prevTitle || '研小报 · deep research';

  // 调研进行中保持滚动锁，否则恢复追问栏
  if (isResearchRunning()) main?.classList.add('scroll-locked');
  else restoreFollowDock();
}