// 数据契约与运行时容器。
// 所有业务数据（报告 / 五阶段流程 / 建议词）均由 Python 后端 /demo/bootstrap 注入，
// 本文件不再包含任何硬编码假数据，仅保留类型定义。

export interface Step {
  label: string;
  detail: string;
}

export type EvidenceStrength = 'solid' | 'inferred' | 'consensus' | 'divided';

export const STRENGTH_LABEL: Record<EvidenceStrength, string> = {
  solid: '实锤',
  inferred: '推断',
  consensus: '共识',
  divided: '分歧',
};

export interface Citation {
  title: string;
  source: string;
  date: string;
  strength: EvidenceStrength;
  /** 来源等级 P1-P5（P1/P2 权威，P3/P4 辅助）；demo 数据可为空 */
  grade?: string;
}

export interface Takeaway {
  text: string;
  strength: EvidenceStrength;
  refs: number[];
}

export interface SeriesPoint {
  year: string;
  value: number;
}

export interface BarItem {
  name: string;
  pct: number;
}

export type SectionKind = 'prose' | 'bullets' | 'chart' | 'bars' | 'swot' | 'risk' | 'markdown';
export type ReportDepth = 'simple' | 'deep';

export interface ChartPoint {
  label: string;
  value: number;
}

export interface ChartItem extends ChartPoint {
  color?: string;
}

export interface ChartMeta {
  title: string;
  subtitle?: string;
  note?: string;
  /** 归属章节关键词：图表插入到标题匹配该词的章节末尾 */
  section?: string;
}

export interface TrendChart extends ChartMeta {
  type: 'trend';
  unit: string;
  points: ChartPoint[];
}

export interface CompareChart extends ChartMeta {
  type: 'compare';
  unit: string;
  items: ChartPoint[];
}

export interface ShareChart extends ChartMeta {
  type: 'share';
  unit: string;
  items: ChartItem[];
}

export interface TimelineChart extends ChartMeta {
  type: 'timeline';
  items: { label: string; title: string; desc?: string }[];
}

/** 能力雷达图：5-8 个维度、各对象 0-100 评分 */
export interface RadarChart extends ChartMeta {
  type: 'radar';
  axes: string[];
  series: { label: string; values: number[]; dashed?: boolean }[];
}

/** 转化漏斗：层级逐级流失 */
export interface FunnelChart extends ChartMeta {
  type: 'funnel';
  unit: string;
  steps: { label: string; value: number; display?: string }[];
}

/** 竞争格局气泡图：x 份额、y 增速、r 体量 */
export interface BubbleChart extends ChartMeta {
  type: 'bubble';
  xAxis?: string;
  yAxis?: string;
  points: { label: string; x: number; y: number; r: number }[];
}

export type ReportChart =
  | TrendChart
  | CompareChart
  | ShareChart
  | TimelineChart
  | RadarChart
  | FunnelChart
  | BubbleChart;

/** 报告审查 agent 发现的单条问题 */
export interface ReviewFinding {
  dim: string;
  code?: string;
  issue: string;
  detail?: string;
  suggestion?: string;
  ref?: string;
}

/** 报告审查摘要（来自后端 run.review 的 compact 子集，嵌入 structure.review） */
export interface ReviewSummary {
  round: number;
  status: 'pass' | 'rework' | 'max_rounds_exceeded' | 'error';
  ok: boolean;
  fatal_count: number;
  fixable_count: number;
  semantic_ran: boolean;
  fatal?: ReviewFinding[];
  fixable?: ReviewFinding[];
}

/** 报告体检结果：必需要素是否齐备 + 推荐主题覆盖度 */
export interface ReportStructure {
  ok: boolean;
  /** 必需要素（执行摘要 / 核心结论 / 参考文献） */
  invariants?: { key: string; label: string; ok: boolean }[];
  /** 缺失的必需要素 */
  missing: string[];
  /** 未覆盖的推荐主题（软提示） */
  suggested?: string[];
  /** 推荐主题覆盖度 0~1 */
  coverage: number;
  matched?: Record<string, string>;
  /** 质量守门结果（引用校验 + 主张核验，来自后端 quality_guards） */
  quality?: {
    citation_ok: boolean;
    citation_issues: number;
    claim_ok: boolean;
    claim_issues: number;
    claim_supported?: number;
    claim_total?: number;
  };
  /** 报告审查 agent 摘要（机械层 + LLM 语义层，致命已自动返工） */
  review?: ReviewSummary;
  depth?: ReportDepth;
}

export interface SwotItem {
  strengths: string[];
  weaknesses: string[];
  opportunities: string[];
  threats: string[];
}

export interface RiskItem {
  name: string;
  likelihood: 1 | 2 | 3 | 4 | 5;
  impact: 1 | 2 | 3 | 4 | 5;
}

export interface Section {
  heading: string;
  kind: SectionKind;
  depth?: ReportDepth;
  paragraphs?: string[];
  bullets?: string[];
  series?: SeriesPoint[];
  unit?: string;
  bars?: BarItem[];
  swot?: SwotItem;
  risks?: RiskItem[];
  deepDive?: string[];
}

export interface Report {
  id: string;
  topic: string;
  domain: string;
  updatedAt: string;
  tags: string[];
  /** 调研维度名称（来自调研规划 plan.dims / 报告大纲），用于头部维度卡片 */
  dims?: string[];
  headline: { label: string; value: string };
  /** 头部第二个指标：调研维度（如「5 个维度」） */
  metric2: { label: string; value: string };
  /** 头部第三个指标：时间范围（如「2020-2026」） */
  metric3?: { label: string; value: string };
  /** @deprecated 覆盖度 / CAGR 已不再展示，保留字段仅为兼容旧数据 */
  cagr?: string;
  summary: string;
  takeaways: Takeaway[];
  followUpHints: string[];
  citations: Citation[];
  sections: Section[];
  charts?: ReportChart[];
  structure?: ReportStructure;
}

export interface HistoryItem {
  id: string;
  title: string;
  domain: string;
  time: string;
}

/** 阶段定义（对齐 stages.ts 的 StageDef），由后端下发 */
export interface StageDefData {
  title: string;
  cards: { title: string; logs: string[]; ms: number }[];
  result: string;
  hitl: string | null;
}

/** key 形如 "ai-agent:deep" */
export type StageDefLookup = Record<string, StageDefData[]>;

/* ------------------------------------------------------------------
 * 运行时数据容器：由后端注入（当前后端未下发，容器保持为空），
 * 使用 const + Object.assign 以兼容各模块的静态 import 引用。
 * ------------------------------------------------------------------ */
export const reports: Record<string, Report> = {};
export const history: HistoryItem[] = [];
export const suggestions: string[] = [];
export const backendStages: StageDefLookup = {};

/** 启动种子会话（由后端 seedConversations 注入） */
export interface SeedConversation {
  reportId: string;
  depth: ReportDepth;
  time: string;
}
export const seedConversations: SeedConversation[] = [];

/** 启动种子定时任务（由后端 tasks 注入） */
export interface SeedTask {
  reportId: string;
  depth: ReportDepth;
  freq: string;
  time: string;
}
export const seedTasksData: SeedTask[] = [];

/** 模型计费表（由后端 models 注入） */
export interface ModelUsage {
  inT: number;
  outT: number;
  cost: number;
}
export const models: Record<string, ModelUsage> = {};

/** 深度计费费率（由后端 rates 注入；下方为后端缺失时的兜底默认值） */
export interface RateConfig {
  deep: { inT: number; outT: number };
  simple: { inT: number; outT: number };
  inRate: number;
  outRate: number;
}
export const rates: RateConfig = {
  deep: { inT: 4200, outT: 11800 },
  simple: { inT: 1800, outT: 3200 },
  inRate: 0.00001,
  outRate: 0.00003,
};

let dataReady = false;

export function isDataReady(): boolean {
  return dataReady;
}

export function setBackendData(
  newReports: Record<string, Report>,
  newSuggestions: string[],
  newStages: StageDefLookup,
  newHistory: HistoryItem[] = [],
  newModels: Record<string, ModelUsage> = {},
  newRates: RateConfig | null = null,
  newSeedConversations: SeedConversation[] = [],
  newTasks: SeedTask[] = [],
): void {
  Object.keys(reports).forEach((k) => delete reports[k]);
  Object.assign(reports, newReports);
  suggestions.splice(0, suggestions.length, ...newSuggestions);
  history.splice(0, history.length, ...newHistory);
  Object.keys(backendStages).forEach((k) => delete backendStages[k]);
  Object.assign(backendStages, newStages);
  Object.keys(models).forEach((k) => delete models[k]);
  Object.assign(models, newModels);
  if (newRates) Object.assign(rates, newRates);
  seedConversations.splice(0, seedConversations.length, ...newSeedConversations);
  seedTasksData.splice(0, seedTasksData.length, ...newTasks);
  dataReady = Object.keys(reports).length > 0;
}

/** 取后端下发的阶段定义；缺失时返回 null，由调用方降级 */
export function stagesForReport(reportId: string, depth: ReportDepth): StageDefData[] | null {
  return backendStages[`${reportId}:${depth}`] ?? null;
}