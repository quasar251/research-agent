import './style.css';
import { suggestions, isDataReady, type ReportDepth } from './mock';
import {
  esc,
  state,
  setDepthUI,
  setStatus,
  MODEL_LABEL,
  runMode,
} from './common';
import {
  conversations,
  todaySpend,
  activeConvId,
  loadConvs,
  seedConvs,
  deleteConversation,
  clearConversations,
  setSidebarRefresh,
} from './store';
import {
  replayConversation,
  floatComposer,
  showWelcome,
  sendMessage,
  bindChatEvents,
  openRealRun,
  openReportPage,
} from './dialog';
import { startRouter, onRoute, currentRoute, push, type Route } from './router';
import { realHistory, realHistoryState, loadRealHistory, setHistoryRefresh, deleteRealHistoryItem } from './history';
import { bindAssistantKeys } from './assistant';
import { welcomeHtml } from './views';
import { openConsole, isConsoleOpen, closeConsole } from './console';
import {
  tasks,
  taskItemHtml,
  seedTasks,
  removeTask,
  openTaskModal,
  setTasksRefresh,
} from './tasks';
import { openCompare } from './compare';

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
function convItemHtml(c: (typeof conversations)[number]): string {
  const depthLabel = c.depth === 'deep' ? '深度' : '简版';
  const active = c.id === activeConvId ? ' active' : '';
  return `
    <div class="history-item${active}" data-conv="${c.id}">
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
  return `
    <div class="history-item" data-realrun="${r.run_id}">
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
        <div class="demo-badge">REAL · 真实数据</div>
        <button class="new-btn" id="newBtn"><span class="plus">＋</span> 新建调研</button>

        <div class="side-scroll">
          <div class="history">
            <div class="history-label">历史对话 <span class="count" id="convCount"></span>
              <button class="clear-convs" id="clearConvs" title="清空历史">清空</button>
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
            <div class="crumb">调研台 / 新建任务</div>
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
            <div class="search-left-group">
              <div class="depth-toggle" id="depthToggle">
                <button class="depth-opt" data-depth="simple">简单</button>
                <button class="depth-opt active" data-depth="deep">深度</button>
              </div>
              <span class="divider"></span>
              <div class="model-select-wrapper">
                <select class="model-select" id="modelSelect" title="选择模型">
                  <option value="flash">deepseek-flash（快）</option>
                  <option value="pro">deepseek-v4-pro（强推理）</option>
                </select>
                <svg class="model-select-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>
              </div>
            </div>
            <textarea id="input" class="search-input" rows="1" placeholder="输入你想调研的行业或主题…"></textarea>
            <button id="send" class="send-btn" aria-label="发送">发送</button>
          </div>
          <div class="hint"><span class="model-hint" id="modelHint"></span>真实模式 · 对接后端 /research（LLM + Tavily 检索）· Enter 发送</div>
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
  const updateModelHint = () => {
    const el = document.getElementById('modelHint');
    if (el) el.textContent = `模型 · ${MODEL_LABEL[state.model] ?? state.model} · `;
  };
  modelSelect.addEventListener('change', () => {
    state.model = modelSelect.value;
    updateModelHint();
  });
  updateModelHint();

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
    if (isConsoleOpen()) closeConsole();
    // 走路由：URL 回到首页，applyRoute 负责渲染
    push({ name: 'home' });
  });

  document.getElementById('consoleBtn')!.addEventListener('click', openConsole);

  document.getElementById('convList')!.addEventListener('click', (e) => {
    const target = e.target as HTMLElement;
    // 真实模式：删除按钮 / 点击后端历史条目 → 从后端加载该次调研
    if (runMode.current === 'real') {
      // 后端未就绪时的手动重试入口
      if (target.closest('.hi-retry')) {
        void loadRealHistory();
        return;
      }
      const del = target.closest<HTMLElement>('.hi-del');
      if (del?.dataset.del) {
        if (confirm('确定删除该调研记录？')) void deleteRealHistoryItem(del.dataset.del);
        return;
      }
      const r = target.closest<HTMLElement>('[data-realrun]');
      if (r?.dataset.realrun) {
        if (isConsoleOpen()) closeConsole();
        // 走路由：URL 同步为 /research/:id，applyRoute 负责恢复会话
        push({ name: 'research', id: r.dataset.realrun });
      }
      return;
    }
    const del = target.closest<HTMLElement>('.hi-del');
    if (del) {
      deleteConversation(del.dataset.del ?? '');
      return;
    }
    const item = target.closest<HTMLElement>('.hi-body');
    if (!item) return;
    const conv = conversations.find((c) => c.id === item.dataset.conv);
    if (conv) {
      /* 控制台页内点击历史会话：先退回对话页再回放 */
      if (isConsoleOpen()) closeConsole();
      replayConversation(conv);
    }
  });

  document.getElementById('clearConvs')!.addEventListener('click', () => {
    if (conversations.length === 0) return;
    if (confirm('确定清空全部历史对话？此操作不可恢复。')) clearConversations();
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

/** 路由 → 视图：唯一的路由渲染入口（push / popstate 都走这里） */
async function applyRoute(r: Route): Promise<void> {
  switch (r.name) {
    case 'research':
      if (r.id) await openRealRun(r.id);
      return;
    case 'report':
      if (r.id) await openReportPage(r.id);
      return;
    case 'home':
      showWelcome(suggestions);
      return;
    case 'compare':
    case 'console':
      // 对比 / 控制台暂未接入路由，仍使用 overlay
      return;
  }
}

/** 数据由 Python 后端提供：先拉取，再渲染界面（未就绪时给出明确提示） */
async function boot(): Promise<void> {
  // 真实模式：不依赖 mock 后端，直接进入可交互界面（send 走 /research）
  if (runMode.current === 'real') {
    chat.innerHTML = welcomeHtml([]);
    floatComposer();
    bind();
    await loadRealHistory(); // 从后端 TaskStore 加载历史
    setStatus('真实模式 · 待命中', 'idle');
    // 路由：绑定 popstate + 应用初始路由（支持刷新直达 /report/:id）
    startRouter();
    onRoute((r) => void applyRoute(r));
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
