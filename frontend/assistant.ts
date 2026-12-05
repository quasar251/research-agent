/* ================================================================
 * 研小报 · AI 助手面板
 * ----------------------------------------------------------------
 * 右侧抽屉式问答：悬浮入口（FAB）→ 右侧面板 → 消息流 + 输入区。
 * 设计参考经典「报告 AI 助手」范式，落地到本项目主题色与数据源。
 *
 * 能力：
 * - 悬浮入口 + 侧滑面板（Ctrl/⌘+K 快捷唤起）
 * - 多轮对话：消息流保留全部问答（后端 followups 持久化，重开可恢复）
 * - 会话分组：支持「新对话」开新线程，旧会话仍可切换查看
 * - 流式输出：逐块渲染，生成中可「停止」
 * - 建议问题、引用来源标注
 * ================================================================ */
import { esc, setStatus } from './common';
import { getRealRun, type RealFollowup } from './realApi';

/* ---------------- 类型 ---------------- */

/** 面板宿主（由 dialog.ts 注入）：提供运行上下文与提问能力 */
export interface AssistantHost {
  /** 真实模式 run_id；demo 模式为空 */
  runId?: string;
  /** 报告主题（面板标题） */
  topic: string;
  /** 发起一次追问（流式回调增量） */
  ask: (
    question: string,
    onDelta: (text: string) => void,
    opts: { thread?: string; context?: string; replaceIndex?: number },
  ) => Promise<string | null>;
  /** 建议问题 */
  suggestions?: string[];
}

/* ---------------- 状态 ---------------- */

interface ChatMessage {
  question: string;
  answer: string;
  time?: string;
  model?: string;
  thread?: string;
}

let host: AssistantHost | null = null;
/** 当前会话（thread）id；空串表示默认会话 */
let currentThread = '';
/** 当前 run 的完整对话记录（后端 followups + 本次新增） */
let messages: ChatMessage[] = [];
/** 生成中：停止回调 */
let stopStreaming: (() => void) | null = null;
let busy = false;

/* ---------------- DOM ---------------- */

interface PanelUi {
  fab: HTMLElement;
  panel: HTMLElement;
  list: HTMLElement;
  input: HTMLTextAreaElement;
  send: HTMLButtonElement;
  threads: HTMLElement;
  title: HTMLElement;
}

function ensurePanel(): PanelUi | null {
  const fabExisting = document.getElementById('aiFab');
  if (fabExisting) {
    return {
      fab: fabExisting,
      panel: document.getElementById('aiPanel')!,
      list: document.getElementById('aiMessages')!,
      input: document.getElementById('aiInput') as HTMLTextAreaElement,
      send: document.getElementById('aiSend') as HTMLButtonElement,
      threads: document.getElementById('aiThreads')!,
      title: document.getElementById('aiTitle')!,
    };
  }

  const fab = document.createElement('button');
  fab.id = 'aiFab';
  fab.className = 'ai-fab';
  fab.type = 'button';
  fab.innerHTML = '<span class="ai-spark">✦</span>AI 助手';

  const panel = document.createElement('aside');
  panel.id = 'aiPanel';
  panel.className = 'ai-panel';
  panel.innerHTML = `
    <header class="ai-head">
      <div class="ai-title"><span class="ai-dot"></span><span id="aiTitle">研小报助手</span></div>
      <div class="ai-actions">
        <button id="aiNewChat" type="button" title="开始新对话">新对话</button>
        <button id="aiClose" type="button" title="关闭">✕</button>
      </div>
    </header>
    <div class="ai-threads" id="aiThreads" hidden></div>
    <div class="ai-messages" id="aiMessages"></div>
    <div class="ai-composer">
      <textarea id="aiInput" rows="1" placeholder="就这份报告提问，Enter 发送 / Shift+Enter 换行"></textarea>
      <button class="ai-send" id="aiSend" type="button">发送</button>
    </div>`;

  // 后续交互绑定（面板尚未挂载到 DOM，事件委托依然有效）

  const list = panel.querySelector<HTMLElement>('#aiMessages')!;
  const input = panel.querySelector<HTMLTextAreaElement>('#aiInput')!;
  const send = panel.querySelector<HTMLButtonElement>('#aiSend')!;

  fab.addEventListener('click', () => void openAssistant());
  panel.querySelector('#aiClose')?.addEventListener('click', () => closeAssistant());
  panel.querySelector('#aiNewChat')?.addEventListener('click', () => startNewChat());
  send.addEventListener('click', () => (busy ? stopNow() : void submit()));
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      if (!busy) void submit();
    }
  });
  input.addEventListener('input', autoResize);

  // 建议问题
  list.addEventListener('click', (e) => {
    const chip = (e.target as HTMLElement).closest<HTMLElement>('[data-ai-q]');
    if (chip) {
      void ask(chip.dataset.aiQ ?? '');
      return;
    }
    // 引用来源跳转：正文角标与尾部来源列表共用同一处理
    const ref = (e.target as HTMLElement).closest<HTMLElement>('[data-ai-ref]');
    if (ref) {
      e.preventDefault();                            // 阻止改 hash，避免干扰 SPA 路由
      jumpToRef(ref.dataset.aiRef ?? '');
      return;
    }
  });

  // 会话切换
  panel.querySelector('#aiThreads')?.addEventListener('click', (e) => {
    const btn = (e.target as HTMLElement).closest<HTMLElement>('[data-ai-thread]');
    if (!btn) return;
    switchThread(btn.dataset.aiThread ?? '');
  });

  // 点击面板以外区域：自动收起面板（normal 对话不被遮挡）
  // 用 click 而非 mousedown：拖选文本时不会误关
  document.addEventListener('click', (e) => {
    const p = document.getElementById('aiPanel');
    if (!p?.classList.contains('open')) return;
    const t = e.target as HTMLElement | null;
    if (e.composedPath().includes(p)) return;        // 面板内点击不关（target 可能已被重绘）
    if (t?.closest?.('#aiFab')) return;              // 悬浮入口不关
    closeAssistant();
  });

  return {
    fab,
    panel,
    list,
    input,
    send,
    threads: panel.querySelector<HTMLElement>('#aiThreads')!,
    title: panel.querySelector<HTMLElement>('#aiTitle')!,
  };
}

/* ---------------- 工具 ---------------- */

function autoResize(): void {
  const input = document.getElementById('aiInput') as HTMLTextAreaElement | null;
  if (!input) return;
  input.style.height = 'auto';
  input.style.height = `${Math.min(input.scrollHeight, 120)}px`;
}

function scrollBottom(): void {
  const list = document.getElementById('aiMessages');
  if (list) list.scrollTop = list.scrollHeight;
}

/** 跳转到报告中的参考条目：滚动定位并高亮，让用户看清落点 */
export function jumpToRef(id: string): void {
  if (!id) return;
  const target = document.getElementById(id) as HTMLElement | null;
  if (!target) {
    setStatus('该参考条目不在当前报告中', 'idle');
    return;
  }
  target.scrollIntoView({ behavior: 'smooth', block: 'center' });
  target.classList.remove('ref-flash');
  void target.offsetWidth;                            // 重置动画，可连续重复点击
  target.classList.add('ref-flash');
  window.setTimeout(() => target.classList.remove('ref-flash'), 1600);
}

function setBusy(v: boolean): void {
  busy = v;
  const send = document.getElementById('aiSend') as HTMLButtonElement | null;
  if (send) {
    send.textContent = v ? '停止' : '发送';
    send.classList.toggle('stop', v);
  }
}

/** 正文引用角标 [n] → 可点击链接，跳转到报告中对应参考条目（#ref-n） */
function linkifyRefs(html: string): string {
  return html.replace(/\[(\d{1,2})\]/g, (raw, num: string) => {
    const n = Number(num);
    if (n <= 0 || n >= 50) return raw;
    return `<a class="ai-inline-ref" data-ai-ref="ref-${n}" href="#ref-${n}" title="查看参考来源 [${n}]">[${n}]</a>`;
  });
}

/** 极简 Markdown：**粗体** + 段落 + 引用角标可点击 */
function renderText(text: string): string {
  return text
    .split('\n')
    .map((line) => {
      const s = line.trim();
      if (!s) return '';
      const html = esc(s)
        .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
        .replace(/__(.+?)__/g, '<strong>$1</strong>');
      return `<p>${linkifyRefs(html)}</p>`;
    })
    .filter(Boolean)
    .join('');
}

/** 从回答里提取引用角标 [n] */
function extractRefs(answer: string): number[] {
  const out = new Set<number>();
  for (const m of answer.matchAll(/\[(\d{1,2})\]/g)) {
    const n = Number(m[1]);
    if (n > 0 && n < 50) out.add(n);
  }
  return Array.from(out).sort((a, b) => a - b);
}

/* ---------------- 消息渲染 ---------------- */

function addUserBubble(text: string): void {
  const list = document.getElementById('aiMessages')!;
  const el = document.createElement('div');
  el.className = 'ai-msg user';
  const bubble = document.createElement('div');
  bubble.className = 'ai-bubble';
  bubble.textContent = text;
  const avatar = document.createElement('div');
  avatar.className = 'ai-avatar user-avatar';
  avatar.textContent = '我';
  el.appendChild(bubble);
  el.appendChild(avatar);
  list.appendChild(el);
  scrollBottom();
}

function addAIBubble(): HTMLElement {
  const list = document.getElementById('aiMessages')!;
  const el = document.createElement('div');
  el.className = 'ai-msg ai';
  const avatar = document.createElement('div');
  avatar.className = 'ai-avatar';
  avatar.textContent = '研';
  const bubble = document.createElement('div');
  bubble.className = 'ai-bubble';
  bubble.innerHTML = '<span class="ai-typing"><i></i><i></i><i></i></span>';
  el.appendChild(avatar);
  el.appendChild(bubble);
  list.appendChild(el);
  scrollBottom();
  return bubble;
}

function renderEmptyState(): void {
  const list = document.getElementById('aiMessages')!;
  const hints = host?.suggestions?.length
    ? host.suggestions
    : ['这份报告的核心结论是什么？', '报告里的关键数据有哪些？', '有哪些风险值得关注？'];
  list.innerHTML = `
    <div class="ai-empty">
      <div class="ai-empty-ico">✦</div>
      <p>我可以基于这份报告回答问题，<br>并标注每句结论的出处。</p>
      <div class="ai-chips">
        ${hints.map((h) => `<button class="ai-chip" data-ai-q="${esc(h)}">${esc(h)}</button>`).join('')}
      </div>
    </div>`;
}

/** 渲染当前会话的历史消息 */
function renderHistory(): void {
  const list = document.getElementById('aiMessages')!;
  list.innerHTML = '';
  const visible = messages.filter((m) => (m.thread || '') === currentThread);
  if (!visible.length) {
    renderEmptyState();
    return;
  }
  visible.forEach((m) => {
    addUserBubble(m.question);
    const el = document.createElement('div');
    el.className = 'ai-msg ai';
    el.innerHTML = `<div class="ai-avatar">研</div><div class="ai-bubble">${renderText(m.answer)}</div>`;
    list.appendChild(el);
  });
  scrollBottom();
}

/** 渲染会话切换条（多个会话时才显示） */
function renderThreads(): void {
  const bar = document.getElementById('aiThreads');
  if (!bar) return;
  const groups = new Map<string, ChatMessage[]>();
  for (const m of messages) {
    const key = m.thread || '';
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key)!.push(m);
  }
  if (groups.size <= 1) {
    bar.innerHTML = '';
    bar.hidden = true;
    return;
  }
  bar.hidden = false;
  bar.innerHTML = Array.from(groups.entries())
    .map(([key, list]) => {
      const label = list[0]?.question?.slice(0, 18) || '新对话';
      const active = key === currentThread;
      const n = list.length > 1 ? `<span class="ai-thread-n">${list.length}</span>` : '';
      return `<button class="ai-thread${active ? ' active' : ''}" data-ai-thread="${esc(key)}">${esc(label)}${n}</button>`;
    })
    .join('');
}

/* ---------------- 对话流程 ---------------- */

function switchThread(thread: string): void {
  currentThread = thread;
  renderHistory();
  renderThreads();
}

function startNewChat(): void {
  currentThread = `t${Date.now().toString(36)}`;
  renderHistory();
  renderThreads();
  document.getElementById('aiInput')?.focus();
}

function stopNow(): void {
  stopStreaming?.();
}

async function submit(): Promise<void> {
  const input = document.getElementById('aiInput') as HTMLTextAreaElement | null;
  if (!input || !host) return;
  const q = input.value.trim();
  if (!q) return;
  input.value = '';
  autoResize();
  await ask(q);
}

/** 发起一次提问：用户气泡 → 流式 AI 气泡 → 落本地状态 */
export async function askAssistant(question: string): Promise<void> {
  await ask(question);
}

/** 发起一次提问：用户气泡 → 流式 AI 气泡 → 落本地状态 */
async function ask(question: string): Promise<void> {
  if (!host) return;
  document.querySelector('.ai-empty')?.remove();

  addUserBubble(question);
  const bubble = addAIBubble();
  let text = '';
  let aborted = false;
  stopStreaming = () => {
    aborted = true;
  };

  setBusy(true);
  const answer = await host.ask(
    question,
    (delta) => {
      if (aborted) return;
      text += delta;
      bubble.innerHTML = renderText(text);
      scrollBottom();
    },
    { thread: currentThread },
  );

  stopStreaming = null;
  setBusy(false);

  const finalText = (answer ?? text).trim();
  bubble.innerHTML = finalText
    ? renderText(finalText)
    : '<p>追问失败：无法基于本次调研材料生成回答，请稍后重试。</p>';

  const refs = extractRefs(finalText);
  if (refs.length) {
    const box = document.createElement('div');
    box.className = 'ai-refs';
    box.innerHTML =
      '<span class="ai-refs-label">参考来源</span>' +
      refs.map((n) => `<button class="ai-ref" data-ai-ref="ref-${n}">[${n}]</button>`).join('');
    bubble.appendChild(box);
  }
  scrollBottom();

  messages.push({
    question,
    answer: finalText,
    thread: currentThread,
    time: new Date().toISOString(),
  });
  renderThreads();
}

/* ---------------- 对外接口 ---------------- */

/**
 * 把悬浮入口与面板挂载到独立的助手层（#aiLayer）。
 * 助手层与报告卡片同级，不参与卡片布局，页面状态栏也完全不受影响。
 */
export function mountAssistantInto(layer: HTMLElement): void {
  const ui = ensurePanel();
  if (!ui) return;
  if (ui.panel.parentElement !== layer) layer.appendChild(ui.panel);
  if (ui.fab.parentElement !== layer) layer.appendChild(ui.fab);
  syncPanelHeight();
}

/**
 * 面板高度固定：顶边贴着顶栏下沿，底边收在视口底部，始终是一屏高度。
 * 只依赖顶栏与视口，不随报告内容或页面滚动而变化。
 */
export function syncPanelHeight(): void {
  const panel = document.getElementById('aiPanel');
  if (!panel) return;
  const topbar = document.querySelector<HTMLElement>('.topbar');
  const top = topbar ? Math.max(topbar.getBoundingClientRect().bottom, 0) : 0;
  panel.style.top = `${Math.round(top + 16)}px`;
  panel.style.bottom = '16px';
}

/** 面板高度只在窗口尺寸变化时重算；页面滚动不影响 */
function watchPanelAlign(): void {
  if (watchBound) return;
  watchBound = true;
  window.addEventListener('resize', syncPanelHeight);
}

let watchBound = false;

/** 打开面板 */
export async function openAssistant(): Promise<void> {
  const ui = ensurePanel();
  if (!ui) return;
  watchPanelAlign();
  ui.panel.classList.add('open');
  syncPanelHeight();
  ui.fab.classList.add('hide');
  document.getElementById('chat')?.classList.add('ai-open');
  ui.title.textContent = host?.topic ? `研小报 · ${host.topic}` : '研小报助手';

  if (host?.runId) {
    const detail = await getRealRun(host.runId);
    const saved = (detail?.followups || []) as (RealFollowup & { thread?: string })[];
    if (saved.length) {
      messages = saved.map((f) => ({
        question: f.question || '',
        answer: f.answer || '',
        time: f.time,
        model: f.model,
        thread: f.thread || '',
      }));
      // 落在最新的会话（继续上次对话）
      currentThread = messages[messages.length - 1].thread || '';
      renderHistory();
      renderThreads();
    } else if (!messages.length) {
      renderEmptyState();
    }
  } else if (!messages.length) {
    renderEmptyState();
  }
  window.setTimeout(() => ui.input.focus(), 320);
}

/** 关闭面板 */
export function closeAssistant(): void {
  const panel = document.getElementById('aiPanel');
  panel?.classList.remove('open');
  document.getElementById('chat')?.classList.remove('ai-open');
  // 仅在有绑定上下文时恢复悬浮入口（调研过程页不显示）
  if (host) document.getElementById('aiFab')?.classList.remove('hide');
}

/** 切换面板开合 */
export function toggleAssistant(): void {
  const panel = document.getElementById('aiPanel');
  if (panel?.classList.contains('open')) closeAssistant();
  else void openAssistant();
}

/** 绑定当前调研上下文（切换卡片时调用） */
export function setAssistantHost(next: AssistantHost | null): void {
  host = next;
  messages = [];
  currentThread = '';
  if (!next) {
    closeAssistant();
    const fab = document.getElementById('aiFab');
    fab?.classList.add('hide');
    return;
  }
  const fab = document.getElementById('aiFab');
  fab?.classList.remove('hide');
  const title = document.getElementById('aiTitle');
  if (title) title.textContent = next.topic ? `研小报 · ${next.topic}` : '研小报助手';
}

/** 显示悬浮入口（调研完成后可用） */
export function showAssistantFab(): void {
  ensurePanel();
  document.getElementById('aiFab')?.classList.remove('hide');
}

/** 隐藏悬浮入口 */
export function hideAssistantFab(): void {
  document.getElementById('aiFab')?.classList.add('hide');
}

/** 注册全局快捷键：Ctrl/⌘+K 唤起面板，Esc 关闭 */
export function bindAssistantKeys(): void {
  document.addEventListener('keydown', (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      toggleAssistant();
      return;
    }
    if (e.key === 'Escape') {
      const panel = document.getElementById('aiPanel');
      if (panel?.classList.contains('open')) closeAssistant();
    }
  });
}