import { esc } from './common';
import { realHistory, loadRealHistory } from './history';
import { isResearchRunning, restoreFollowDock } from './dialog';

/* ================================================================
 * 用户控制台 · 调研台账（独立页面视图，复用 .main 布局与顶栏）
 * ----------------------------------------------------------------
 * 视觉方向：编辑风「台账 / 铅账」——衬线大数字、mono 小字、双细线
 * 分隔、壹贰叁小节编号，与全站暖纸色报告风格同源。
 * 数据源：后端 TaskStore 的真实调研记录（含真实 token / 成本 / 耗时），
 * 不再用 demo 本地会话做估算。
 * ================================================================ */

let consoleOpen = false;

export function isConsoleOpen(): boolean {
  return consoleOpen;
}

interface RunStat {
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
    <div class="ca-row">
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

export function openConsole(): void {
  if (consoleOpen) return;
  const main = document.querySelector<HTMLElement>('.main');
  const chat = document.getElementById('chat');
  const composer = document.getElementById('composer');
  if (!main || !chat || !composer) return;

  chat.style.display = 'none';
  composer.style.display = 'none';
  document.getElementById('followDock')?.classList.add('hidden');
  main.classList.remove('scroll-locked');

  const crumb = main.querySelector<HTMLElement>('.crumb');
  if (crumb) {
    crumb.dataset.prev = crumb.textContent ?? '';
    crumb.textContent = '调研台 / 用户控制台';
  }

  const view = document.createElement('section');
  view.className = 'console-view';
  view.id = 'consoleView';
  view.innerHTML = consoleHtml(collectStats());
  main.appendChild(view);
  consoleOpen = true;

  view.querySelector('#consoleBack')!.addEventListener('click', closeConsole);
  const onKey = (e: KeyboardEvent) => {
    if (e.key === 'Escape') {
      closeConsole();
      main.removeEventListener('keydown', onKey);
    }
  };
  main.addEventListener('keydown', onKey);
  main.scrollTop = 0;

  // 打开时刷新一次后端历史（成本/耗时等以最新落盘数据为准）
  void loadRealHistory().then(() => {
    if (!consoleOpen) return;
    const v = document.getElementById('consoleView');
    if (v) v.innerHTML = consoleHtml(collectStats());
  });
}

export function closeConsole(): void {
  if (!consoleOpen) return;
  document.getElementById('consoleView')?.remove();
  const chat = document.getElementById('chat');
  const composer = document.getElementById('composer');
  chat?.style.removeProperty('display');
  composer?.style.removeProperty('display');

  const crumb = document.querySelector<HTMLElement>('.crumb');
  if (crumb && crumb.dataset.prev !== undefined) {
    crumb.textContent = crumb.dataset.prev;
    delete crumb.dataset.prev;
  }

  /* 恢复对话页状态：调研进行中则继续锁定滚动，已完成则恢复追问栏 */
  if (isResearchRunning()) {
    document.querySelector<HTMLElement>('.main')?.classList.add('scroll-locked');
  } else {
    restoreFollowDock();
  }
  consoleOpen = false;
}
