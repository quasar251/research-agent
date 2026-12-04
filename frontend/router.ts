/**
 * 轻量 History 路由：原生 TS 实现，不引入第三方依赖。
 *
 * 路由表：
 *   /                首页（新建调研）
 *   /research/:id    调研过程卡片（SSE 实时进度 + HITL 审批）
 *   /report/:id      报告阅读页（独立、可分享、可刷新直达）
 *   /compare         双行业对比（当前仍用 overlay，尚未接入路由）
 *   /console         用户控制台（调研台账，可刷新直达 / 前进后退）
 *
 * 用法：
 *   startRouter();                       // 绑定 popstate
 *   onRoute((r) => void applyRoute(r));  // 订阅路由变化
 *   push({ name: 'report', id: runId }); // 跳转
 */

export type RouteName = 'home' | 'research' | 'report' | 'compare' | 'console';

export interface Route {
  name: RouteName;
  /** research / report 路由对应的会话 id */
  id?: string;
}

const listeners = new Set<(r: Route) => void>();

/** 解析 pathname → 路由；无法识别时回落到首页 */
export function parseRoute(pathname: string): Route {
  const p = pathname.replace(/\/+$/, '') || '/';
  if (p === '/compare') return { name: 'compare' };
  if (p === '/console') return { name: 'console' };
  const m = /^\/(research|report)\/([^/]+)$/.exec(p);
  if (m) return { name: m[1] as RouteName, id: decodeURIComponent(m[2]) };
  return { name: 'home' };
}

/** 路由 → pathname */
export function pathOf(route: Route): string {
  switch (route.name) {
    case 'research':
      return `/research/${encodeURIComponent(route.id ?? '')}`;
    case 'report':
      return `/report/${encodeURIComponent(route.id ?? '')}`;
    case 'compare':
      return '/compare';
    case 'console':
      return '/console';
    default:
      return '/';
  }
}

export function currentRoute(): Route {
  return parseRoute(window.location.pathname);
}

function emit(): void {
  const r = currentRoute();
  listeners.forEach((fn) => {
    try {
      fn(r);
    } catch (err) {
      console.error('[router] 路由处理失败', err);
    }
  });
}

/** 订阅路由变化，返回取消订阅函数 */
export function onRoute(fn: (r: Route) => void): () => void {
  listeners.add(fn);
  return () => {
    listeners.delete(fn);
  };
}

/** 跳转（pushState），并立即触发路由处理 */
export function push(route: Route): void {
  const path = pathOf(route);
  if (window.location.pathname === path) {
    emit();
    return;
  }
  // state 里记上来路，供页面内的「返回」判断该 back 还是回首页
  window.history.pushState({ from: window.location.pathname }, '', path);
  emit();
}

/** 替换当前地址（不产生历史记录） */
export function replace(route: Route): void {
  window.history.replaceState({}, '', pathOf(route));
  emit();
}

/**
 * 静默改写地址：只更新 URL，不触发路由处理。
 * 用于「视图已在渲染中、只是想让 URL 可分享」的场景（如新建调研后同步地址）。
 */
export function setPath(route: Route): void {
  window.history.replaceState({}, '', pathOf(route));
}

/** 后退（浏览器历史） */
export function back(): void {
  window.history.back();
}

/** 绑定 popstate；只需调用一次 */
export function startRouter(): void {
  window.addEventListener('popstate', () => emit());
}