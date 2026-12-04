import type { ReportDepth } from './mock';
import { models, rates } from './mock';

/* ---------------- HTML 转义 ---------------- */
export function escapeHtml(s: string): string {
  return s
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export const esc = escapeHtml;

/* ---------------- 时间格式化 ---------------- */
export function fmtTime(d: Date): string {
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  return `${hh}:${mm}`;
}

/* ---------------- 全局状态（应用外壳与对话区共享） ---------------- */
export const state = {
  /** 当前报告深度（新建任务默认简版） */
  depth: 'simple' as ReportDepth,
  /** 深度是否已锁定（一次对话只做一次） */
  depthLocked: false,
  /** 当前模型（flash=deepseek-chat 快，pro=deepseek-reasoner 强推理） */
  model: 'flash',
};

export const MODEL_LABEL: Record<string, string> = {
  flash: 'deepseek-flash（快）',
  pro: 'deepseek-v4-pro（强推理）',
};

/* ---------------- 运行模式（demo 已下线，固定真实模式） ---------------- */
export type RunMode = 'demo' | 'real';
export const runMode = {
  current: 'real' as RunMode,
  set(m: RunMode): void {
    this.current = m;
  },
};

/* ---------------- 用量与成本（数据由后端 /demo/bootstrap 下发） ---------------- */
export interface Usage {
  inT: number;
  outT: number;
  cost: number;
}

/** 模型计费：优先取后端下发的 models，缺失时退到 pro 兜底 */
export function usageForModel(model: string): Usage {
  return models[model] ?? models['pro'] ?? { inT: 0, outT: 0, cost: 0 };
}

/** 深度计费：费率取后端下发的 rates（缺失时用默认兜底） */
export function usageFor(depth: ReportDepth): Usage {
  const cfg = depth === 'deep' ? rates.deep : rates.simple;
  const cost = Math.round((cfg.inT * rates.inRate + cfg.outT * rates.outRate) * 100) / 100;
  return { inT: cfg.inT, outT: cfg.outT, cost };
}

export function usageChip(u: Usage): string {
  const total = u.inT + u.outT;
  const tok = total >= 1000 ? `${parseFloat((total / 1000).toFixed(1))}k` : `${total}`;
  return `<span class="msg-cost">token ${tok}</span><span class="msg-cost">¥${u.cost.toFixed(2)}</span>`;
}

/* ---------------- 报告深度（一次对话只做一次） ---------------- */
export function setDepthUI(depth: ReportDepth): void {
  document.querySelectorAll<HTMLElement>('.depth-opt').forEach((o) => {
    o.classList.toggle('active', o.dataset.depth === depth);
  });
}

export function setDepthLocked(locked: boolean): void {
  state.depthLocked = locked;
  document.querySelectorAll<HTMLButtonElement>('.depth-opt').forEach((o) => {
    o.disabled = locked;
  });
  document.getElementById('depthToggle')?.classList.toggle('locked', locked);
}

/* ---------------- 顶部状态指示 ---------------- */
export function setStatus(text: string, kind: 'idle' | 'busy' | 'ok'): void {
  const el = document.getElementById('agentStatus');
  const textEl = document.getElementById('statusText');
  if (el) el.dataset.state = kind;
  if (textEl) textEl.textContent = text;
}

/* ---------------- 主区域滚动（整页上下滑动） ---------------- */
export function scrollBottom(): void {
  const main = document.querySelector<HTMLElement>('.main');
  if (main && main.scrollHeight > main.clientHeight) {
    main.scrollTop = main.scrollHeight;
    return;
  }
  const chat = document.getElementById('chat');
  if (chat) chat.scrollTop = chat.scrollHeight;
}