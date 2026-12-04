// 真实模式历史：记录由后端 RunStore（SQLite: data/research.db）持久化，前端只负责加载与刷新侧栏。
// 与 demo 的 localStorage 会话（store.ts）相互独立。
import { fetchRealRuns, deleteRealRun, deleteRealRuns, type RealRunSummary } from './realApi';

export let realHistory: RealRunSummary[] = [];

/** 历史列表加载状态：loading（拉取中）/ ready（完成）/ error（后端未就绪） */
export type RealHistoryState = 'idle' | 'loading' | 'ready' | 'error';
export let realHistoryState: RealHistoryState = 'idle';

let refresh: () => void = () => {};

/** 由应用外壳注册侧栏刷新回调 */
export function setHistoryRefresh(fn: () => void): void {
  refresh = fn;
}

/** 从后端拉取历史并刷新侧栏（内部自带退避重试：后端冷启动时无需手动刷新页面） */
export async function loadRealHistory(): Promise<void> {
  realHistoryState = 'loading';
  refresh();
  try {
    realHistory = await fetchRealRuns();
    realHistoryState = 'ready';
  } catch {
    realHistoryState = 'error';
  }
  refresh();
}

/** 删除一条后端历史并刷新侧栏 */
export async function deleteRealHistoryItem(runId: string): Promise<void> {
  await deleteRealRun(runId);
  await loadRealHistory();
}

/** 批量删除后端历史并刷新侧栏；返回实际删除成功的 run_id 列表 */
export async function deleteRealHistoryItems(runIds: string[]): Promise<string[]> {
  const result = await deleteRealRuns(runIds);
  await loadRealHistory();
  return result.deleted;
}

export function clearRealHistory(): void {
  realHistory = [];
  realHistoryState = 'idle';
  refresh();
}
