import './style.css';
import { suggestions, isDataReady, type ReportDepth } from './mock';
import {
  esc,
  state,
  setDepthUI,
  setStatus,
  runMode,
} from './common';
import {
  conversations,
  todaySpend,
  activeConvId,
  loadConvs,
  seedConvs,
  deleteConversation,
  deleteConversations,
  setSidebarRefresh,
} from './store';
import {
  replayConversation,
  floatComposer,
  dockComposer,
  showWelcome,
  sendMessage,
  bindChatEvents,
  openRealRun,
  openReportPage,
} from './dialog';
import { startRouter, onRoute, currentRoute, push, type Route } from './router';
import {
  realHistory,
  realHistoryState,
  loadRealHistory,
  setHistoryRefresh,
  deleteRealHistoryItem,
  deleteRealHistoryItems,
} from './history';
import { bindAssistantKeys, closeAssistant } from './assistant';
import { welcomeHtml, viewSkeletonHtml } from './views';
import { renderConsolePage, isConsoleOpen, leaveConsole } from './console';
import {
  tasks,
  taskItemHtml,
  seedTasks,
  removeTask,
  openTaskModal,
  setTasksRefresh,
} from './tasks';
import { openCompare } from './compare';
import { askConfirm } from './confirmDialog';

const app = document.querySelector<HTMLDivElement>('#app')!;

const LS_THEME = 'deepresearch.theme';
const LS_SIDEBAR = 'deepresearch.sidebar';

let currentTheme: 'dark' | 'light' = 'dark';
let sidebarPinned = localStorage.getItem(LS_SIDEBAR) !== 'hidden';

/** 固定 / 自动隐藏侧边栏 */
function applySidebar(pinned: boolean): void {
  const root = document.querySelector<HTMLElement>('.app');
  if (root) root.classList.toggle('sidebar-pinned', pinned);
  const btn = document.getElementById('sidebarToggle');
  if (btn) {
    btn.classList.toggle('pinned', pinned);
    btn.textContent = pinned ? '<' : '>';
    btn.title = pinned
      ? '收起左侧边栏'
      : '展开左侧边栏';
  }
  localStorage.setItem(LS_SIDEBAR, pinned ? 'pinned' : 'hidden');
}

function applyTheme(theme: 'dark' | 'light'): void {
  currentTheme = theme;
  document.documentElement.dataset.theme = theme;
  localStorage.setItem(LS_THEME, theme);
  const btn = document.getElementById('themeBtn');
  if (btn) btn.textContent = theme === 'dark' ? '☾' : '☀';
}

/* ---------------- 侧边栏 ---------------- */

/* 批量删除：进入选择模式后整行点击 = 勾选/取消，不再打开会话 */
let batchMode = false;
const batchSelected = new Set<string>();

/** 当前侧栏历史列表的 id（真实模式用 run_id，demo 用会话 id） */
function currentHistoryIds(): string[] {
  return runMode.current === 'real'
    ? realHistory.map((r) => r.run_id)
    : conversations.map((c) => c.id);
}

/** 批量模式下的勾选方块 */
function checkHtml(id: string): string {
  if (!batchMode) return '';
  return `<span class="hi-check${batchSelected.has(id) ? ' checked' : ''}" aria-hidden="true"></span>`;
}

/** 批量模式下的条目附加类 */
function batchClass(id: string): string {
  if (!batchMode) return '';
  return ` batch${batchSelected.has(id) ? ' selected' : ''}`;
}

function toggleBatchItem(id: string): void {
  if (batchSelected.has(id)) batchSelected.delete(id);
  else batchSelected.add(id);
  renderSidebar();
}

function convItemHtml(c: (typeof conversations)[number]): string {
  const depthLabel = c.depth === 'deep' ? '深度' : '简版';
  const active = c.id === activeConvId ? ' active' : '';
  return `
    <div class="history-item${active}${batchClass(c.id)}" data-conv="${c.id}">
      ${checkHtml(c.id)}
      <button class="hi-body" data-conv="${c.id}" title="点击回放此对话">
        <div class="hi-top">
          <div class="hi-title">${esc(c.title)}</div>
          <div class="hi-cost">¥${c.cost.toFixed(2)}</div>
        </div>
        <div class="hi-meta">
          <span class="hi-domain">${esc(c.domain)} · ${depthLabel}</span>
          <span class="hi-time">${esc(c.time)}</span>
        </div>
      </button>
      <button class="hi-del" data-del="${c.id}" title="删除此对话">✕</button>
    </div>`;
}

const REAL_STATUS_LABEL: Record<string, string> = {
  completed: '已完成',
  running: '进行中',
  pending: '排队中',
  waiting_approval: '待审批',
  failed: '失败',
};

function realItemHtml(r: (typeof realHistory)[number]): string {
  const label = REAL_STATUS_LABEL[r.status] ?? r.status;
  // 调研深度（后端记录 simple / deep）
  const depthLabel = r.depth === 'simple' ? '简版' : '深度';
  // 选中态：当前路由正在查看该 run（调研过程卡 / 报告阅读页）时高亮砖红
  const route = currentRoute();
  const active =
    (route.name === 'research' || route.name === 'report') && route.id === r.run_id
      ? ' active'
      : '';
  return `
    <div class="history-item${active}${batchClass(r.run_id)}" data-realrun="${r.run_id}">
      ${checkHtml(r.run_id)}
      <button class="hi-body" data-realrun="${r.run_id}" title="点击载入此调研">
        <div class="hi-top">
          <div class="hi-title">${esc(r.intent || '(未命名)')}</div>
          <div class="hi-cost">${esc(label)}</div>
        </div>
        <div class="hi-meta hi-meta-inline">
          <span class="hi-domain">${esc(depthLabel)}</span>
          <span class="hi-time">${esc((r.created_at || '').replace('T', ' '))}</span>
        </div>
      </button>
      <button class="hi-del" data-del="${r.run_id}" title="删除此调研">✕</button>
    </div>`;
}

function renderSidebar(): void {
  const convList = document.getElementById('convList')!;
  const taskList = document.getElementById('taskList')!;
  const convCount = document.getElementById('convCount')!;
  const spend = document.getElementById('totalSpend')!;
  if (runMode.current === 'real') {
    // 真实模式：历史由后端 TaskStore 提供，前端只加载渲染
    // （后端冷启动时列表会先后端就绪而出现，无需手动刷新页面）
    convList.innerHTML = realHistory.map(realItemHtml).join('') ||
      (realHistoryState === 'loading'
        ? '<div class="hi-meta" style="padding:8px 4px;">正在加载历史…</div>'
        : realHistoryState === 'error'
          ? '<div class="hi-meta hi-retry" style="padding:8px 4px;">后端未就绪，点击重试</div>'
          : '<div class="hi-meta" style="padding:8px 4px;">暂无历史，先发起一次真实调研</div>');
    taskList.innerHTML = '';
    convCount.textContent = String(realHistory.length);
    // 今日花费：按后端真实成本汇总（当日创建的调研）
    spend.textContent = `今日 ¥${todayRealSpend().toFixed(2)}`;
  } else {
    convList.innerHTML = conversations.map(convItemHtml).join('');
    taskList.innerHTML = tasks.map(taskItemHtml).join('');
    convCount.textContent = String(conversations.length);
    spend.textContent = `今日 ¥${todaySpend.toFixed(2)}`;
  }
  renderBatchBar();
}

/** 同步批量操作区：按钮文案、全选状态、删除计数 */
function renderBatchBar(): void {
  const bar = document.getElementById('batchBar');
  const toggle = document.getElementById('batchConvs');
  const all = document.getElementById('batchAll');
  const del = document.getElementById('batchDelete') as HTMLButtonElement | null;
  if (!bar || !toggle || !all || !del) return;

  const ids = currentHistoryIds();
  // 列表刷新后清掉已不存在的 id（单条删除 / 后端变更）
  const alive = new Set(ids);
  for (const id of [...batchSelected]) if (!alive.has(id)) batchSelected.delete(id);

  // 列表为空时无法进入批量模式（真实模式加载中不算空，避免刚点开就被退出）
  const loading = runMode.current === 'real' && realHistoryState === 'loading';
  if (batchMode && ids.length === 0 && !loading) {
    batchMode = false;
    batchSelected.clear();
  }

  bar.hidden = !batchMode;
  toggle.textContent = batchMode ? '取消' : '管理';
  toggle.classList.toggle('active', batchMode);
  // 空列表时没有可管理对象，入口置灰（比点击后无反应更明确）
  (toggle as HTMLButtonElement).disabled = ids.length === 0 && !loading;
  const allSelected = ids.length > 0 && ids.every((id) => batchSelected.has(id));
  all.textContent = allSelected ? '取消全选' : '全选';
  del.textContent = `删除 ${batchSelected.size}`;
  del.disabled = batchSelected.size === 0;
}

/** 真实模式单条删除：确认后调用后端并刷新侧栏；若删除的是当前查看的调研，回到首页 */
async function confirmDeleteRealRun(runId: string): Promise<void> {
  const item = realHistory.find((r) => r.run_id === runId);
  const ok = await askConfirm({
    title: '删除调研记录',
    message: '该调研的过程、报告与追问记录将一并删除，不可恢复。',
    detail: item?.intent ? `「${esc(item.intent)}」` : undefined,
    confirmText: '删除',
  });
  if (!ok) return;

  await deleteRealHistoryItem(runId);
  const route = currentRoute();
  if ((route.name === 'research' || route.name === 'report') && route.id === runId) {
    if (isConsoleOpen()) push({ name: 'console' });
    else push({ name: 'home' });
  }
}

/** 执行批量删除（真实模式走后端单事务，demo 走 localStorage） */
async function runBatchDelete(): Promise<void> {
  const ids = [...batchSelected];
  if (!ids.length) return;
  const what = runMode.current === 'real' ? '调研记录' : '历史对话';
  const ok = await askConfirm({
    title: `删除 ${ids.length} 条${what}`,
    message: '所选记录及其调研过程将被永久移除，不可恢复。',
    detail: `共 ${ids.length} 条${what}`,
    confirmText: '删除',
  });
  if (!ok) return;

  const del = document.getElementById('batchDelete') as HTMLButtonElement | null;
  if (del) {
    del.disabled = true;
    del.textContent = '删除中…';
  }
  if (runMode.current === 'real') await deleteRealHistoryItems(ids);
  else deleteConversations(ids);

  batchSelected.clear();
  batchMode = false;
  renderSidebar();

  const route = currentRoute();
  if (!isConsoleOpen() && (route.name === 'research' || route.name === 'report') && ids.includes(route.id ?? '')) {
    push({ name: 'home' });
  }
}

/** 真实模式今日花费：后端真实成本之和（当日创建的调研） */
function todayRealSpend(): number {
  const now = new Date();
  return realHistory.reduce((sum, r) => {
    if (!r.created_at) return sum;
    const d = new Date(r.created_at);
    if (Number.isNaN(d.getTime())) return sum;
    const sameDay =
      d.getFullYear() === now.getFullYear() &&
      d.getMonth() === now.getMonth() &&
      d.getDate() === now.getDate();
    return sameDay ? sum + (r.cost ?? 0) : sum;
  }, 0);
}

/* ---------------- 结构 ---------------- */
function shell(): string {
  return `
    <div class="app sidebar-pinned">
      <aside class="sidebar">
        <div class="brand">
          <div class="brand-mark" aria-label="研小报">
            <svg class="brand-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M3.5 6.5h7" />
              <path d="M4.5 6.5 3.5 11.5" />
              <rect x="4.5" y="11.5" width="5.5" height="5" rx="0.6" />
              <path d="M14 4.5h7" />
              <path d="M14 11.5h7" />
              <path d="M16 4.5 14.5 18.5" />
              <path d="M20 4.5v14" />
            </svg>
          </div>
          <div class="brand-text">
            <div class="brand-name">研小报</div>
            <div class="brand-sub">deep research · 行业调研助手</div>
          </div>
        </div>
        <button class="new-btn" id="newBtn"><span class="plus">＋</span> 新建调研</button>

        <div class="side-scroll">
          <div class="history">
            <div class="history-label">历史对话 <span class="count" id="convCount"></span>
              <button class="batch-convs" id="batchConvs" title="管理历史记录：批量选择或清空">管理</button>
            </div>
            <div class="batch-bar" id="batchBar" hidden>
              <button class="batch-all" id="batchAll">全选</button>
              <button class="batch-delete" id="batchDelete" disabled>删除 0</button>
            </div>
            <div class="history-list" id="convList"></div>
          </div>
          <div class="history tasks">
            <div class="history-label">定时任务 <button class="add-task" id="addTask" title="新建定时任务">＋</button></div>
            <div class="task-list" id="taskList"></div>
          </div>
        </div>

        <button class="console-nav" id="consoleBtn" title="查看调研行为与成本"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="8" r="4"></circle><path d="M4 21c0-4 3.6-6.5 8-6.5s8 2.5 8 6.5"></path></svg> 用户控制台</button>

        <div class="sidebar-foot">
          <span class="dot"></span><span class="foot-text">Agent 在线</span>
          <span class="spend" id="totalSpend">今日 ¥0.00</span>
        </div>
      </aside>

      <main class="main">
        <header class="topbar">
          <div class="topbar-left">
            <button class="sidebar-toggle" id="sidebarToggle" title="收起左侧边栏">&lt;</button>
            <div class="crumb"></div>
          </div>
          <div class="topbar-decor" aria-hidden="true">
            <span class="decor-line decor-line-l"><span class="decor-sweep decor-sweep-l"></span></span>
            <svg class="decor-radar" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M19.07 4.93A10 10 0 0 0 6.99 3.34"/><path d="M4 6h.01"/><path d="M2.29 9.62a10 10 0 1 0 19.02-1.27"/><path d="M16.29 7.71a6 6 0 1 0-8.01 8.87"/><path d="M12 18h.01"/><path d="M17.99 11.66a6 6 0 0 1-2.22 4.75"/><circle class="decor-core" cx="12" cy="12" r="2"/><path d="m13.41 10.59 5.66-5.66"/></svg>
            <span class="decor-word">Deep Research</span>
            <span class="decor-line decor-line-r"><span class="decor-sweep decor-sweep-r"></span></span>
          </div>
          <div class="topbar-right">
            <button class="compare-btn" id="compareBtn">⇄ 双行业对比</button>
            <button class="theme-btn" id="themeBtn" title="切换深浅色主题">☾</button>
            <div class="status" id="agentStatus" data-state="idle">
              <span class="status-dot"></span>
              <span id="statusText">待命中</span>
            </div>
          </div>
        </header>

        <section class="chat" id="chat"></section>

        <footer class="composer" id="composer">
          <div class="search-box">
            <div class="search-box-glow" aria-hidden="true"></div>
            <div class="search-left-group">
              <div class="depth-toggle" id="depthToggle">
                <button class="depth-opt active" data-depth="simple">简单</button>
                <button class="depth-opt" data-depth="deep">深度</button>
              </div>
              <span class="divider"></span>
              <div class="model-select-wrapper">
                <select class="model-select" id="modelSelect" title="选择模型">
                  <option value="flash">deepseek-flash</option>
                  <option value="pro">deepseek-v4-pro</option>
                </select>
                <svg class="model-select-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>
              </div>
            </div>
            <textarea id="input" class="search-input" rows="1" placeholder="输入你想调研的行业或主题…"></textarea>
            <button id="send" class="send-btn" aria-label="发送">发送</button>
          </div>
          <div class="hint">research（LLM + Tavily 检索）· Enter 发送</div>
        </footer>
      </main>
    </div>`;
}

/* ---------------- 事件绑定 ---------------- */
function bind(): void {
  const input = document.getElementById('input') as HTMLTextAreaElement;
  const send = document.getElementById('send') as HTMLButtonElement;

  const submit = () => {
    const v = input.value.trim();
    if (!v) return;
    input.value = '';
    input.style.height = 'auto';
    sendMessage(v);
  };

  send.addEventListener('click', submit);
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      submit();
    }
  });
  input.addEventListener('input', () => {
    input.style.height = 'auto';
    input.style.height = `${Math.min(input.scrollHeight, 160)}px`;
  });

  document.getElementById('depthToggle')!.addEventListener('click', (e) => {
    if (state.depthLocked) return;
    const opt = (e.target as HTMLElement).closest<HTMLElement>('.depth-opt');
    if (!opt) return;
    state.depth = opt.dataset.depth as ReportDepth;
    setDepthUI(state.depth);
  });

  const modelSelect = document.getElementById('modelSelect') as HTMLSelectElement;
  modelSelect.addEventListener('change', () => {
    state.model = modelSelect.value;
  });

  document.getElementById('compareBtn')!.addEventListener('click', openCompare);
  document.getElementById('addTask')!.addEventListener('click', openTaskModal);

  const themeBtn = document.getElementById('themeBtn')!;
  themeBtn.textContent = currentTheme === 'dark' ? '☾' : '☀';
  themeBtn.addEventListener('click', () => {
    applyTheme(currentTheme === 'dark' ? 'light' : 'dark');
  });

  document.getElementById('sidebarToggle')!.addEventListener('click', () => {
    sidebarPinned = !sidebarPinned;
    applySidebar(sidebarPinned);
  });

  document.getElementById('newBtn')!.addEventListener('click', () => {
    // 走路由：URL 回到首页，applyRoute 负责渲染与离开控制台
    push({ name: 'home' });
  });

  document.getElementById('consoleBtn')!.addEventListener('click', () => {
    push({ name: 'console' });
  });

  document.getElementById('convList')!.addEventListener('click', (e) => {
    const target = e.target as HTMLElement;
    // 真实模式：删除按钮 / 点击后端历史条目 → 从后端加载该次调研
    if (runMode.current === 'real') {
      // 后端未就绪时的手动重试入口
      if (target.closest('.hi-retry')) {
        void loadRealHistory();
        return;
      }
      // 批量模式：整行点击 = 勾选，不打开会话、不触发单条删除
      if (batchMode) {
        const row = target.closest<HTMLElement>('[data-realrun]');
        const id = row?.dataset.realrun;
        if (id) toggleBatchItem(id);
        return;
      }
      const del = target.closest<HTMLElement>('.hi-del');
      if (del?.dataset.del) {
        void confirmDeleteRealRun(del.dataset.del);
        return;
      }
      const r = target.closest<HTMLElement>('[data-realrun]');
      if (r?.dataset.realrun) {
        // 走路由：URL 同步为 /research/:id，applyRoute 负责离开控制台并恢复会话
        push({ name: 'research', id: r.dataset.realrun });
      }
      return;
    }
    // 批量模式：整行点击 = 勾选
    if (batchMode) {
      const row = target.closest<HTMLElement>('[data-conv]');
      const id = row?.dataset.conv;
      if (id) toggleBatchItem(id);
      return;
    }
    const del = target.closest<HTMLElement>('.hi-del');
    if (del) {
      const id = del.dataset.del ?? '';
      void (async () => {
        const conv = conversations.find((c) => c.id === id);
        const ok = await askConfirm({
          title: '删除历史对话',
          message: '该对话及其调研记录将被永久移除，不可恢复。',
          detail: conv?.title ? `「${esc(conv.title)}」` : undefined,
          confirmText: '删除',
        });
        if (!ok) return;
        deleteConversation(id);
        if (isConsoleOpen()) push({ name: 'console' });
        else if (conv && conv.id === activeConvId) push({ name: 'home' });
      })();
      return;
    }
    const item = target.closest<HTMLElement>('.hi-body');
    if (!item) return;
    const conv = conversations.find((c) => c.id === item.dataset.conv);
    if (conv) {
      // 控制台页内点击 demo 会话：先由路由退回首页，再回放
      if (isConsoleOpen()) push({ name: 'home' });
      replayConversation(conv);
    }
  });

  document.getElementById('batchConvs')!.addEventListener('click', () => {
    batchMode = !batchMode;
    batchSelected.clear();
    renderSidebar();
  });

  document.getElementById('batchAll')!.addEventListener('click', () => {
    const ids = currentHistoryIds();
    const allSelected = ids.length > 0 && ids.every((id) => batchSelected.has(id));
    if (allSelected) batchSelected.clear();
    else ids.forEach((id) => batchSelected.add(id));
    renderSidebar();
  });

  document.getElementById('batchDelete')!.addEventListener('click', () => {
    void runBatchDelete();
  });

  document.getElementById('taskList')!.addEventListener('click', (e) => {
    const del = (e.target as HTMLElement).closest<HTMLElement>('.task-del');
    if (!del) return;
    removeTask(del.dataset.del ?? '');
  });

  bindChatEvents();
  bindAssistantKeys();
}

/* ---------------- 启动 ---------------- */
const savedTheme = localStorage.getItem(LS_THEME);
if (savedTheme === 'light') {
  currentTheme = 'light';
  document.documentElement.dataset.theme = 'light';
}

app.innerHTML = shell();
applySidebar(sidebarPinned);
setSidebarRefresh(renderSidebar);
setTasksRefresh(renderSidebar);
setHistoryRefresh(renderSidebar);
const chat = document.getElementById('chat')!;

/* ---------------- 视图切换过渡 ----------------
 * 三个「挂牌」函数只负责标记新视图元素，过渡编排统一交给 applyRoute：
 *   1) 旧视图播 0.16s 淡出（pointer-events 关闭，避免误点）
 *   2) 新视图挂 view-enter-init（首帧透明）
 *   3) 渲染完成后由 applyRoute 换上 view-enter 播入场动画
 * 视图元素为 null 时视为「本次不渲染视图」（如异步回来时已被更新的路由覆盖），
 * 此时不切换、也不收尾，交由最新一次切换负责。
 */
type StagedView = HTMLElement | null;

let currentView: HTMLElement | null = null;
let switchSeq = 0;

/** 视图根元素：只认语义容器，背景层（文字墙等）不参与过渡，避免其自带透明度被动画覆盖 */
function viewRootOf(chat: HTMLElement): HTMLElement | null {
  return (
    chat.querySelector<HTMLElement>(':scope > .research-card') ??
    chat.querySelector<HTMLElement>(':scope > .console-view') ??
    chat.querySelector<HTMLElement>(':scope > .welcome') ??
    null
  );
}

function stageView(el: HTMLElement | null = viewRootOf(document.getElementById('chat')!)): StagedView {
  if (!el) return null;
  if (el.classList.contains('word-wall')) return null;
  el.classList.add('view-enter-init');
  return el;
}

function stageCard(inner?: string, kind: 'research' | 'report' = 'research'): StagedView {
  if (isConsoleOpen()) return null;
  const chat = document.getElementById('chat');
  if (!chat) return null;
  dockComposer();
  chat.innerHTML =
    inner ??
    `<div class="research-card" data-view="${kind}">${viewSkeletonHtml(kind)}</div>`;
  return stageView(viewRootOf(chat));
}

function stageWelcome(): StagedView {
  const chat = document.getElementById('chat');
  if (!chat) return null;
  return stageView(viewRootOf(chat));
}

function stageConsole(): StagedView {
  const chat = document.getElementById('chat');
  if (!chat) return null;
  return stageView(viewRootOf(chat));
}

/** 旧视图淡出，返回一个「择机切换」的函数（视图未变时不动） */
function beginLeave(): () => void {
  const prev = currentView;
  let released = false;
  return () => {
    if (released) return;
    released = true;
    if (!prev || prev === currentView || !prev.isConnected) return;
    prev.classList.remove('view-enter-init', 'view-enter');
    prev.classList.add('view-leave');
    const done = () => prev.classList.remove('view-leave');
    prev.addEventListener('animationend', done, { once: true });
    window.setTimeout(done, 260);
  };
}

/** 收尾：换上入场动画，并清理旧视图残留状态 */
function finishEnter(view: StagedView): void {
  if (!view || !view.isConnected) return;
  view.classList.remove('view-enter-init');
  void view.getBoundingClientRect();
  view.classList.add('view-enter');
  const done = () => {
    view.classList.remove('view-enter');
    view.style.removeProperty('will-change');
  };
  view.addEventListener('animationend', done, { once: true });
  window.setTimeout(done, 520);
  currentView = view;
}

/** 路由 → 视图：唯一的路由渲染入口（push / popstate 都走这里） */
async function applyRoute(r: Route): Promise<void> {
  const seq = ++switchSeq;
  const stale = (): boolean => seq !== switchSeq;
  // 切换视图前关闭助手：清掉 #chat 上的 ai-open，避免报告页的右侧留白残留到调研页
  closeAssistant();
  // 离开控制台页时先还原它改动的全局状态（输入区 / 滚动锁 / 标题），再由目标视图渲染
  if (r.name !== 'console') leaveConsole();

  const leave = beginLeave();
  let view: StagedView = null;
  let render: (() => Promise<void>) | null = null;

  switch (r.name) {
    case 'research': {
      if (!r.id) return;
      view = stageCard();
      leave();
      render = () => openRealRun(r.id!);
      break;
    }
    case 'report': {
      if (!r.id) return;
      view = stageCard(undefined, 'report');
      leave();
      render = () => openReportPage(r.id!);
      break;
    }
    case 'console': {
      const nodes = renderConsolePage();
      view = stageConsole();
      leave();
      render = () => nodes;
      break;
    }
    case 'home': {
      showWelcome(suggestions);
      view = stageWelcome();
      leave();
      break;
    }
    case 'compare':
      // 对比仍使用 overlay，尚未接入路由
      return;
  }

  if (render) await render();
  if (stale()) return;
  if (!view) {
    // 目标视图已在渲染中自行呈现（例如同步的首页 / 控制台）：直接对现成元素收尾
    view = stageView(document.getElementById('chat')?.firstElementChild as HTMLElement | null);
  }
  finishEnter(view);
}

/* ---------------- 启动 ---------------- */

/** 数据由 Python 后端提供：先拉取，再渲染界面（未就绪时给出明确提示） */
async function boot(): Promise<void> {
  // 路由：先绑定 popstate 并订阅，再按模式准备数据（支持刷新直达 /console、/report/:id）
  startRouter();
  onRoute((r) => void applyRoute(r));
  // 路由切换（点击历史卡片 / 报告页跳转 / 浏览器前进后退）时重绘侧栏，
  // 让「当前查看的 run」选中态砖红高亮实时同步
  onRoute(() => renderSidebar());

  // 真实模式：不依赖 mock 后端，直接进入可交互界面（send 走 /research）
  if (runMode.current === 'real') {
    chat.innerHTML = welcomeHtml([]);
    floatComposer();
    bind();
    await loadRealHistory(); // 从后端 TaskStore 加载历史
    setStatus('真实模式 · 待命中', 'idle');
    void applyRoute(currentRoute());
    return;
  }

  // 演示数据服务（backend_mock）已下线：demo 模式无内置数据，直接给出明确提示
  if (!isDataReady()) {
    chat.innerHTML = '<div class="boot-error">演示数据服务已下线，当前仅支持「真实模式」（需先启动后端 <code>python backend/serve.py</code>）。</div>';
    setStatus('演示数据不可用', 'idle');
    bind();
    return;
  }

  chat.innerHTML = welcomeHtml(suggestions);
  floatComposer();
  if (!loadConvs()) seedConvs();
  seedTasks();
  bind();
  renderSidebar();
  setStatus('待命中', 'idle');
}

void boot();