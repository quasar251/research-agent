// 真实模式历史：记录由后端 TaskStore（SQLite）持久化，前端只负责加载与刷新侧栏。
// 与 demo 的 localStorage 会话（store.ts）相互独立。
import { listRealRuns, deleteRealRun, type RealRunSummary } from './realApi';

export let realHistory: RealRunSummary[] = [];

let refresh: () => void = () => {};

/** 由应用外壳注册侧栏刷新回调 */
export function setHistoryRefresh(fn: () => void): void {
  refresh = fn;
}

/** 从后端拉取历史并刷新侧栏 */
export async function loadRealHistory(): Promise<void> {
  realHistory = await listRealRuns();
  refresh();
}

/** 删除一条后端历史并刷新侧栏 */
export async function deleteRealHistoryItem(runId: string): Promise<void> {
  await deleteRealRun(runId);
  await loadRealHistory();
}

export function clearRealHistory(): void {
  realHistory = [];
  refresh();
}
