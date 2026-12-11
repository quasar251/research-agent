import {
  STRENGTH_LABEL,
  type Report,
  type ReportChart,
  type ReportDepth,
  type Section,
  type EvidenceStrength,
  type Takeaway,
  type Citation,
  type ReportStructure,
  type TrendChart,
  type ChartMeta,
  type CompareChart,
  type ShareChart,
  type TimelineChart,
  type RadarChart,
  type FunnelChart,
  type BubbleChart,
} from './mock';
import { esc } from './common';

/* ================================================================
 * 完整报告渲染（全部为虚拟数据，来源 mock.ts）
 * ----------------------------------------------------------------
 * 1. 章节渲染：prose / bullets / chart / bars / swot / risk
 * 2. fullReportHtml：头部指标 + 核心结论 + 章节 + 信息来源
 *    （由 dialog.ts 阅读模式在卡片内展示，不新建页面）
 * ================================================================ */

export function strengthChip(s: EvidenceStrength): string {
  return `<span class="strength strength-${s}">${STRENGTH_LABEL[s]}</span>`;
}

function levelClass(v: number): string {
  return v >= 4 ? 'high' : v >= 3 ? 'mid' : 'low';
}

/* ---------------- 折线 / 面积图 ---------------- */
function chartSvg(section: Section): string {
  const series = section.series ?? [];
  if (!series.length) return '';
  const unit = section.unit ?? '';
  const W = 640;
  const H = 220;
  const padL = 46;
  const padR = 16;
  const padT = 20;
  const padB = 30;
  const iw = W - padL - padR;
  const ih = H - padT - padB;
  const max = Math.max(...series.map((p) => p.value)) * 1.15;
  const x = (i: number) => padL + (series.length === 1 ? iw / 2 : (i / (series.length - 1)) * iw);
  const y = (v: number) => padT + ih - (v / max) * ih;

  const line = series.map((p, i) => `${i === 0 ? 'M' : 'L'} ${x(i).toFixed(1)} ${y(p.value).toFixed(1)}`).join(' ');
  const area = `${line} L ${x(series.length - 1).toFixed(1)} ${padT + ih} L ${x(0).toFixed(1)} ${padT + ih} Z`;

  const gridN = 4;
  const grid = Array.from({ length: gridN + 1 }, (_, g) => {
    const gy = padT + (g / gridN) * ih;
    const gv = Math.round((max * (gridN - g)) / gridN * 10) / 10;
    return `<line class="grid" x1="${padL}" y1="${gy.toFixed(1)}" x2="${W - padR}" y2="${gy.toFixed(1)}"></line><text class="axis" x="${padL - 8}" y="${(gy + 3).toFixed(1)}" text-anchor="end">${gv}</text>`;
  }).join('');

  const dots = series
    .map(
      (p, i) =>
        `<circle class="dot" cx="${x(i).toFixed(1)}" cy="${y(p.value).toFixed(1)}" r="3.5"></circle>` +
        `<text class="vlabel" x="${x(i).toFixed(1)}" y="${(y(p.value) - 10).toFixed(1)}" text-anchor="middle">${p.value}</text>`,
    )
    .join('');
  const xlabels = series
    .map((p, i) => `<text class="axis" x="${x(i).toFixed(1)}" y="${H - 8}" text-anchor="middle">${esc(p.year)}</text>`)
    .join('');

  return `
    <div class="chart-wrap">
      <svg class="chart-svg" viewBox="0 0 ${W} ${H}">
        ${grid}
        <path class="area" d="${area}"></path>
        <path class="line" d="${line}"></path>
        ${dots}
        ${xlabels}
      </svg>
      <div class="chart-caption">单位：${esc(unit)}</div>
    </div>`;
}

/* ---------------- 横向条形图（份额） ---------------- */
function barsHtml(section: Section): string {
  const bars = section.bars ?? [];
  if (!bars.length) return '';
  const max = Math.max(...bars.map((b) => b.pct), 1);
  return `
    <div class="bars">
      ${bars
        .map(
          (b) => `
        <div class="bar-row">
          <div class="bar-name">${esc(b.name)}</div>
          <div class="bar-track"><div class="bar-fill" style="width:${((b.pct / max) * 100).toFixed(1)}%"></div></div>
          <div class="bar-val">${b.pct}%</div>
        </div>`,
        )
        .join('')}
    </div>`;
}

/* ---------------- SWOT 四象限 ---------------- */
function swotHtml(section: Section): string {
  const swot = section.swot;
  if (!swot) return '';
  const cell = (title: string, items: string[], cls: string) => `
    <div class="swot-cell ${cls}">
      <div class="swot-cell-title">${title}</div>
      <ul>${items.map((i) => `<li>${esc(i)}</li>`).join('')}</ul>
    </div>`;
  return `
    <div class="swot-grid">
      ${cell('S · 优势', swot.strengths, 'swot-s')}
      ${cell('W · 劣势', swot.weaknesses, 'swot-w')}
      ${cell('O · 机会', swot.opportunities, 'swot-o')}
      ${cell('T · 威胁', swot.threats, 'swot-t')}
    </div>`;
}

/* ---------------- 风险矩阵 ---------------- */
function riskHtml(section: Section): string {
  const risks = section.risks ?? [];
  if (!risks.length) return '';
  return `
    <div class="risk-matrix">
      ${risks
        .map(
          (rk) => `
        <div class="risk-row">
          <div class="risk-name">${esc(rk.name)}</div>
          <div class="risk-metric">
            <span class="risk-tag risk-l-${levelClass(rk.likelihood)}">可能性 ${rk.likelihood}/5</span>
            <span class="risk-tag risk-i-${levelClass(rk.impact)}">影响 ${rk.impact}/5</span>
          </div>
        </div>`,
        )
        .join('')}
    </div>`;
}

/* ================================================================
 * 数据洞察图表：按章节归属插入，尺寸紧凑
 * ================================================================ */

const CHART_COLORS = ['#C44B3C', '#2563EB', '#D7A45C', '#7C7C7C', '#5B8DEF', '#9B7FE8'];
const CHART_NUMBER = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 });
// const CHART_KIND_LABEL: Record<string, string> = {
//   trend: '趋势',
//   compare: '对比',
//   share: '占比',
//   timeline: '路线',
//   radar: '能力',
//   funnel: '漏斗',
//   bubble: '格局',
// };

function fmtNum(v: number): string {
  return CHART_NUMBER.format(v);
}

function chartCard(kind: string, chart: ChartMeta, body: string): string {
  const sub = chart.subtitle ? `<p class="insight-sub">${esc(chart.subtitle)}</p>` : '';
  const note = chart.note ? `<div class="insight-note">${esc(chart.note)}</div>` : '';
  return `
    <article class="insight-card insight-${kind}">
      <div class="insight-head">
        <h4>${esc(chart.title)}</h4>
        ${sub}
      </div>
      <div class="insight-body">${body}</div>
      ${note}
    </article>`;
}

/* 趋势面积图（横向铺满：viewBox 880×180，接近 1:1 渲染，字号不被放大） */
function trendChart(chart: TrendChart, idx: number): string {
  const pts = (chart.points ?? []).filter((p) => Number.isFinite(p.value));
  if (!pts.length) return '';
  const W = 880;
  const H = 180;
  const padL = 46;
  const padR = 12;
  const padT = 16;
  const padB = 26;
  const iw = W - padL - padR;
  const ih = H - padT - padB;
  const peak = Math.max(...pts.map((p) => Math.max(p.value, 0))) || 1;
  const max = peak * 1.18;
  const x = (i: number) => padL + (pts.length === 1 ? iw / 2 : (i / (pts.length - 1)) * iw);
  const y = (v: number) => padT + ih - (Math.max(v, 0) / max) * ih;

  const line = pts.map((p, i) => `${i === 0 ? 'M' : 'L'} ${x(i).toFixed(1)} ${y(p.value).toFixed(1)}`).join(' ');
  const area = `${line} L ${x(pts.length - 1).toFixed(1)} ${padT + ih} L ${x(0).toFixed(1)} ${padT + ih} Z`;
  const grid = Array.from({ length: 4 }, (_, g) => {
    const gy = padT + (g / 3) * ih;
    const gv = Math.round((max * (3 - g)) / 3 * 10) / 10;
    return `<line class="grid" x1="${padL}" y1="${gy.toFixed(1)}" x2="${W - padR}" y2="${gy.toFixed(1)}"></line><text class="axis" x="${padL - 5}" y="${(gy + 3.5).toFixed(1)}" text-anchor="end">${fmtNum(gv)}</text>`;
  }).join('');
  const dots = pts
    .map((p, i) => {
      const anchor = i === 0 ? 'start' : i === pts.length - 1 ? 'end' : 'middle';
      const dx = i === 0 ? -3 : i === pts.length - 1 ? 3 : 0;
      return (
        `<circle class="dot" cx="${x(i).toFixed(1)}" cy="${y(p.value).toFixed(1)}" r="3.2"></circle>` +
        `<text class="vlabel" x="${(x(i) + dx).toFixed(1)}" y="${(y(p.value) - 9).toFixed(1)}" text-anchor="${anchor}">${fmtNum(p.value)}</text>`
      );
    })
    .join('');
  const labels = pts
    .map((p, i) => {
      const anchor = i === 0 ? 'start' : i === pts.length - 1 ? 'end' : 'middle';
      const dx = i === 0 ? -3 : i === pts.length - 1 ? 3 : 0;
      return `<text class="axis" x="${(x(i) + dx).toFixed(1)}" y="${H - 7}" text-anchor="${anchor}">${esc(p.label)}</text>`;
    })
    .join('');
  const grad = `insight-grad-${idx}`;

  return chartCard(
    'trend',
    chart,
    `<div class="insight-chart-wrap">
      <svg class="insight-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(chart.title)}趋势图">
        <defs>
          <linearGradient id="${grad}" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="rgba(234,91,52,0.30)"></stop>
            <stop offset="100%" stop-color="rgba(234,91,52,0.02)"></stop>
          </linearGradient>
        </defs>
        ${grid}
        <path class="area" d="${area}" fill="url(#${grad})"></path>
        <path class="line" d="${line}"></path>
        ${dots}
        ${labels}
      </svg>
    </div>
    <div class="insight-caption">单位：${esc(chart.unit)}</div>`,
  );
}

/* 对比条形图：支持负值中心的双向对比 */
function compareChart(chart: CompareChart): string {
  const items = (chart.items ?? (chart as any).points ?? []).filter((i) => Number.isFinite(i.value));
  if (!items.length) return '';
  const maxAbs = Math.max(...items.map((i) => Math.abs(i.value))) || 1;
  const diverging = items.some((i) => i.value < 0);
  const rows = items
    .map((item, i) => {
      const ratio = Math.abs(item.value) / maxAbs;
      const left = diverging ? (item.value >= 0 ? 50 : 50 - ratio * 46) : 0;
      const width = diverging ? ratio * 46 : ratio * 100;
      const negative = item.value < 0;
      return `
        <div class="cmp-row${negative ? ' is-negative' : ''}">
          <span class="cmp-name" title="${esc(item.label)}">${esc(item.label)}</span>
          <div class="cmp-track">
            ${diverging ? '<span class="cmp-zero"></span>' : ''}
            <i class="cmp-fill" style="left:${left.toFixed(1)}%;width:${width.toFixed(1)}%;--cmp-color:${CHART_COLORS[i % CHART_COLORS.length]}"></i>
          </div>
          <b class="cmp-value${negative ? ' is-down' : ''}">${item.value > 0 && diverging ? '+' : ''}${fmtNum(item.value)}${esc(chart.unit)}</b>
        </div>`;
    })
    .join('');

  return chartCard(
    'compare',
    chart,
    `<div class="compare-chart${diverging ? ' is-diverging' : ''}">${rows}</div>
    <div class="insight-caption">${diverging ? '以 0 为基准 · ' : ''}单位：${esc(chart.unit)}</div>`,
  );
}

/* 占比环图（紧凑：120×120 viewBox，环宽 14） */
function shareChart(chart: ShareChart, idx: number): string {
  const items = (chart.items ?? (chart as any).points ?? []).filter((i) => Number.isFinite(i.value) && i.value >= 0);
  const total = items.reduce((sum, i) => sum + i.value, 0);
  if (!items.length || !total) return '';

  const r = 44;
  const circumference = 2 * Math.PI * r;
  const gap = 2.5;
  let offset = 0;
  const segments = items
    .map((item, i) => {
      const raw = (item.value / total) * circumference;
      const len = Math.max(raw - gap, 0);
      const color = item.color ?? CHART_COLORS[i % CHART_COLORS.length];
      const segment = `<circle class="share-seg" cx="60" cy="60" r="${r}" stroke="${esc(color)}" stroke-dasharray="${len.toFixed(2)} ${(circumference - len).toFixed(2)}" stroke-dashoffset="${(-offset).toFixed(2)}"></circle>`;
      offset += raw;
      return segment;
    })
    .join('');
  const legend = items
    .map((item, i) => {
      const color = item.color ?? CHART_COLORS[i % CHART_COLORS.length];
      const pct = ((item.value / total) * 100).toFixed(1);
      return `<li><i style="background:${esc(color)}"></i><span>${esc(item.label)}</span><b>${pct}${esc(chart.unit)}</b></li>`;
    })
    .join('');

  return chartCard(
    'share',
    chart,
    `<div class="share-layout">
      <svg class="share-svg" viewBox="0 0 120 120" role="img" aria-label="${esc(chart.title)}占比图" data-chart="${idx}">
        <circle class="share-track" cx="60" cy="60" r="${r}"></circle>
        ${segments}
        <text class="share-value" x="60" y="58" text-anchor="middle">${fmtNum(items[0].value)}</text>
        <text class="share-unit" x="60" y="73" text-anchor="middle">${esc(chart.unit)} · ${esc(items[0].label)}</text>
      </svg>
      <ul class="share-legend">${legend}</ul>
    </div>`,
  );
}

/* 产业阶段路线图 */
function timelineChart(chart: TimelineChart): string {
  const items = chart.items ?? (chart as any).points ?? [];
  if (!items.length) return '';
  const nodes = items
    .map(
      (item, i) => `
      <div class="timeline-node">
        <span class="timeline-step">${String(i + 1).padStart(2, '0')}</span>
        <b class="timeline-label">${esc(item.label)}</b>
        <strong class="timeline-title">${esc(item.title)}</strong>
        ${item.desc ? `<p>${esc(item.desc)}</p>` : ''}
      </div>`,
    )
    .join('');
  return chartCard('timeline', chart, `<div class="timeline-chart">${nodes}</div>`);
}

/* 能力雷达图：5-8 维度综合对比（源自 industry-chart-builder 模板 05） */
function radarChart(chart: RadarChart): string {
  const axes = (chart.axes ?? []).filter(Boolean).slice(0, 8);
  const series = (chart.series || []).filter((s) => s.values?.length === axes.length);
  if (axes.length < 3 || !series.length) return '';
  const W = 880;
  const H = 240;
  const cx = 200;
  const cy = H / 2;
  const R = 88;
  const n = axes.length;
  const angle = (i: number) => (Math.PI * 2 * i) / n - Math.PI / 2;
  const px = (i: number, v: number) => cx + Math.cos(angle(i)) * R * (Math.max(v, 0) / 100);
  const py = (i: number, v: number) => cy + Math.sin(angle(i)) * R * (Math.max(v, 0) / 100);

  const webs = Array.from({ length: 4 }, (_, g) => {
    const rr = (R * (g + 1)) / 4;
    const pts = axes.map((_, i) => `${(cx + Math.cos(angle(i)) * rr).toFixed(1)} ${(cy + Math.sin(angle(i)) * rr).toFixed(1)}`).join(' ');
    return `<polygon class="radar-web" points="${pts}"></polygon>`;
  }).join('');
  const spokes = axes
    .map((_, i) => `<line class="radar-spoke" x1="${cx}" y1="${cy}" x2="${px(i, 100).toFixed(1)}" y2="${py(i, 100).toFixed(1)}"></line>`)
    .join('');
  const axisLabels = axes
    .map((label, i) => {
      const lx = px(i, 118);
      const ly = py(i, 118);
      return `<text class="axis" x="${lx.toFixed(1)}" y="${(ly + 3.5).toFixed(1)}" text-anchor="${lx > cx + 6 ? 'start' : lx < cx - 6 ? 'end' : 'middle'}">${esc(label)}</text>`;
    })
    .join('');
  const polys = series
    .map((s, si) => {
      const color = CHART_COLORS[si % CHART_COLORS.length];
      const pts = s.values.map((v, i) => `${px(i, v).toFixed(1)} ${py(i, v).toFixed(1)}`).join(' ');
      const dash = s.dashed ? ' style="stroke-dasharray:4 3"' : '';
      const dots = s.values
        .map((v, i) => `<circle class="radar-dot" cx="${px(i, v).toFixed(1)}" cy="${py(i, v).toFixed(1)}" fill="${color}"${s.dashed ? ' opacity="0.55"' : ''}></circle>`)
        .join('');
      return `<polygon class="radar-poly" points="${pts}" stroke="${color}" fill="${color}"${dash}></polygon>${dots}`;
    })
    .join('');
  const legend = series
    .map((s, si) => {
      const color = CHART_COLORS[si % CHART_COLORS.length];
      return `<li><i style="background:${color}"></i><span>${esc(s.label)}</span></li>`;
    })
    .join('');

  return chartCard(
    'radar',
    chart,
    `<div class="radar-layout">
      <svg class="insight-svg radar-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(chart.title)}雷达图">
        ${webs}${spokes}${polys}${axisLabels}
      </svg>
      <ul class="radar-legend">${legend}</ul>
    </div>`,
  );
}

/* 转化漏斗：层级逐级流失（源自 industry-chart-builder 模板 06，纯 CSS） */
function funnelChart(chart: FunnelChart): string {
  const steps = (chart.steps ?? (chart as any).points ?? []).filter((s) => Number.isFinite(s.value) && s.value >= 0);
  const top = steps[0]?.value;
  if (steps.length < 2 || !top) return '';
  const rows = steps
    .map((s, i) => {
      const pct = 22 + Math.sqrt(s.value / top) * 78;
      const color = CHART_COLORS[i % CHART_COLORS.length];
      const show = s.display ?? `${fmtNum(s.value)}${esc(chart.unit)}`;
      const drop = i > 0 ? `<span class="funnel-drop">${((s.value / steps[i - 1].value) * 100).toFixed(1)}%</span>` : '';
      return `
        <div class="funnel-row">
          <div class="funnel-bar" style="width:${pct.toFixed(1)}%;background:${color}">${esc(s.label)}　${show}</div>
          ${drop}
        </div>`;
    })
    .join('');
  return chartCard(
    'funnel',
    chart,
    `<div class="funnel-chart">${rows}</div>
    <div class="insight-caption">层级宽度按 √占比 缩放 · 单位：${esc(chart.unit)}</div>`,
  );
}

/* 竞争格局气泡图：x 份额、y 增速、r 体量（源自 industry-chart-builder 模板 03） */
function bubbleChart(chart: BubbleChart): string {
  const all = (chart.points ?? []).filter((p) => Number.isFinite(p.x) && Number.isFinite(p.y));
  const pts = all.filter((p) => p.x >= 0 && p.y >= 0 && Number.isFinite(p.r) && p.r >= 0);
  if (all.length < 2) return '';
  const W = 880;
  const H = 240;
  const padL = 52;
  const padR = 24;
  const padT = 20;
  const padB = 34;
  const iw = W - padL - padR;
  const ih = H - padT - padB;
  const maxX = Math.max(...pts.map((p) => p.x), 1) * 1.15;
  const maxY = Math.max(...pts.map((p) => p.y), 1) * 1.15;
  const maxR = Math.max(...pts.map((p) => p.r)) || 1;
  const x = (v: number) => padL + (Math.max(v, 0) / maxX) * iw;
  const y = (v: number) => padT + ih - (Math.max(v, 0) / maxY) * ih;
  const r = (v: number) => Math.max(Math.sqrt(v / maxR) * 30, 4);

  const grid = Array.from({ length: 4 }, (_, g) => {
    const gy = padT + (g / 3) * ih;
    const gv = Math.round((maxY * (3 - g)) / 3 * 10) / 10;
    return `<line class="grid" x1="${padL}" y1="${gy.toFixed(1)}" x2="${W - padR}" y2="${gy.toFixed(1)}"></line><text class="axis" x="${padL - 8}" y="${(gy + 3.5).toFixed(1)}" text-anchor="end">${fmtNum(gv)}</text>`;
  }).join('');
  const xTicks = Array.from({ length: 4 }, (_, g) => {
    const gx = padL + (g / 3) * iw;
    const gv = Math.round((maxX * g) / 3 * 10) / 10;
    return `<line class="tick" x1="${gx.toFixed(1)}" y1="${(padT + ih).toFixed(1)}" x2="${gx.toFixed(1)}" y2="${(padT + ih + 4).toFixed(1)}"></line><text class="axis" x="${gx.toFixed(1)}" y="${(H - 16).toFixed(1)}" text-anchor="middle">${fmtNum(gv)}</text>`;
  }).join('');
  const circles = pts
    .map((p, i) => {
      const color = CHART_COLORS[i % CHART_COLORS.length];
      const anchor = x(p.x) > W - padR - 90 ? 'end' : 'start';
      const lx = anchor === 'end' ? x(p.x) - r(p.r) - 5 : x(p.x) + r(p.r) + 5;
      return (
        `<circle class="bubble-dot" cx="${x(p.x).toFixed(1)}" cy="${y(p.y).toFixed(1)}" r="${r(p.r).toFixed(1)}" fill="${color}"></circle>` +
        `<text class="vlabel" x="${lx.toFixed(1)}" y="${(y(p.y) + 3.5).toFixed(1)}" text-anchor="${anchor}">${esc(p.label)}</text>`
      );
    })
    .join('');
  const xAxisLabel = chart.xAxis ?? '市场份额（%）';
  const yAxisLabel = chart.yAxis ?? '增速（%）';

  return chartCard(
    'bubble',
    chart,
    `<div class="insight-chart-wrap">
      <svg class="insight-svg bubble-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(chart.title)}气泡图">
        ${grid}
        <line class="axis-line" x1="${padL}" y1="${(padT + ih).toFixed(1)}" x2="${W - padR}" y2="${(padT + ih).toFixed(1)}"></line>
        <line class="axis-line" x1="${padL}" y1="${padT}" x2="${padL}" y2="${(padT + ih).toFixed(1)}"></line>
        ${xTicks}
        ${circles}
        <text class="axis axis-name" x="${W - padR}" y="${(H - 2).toFixed(1)}" text-anchor="end">${esc(xAxisLabel)}</text>
        <text class="axis axis-name axis-name-y" x="${padL + 6}" y="${(padT + 12).toFixed(1)}" text-anchor="start">${esc(yAxisLabel)}</text>
      </svg>
    </div>`,
  );
}

/* ---------------- 图表按章节归属 ---------------- */
interface MdBlock {
  heading: string;
  level: number;
  html: string;
}

function stripTags(html: string): string {
  return html.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();
}

/** markdown 渲染后的 HTML 按 h1~h4 切块，作为图表的落点 */
function splitMarkdownBlocks(html: string): MdBlock[] {
  // 正文里未被解析层链接化的纯文本角标（历史数据 / LLM 直出）统一补成可点击链接
  const linked = html.replace(/\[(\d{1,2})\]/g, (raw, num: string) => {
    const n = Number(num);
    if (n <= 0 || n >= 50) return raw;
    return `<a class="cite-ref" href="#ref-${n}" data-ai-ref="ref-${n}" title="查看参考来源 [${n}]">[${n}]</a>`;
  });
  const parts = linked.split(/(?=<h[1-4][\s>])/i);
  const blocks: MdBlock[] = [];
  for (const part of parts) {
    if (!part.trim()) continue;
    const m = part.match(/^<h([1-4])([^>]*)>([\s\S]*?)<\/h\1>/i);
    if (!m) {
      if (blocks.length) blocks[blocks.length - 1].html += part;
      else blocks.push({ heading: '', level: 0, html: part });
      continue;
    }
    blocks.push({ heading: stripTags(m[3]), level: Number(m[1]), html: part });
  }
  return blocks;
}

/** 章节标题与图表归属关键词的匹配度 */
function headingScore(key: string, heading: string): number {
  const a = key.replace(/\s+/g, '');
  const b = heading.replace(/\s+/g, '');
  if (!a || !b) return 0;
  if (b.includes(a) || a.includes(b)) return 100 + Math.min(a.length, b.length);
  let score = 0;
  for (let i = 0; i + 2 <= a.length; i++) {
    if (b.includes(a.slice(i, i + 2))) score += 1;
  }
  return score;
}

/** 图表落到最匹配的章节；单章节最多 2 张，溢出时就近分散到空章节，避免图表堆在一起 */
function assignCharts(headings: string[], charts: ReportChart[]): ReportChart[][] {
  const buckets: ReportChart[][] = headings.map(() => []);
  const maxPerSection = 2;
  charts.forEach((chart) => {
    const key = (chart.section ?? '').trim() || chart.title.trim();
    let best = -1;
    let bestScore = -1;
    headings.forEach((h, i) => {
      const score = key ? headingScore(key, h) : 0;
      if (score > bestScore) {
        bestScore = score;
        best = i;
      }
    });
    if (best < 0) best = 0;
    if (buckets[best].length >= maxPerSection) {
      // 优先找同关键词但还没满的章节
      const matched = headings.findIndex(
        (h, i) => i !== best && buckets[i].length < maxPerSection && headingScore(key, h) > 0,
      );
      if (matched >= 0) {
        buckets[matched].push(chart);
        return;
      }
      // 否则就近（前→后）找还没满的章节，确保单章不超过 2 张
      for (let d = 1; d < headings.length; d++) {
        const after = best + d;
        if (after < headings.length && buckets[after].length < maxPerSection) {
          buckets[after].push(chart);
          return;
        }
        const before = best - d;
        if (before >= 0 && buckets[before].length < maxPerSection) {
          buckets[before].push(chart);
          return;
        }
      }
    }
    buckets[best].push(chart);
  });
  return buckets;
}

/* ---------------- 章节渲染 ---------------- */
interface ReportUnit {
  heading: string;
  html: string;
  level: number;
  markdown: boolean;
  sectionIdx: number;
  deepHtml: string;
}

function sectionBody(section: Section): string {
  switch (section.kind) {
    case 'prose':
      return `<div class="prose">${(section.paragraphs ?? []).map((p) => `<p>${esc(p)}</p>`).join('')}</div>`;
    case 'bullets':
      return `<ul class="bullets">${(section.bullets ?? []).map((b) => `<li>${esc(b)}</li>`).join('')}</ul>`;
    case 'chart':
      return chartSvg(section);
    case 'bars':
      return barsHtml(section);
    case 'swot':
      return swotHtml(section);
    case 'risk':
      return riskHtml(section);
    default:
      return '';
  }
}

/** 把章节展开成渲染单元：markdown 章节按标题再切分，其余章节保持一段 */
function buildUnits(sections: Section[]): ReportUnit[] {
  const units: ReportUnit[] = [];
  sections.forEach((section, idx) => {
    if (section.kind === 'markdown') {
      const blocks = splitMarkdownBlocks((section.paragraphs ?? []).join(''));
      // 报告页头已展示主题，markdown 里重复的一级标题不再渲染
      const usable = blocks[0]?.level === 1 ? blocks.slice(1) : blocks;
      if (!usable.length) {
        units.push({ heading: section.heading || '', html: '', level: 2, markdown: true, sectionIdx: idx, deepHtml: '' });
        return;
      }
      usable.forEach((b) =>
        units.push({ heading: b.heading, html: b.html, level: b.level, markdown: true, sectionIdx: idx, deepHtml: '' }),
      );
      return;
    }
    const deep = (section.deepDive ?? []).map((d) => `<li>${esc(d)}</li>`).join('');
    units.push({
      heading: section.heading,
      html: sectionBody(section),
      level: 2,
      markdown: false,
      sectionIdx: idx,
      deepHtml: deep
        ? `<div class="report-deep"><div class="report-deep-title">深挖补充 DEEP DIVE</div><ul class="bullets">${deep}</ul></div>`
        : '',
    });
  });
  return units;
}

function chartBlockHtml(charts: ReportChart[]): string {
  if (!charts.length) return '';
  const cards = charts
    .map((chart, i) => {
      switch (chart.type) {
        case 'trend':
          return trendChart(chart, i);
        case 'compare':
          return compareChart(chart);
        case 'share':
          return shareChart(chart, i);
        case 'timeline':
          return timelineChart(chart);
        case 'radar':
          return radarChart(chart);
        case 'funnel':
          return funnelChart(chart);
        case 'bubble':
          return bubbleChart(chart);
      }
    })
    .filter(Boolean)
    .join('');
  if (!cards) return '';
  return `<div class="section-charts">${cards}</div>`;
}

function renderUnits(units: ReportUnit[], buckets: ReportChart[][]): string {
  let h2Seq = 0;
  return units
    .map((u, i) => {
      const charts = chartBlockHtml(buckets[i] ?? []);
      if (u.markdown) {
        if (u.level <= 2 && u.heading) {
          h2Seq += 1;
          const body = u.html.replace(/^<h[12][^>]*>[\s\S]*?<\/h[12]>/i, '');
          return `
    <div class="section section-md markdown-body">
      <div class="sec-head">
        <span class="sec-index">${String(h2Seq).padStart(2, '0')}</span>
        <span class="sec-title">${esc(u.heading)}</span>
      </div>
      ${body}${charts}
    </div>`;
        }
        return `<div class="section section-md markdown-body">${u.html}${charts}</div>`;
      }
      return `
    <div class="section">
      <div class="sec-head">
        <span class="sec-index">${String(u.sectionIdx + 1).padStart(2, '0')}</span>
        <span class="sec-title">${esc(u.heading)}</span>
      </div>
      ${u.html}
      ${charts}
      ${u.deepHtml}
    </div>`;
    })
    .join('');
}

/* 核心结论清洗：旧报告可能在结论里残留「第一，」「第二、」这类行文序号，
   以及「本章核心判断：」这类前缀标签，展示前统一剥掉，保证每条是独立结论句。 */
function cleanTakeawayText(text: string): string {
  return text
    .replace(/^\s*(?:本章核心判断|核心判断|本章要点|核心要点|本章结论|核心结论|本章小结|要点|结论)\s*[:：]\s*/g, '')
    .replace(/(?:^|(?<=[。；;，,、]))\s*第[一二三四五六七八九十]+[、,，.．]\s*/g, '')
    .trim();
}

/* 报告未显式给出 takeaways 时，从摘要/正文首段回退提取 */
function deriveTakeaways(r: Report): Takeaway[] {
  const raw = r.summary || (r.sections[0]?.paragraphs ?? []).join(' ');
  if (!raw) return [];
  const text = raw.includes('<')
    ? new DOMParser().parseFromString(raw, 'text/html').body.textContent ?? ''
    : raw;
  const sentences = text
    .replace(/\s+/g, ' ')
    .split(/(?<=[。！？])/)
    .map((s) => s.trim())
    .filter((s) => s.length >= 12 && s.length <= 140);
  return sentences.slice(0, 4).map((text) => ({ text, strength: 'inferred' as const, refs: [] }));
}

/* 格式体检提示：只提示「必需要素」缺失与质量守门结论。
   报告审查明细属于调研卡片（过程页）的内容，不在报告里展示。 */
function structureHtml(s: ReportStructure | undefined): string {
  if (!s) return '';
  const missing = s.missing ?? [];
  const suggested = s.suggested ?? [];
  const q = s.quality;
  const ok = s.ok && (!q || (q.citation_ok && q.claim_ok));
  const parts = [s.ok ? '格式体检 · 通过' : `格式体检 · 缺少 ${missing.join('、')}`];
  if (q) {
    parts.push(q.citation_ok ? '引用✓' : `引用⚠${q.citation_issues}`);
    if (q.claim_total) {
      parts.push(q.claim_ok ? `数值主张✓${q.claim_supported}/${q.claim_total}` : `数值主张⚠${q.claim_issues}`);
    }
  }
  const label = parts.join(' · ');
  const tip = [
    `要素：${(s.invariants ?? []).map((i) => `${i.label}${i.ok ? '✓' : '✗'}`).join(' ')}`,
    q && !q.citation_ok ? '存在引用校验问题（编造/越界/未引用），详见后端 citation_check' : '',
    q && !q.claim_ok ? '部分数值主张在证据池中找不到同形数字（可能是口径换算），已标注存疑' : '',
    suggested.length ? `可考虑补充：${suggested.join('、')}` : '',
  ]
    .filter(Boolean)
    .join(' · ');

  const cls = ok ? ' is-ok' : ' is-warn';
  return `<div class="report-structure${cls}" title="${esc(tip)}"><span class="rs-dot"></span>${esc(
    label,
  )}</div>`;
}

/* ---------------- 完整报告 ---------------- */

/**
 * 把摘要文本里的引用标记（[1] / [1][2] / [1,2] / [1、2] / [1-3] / ［1］）转成可点击角标，
 * 点击后跳转到文末参考资料清单中带 #ref-n 锚点的对应条目。
 */
function linkifySummary(text: string): string {
  const safe = esc(text).replace(/［/g, '[').replace(/］/g, ']');
  return safe.replace(/\[([0-9]+(?:\s*[,，、\-–—]\s*[0-9]+)*)\]/g, (whole, nums: string) => {
    const parts = Array.from(new Set(nums.match(/\d+/g) ?? []))
      .map((n) => parseInt(n, 10))
      .filter((n) => Number.isFinite(n) && n > 0);
    if (!parts.length) return whole;
    const linked = parts
      .map(
        (n) =>
          `<a class="summary-ref" href="#ref-${n}" data-ai-ref="ref-${n}" title="查看参考来源 [${n}]">[${n}]</a>`,
      )
      .join('');
    return `<span class="summary-refs">${linked}</span>`;
  });
}

/* 引用来源分级：1 级（含旧 P1/P2）→ 权威；其余（含 2/3 级与缺失）→ 辅助 */
export function citationTiers(citations: Citation[]): { solid: number; aux: number } {
  let solid = 0;
  let aux = 0;
  for (const c of citations) {
    const g = (c.grade || '').toUpperCase();
    if (g === '1' || g === 'P1' || g === 'P2') solid += 1;
    else aux += 1;
  }
  return { solid, aux };
}

/* 来源堆叠条：权威 / 辅助两段按占比铺满 */
export function evidenceBarHtml(citations: Citation[]): string {
  const { solid, aux } = citationTiers(citations);
  const total = solid + aux;
  if (!total) return '';
  const solidPct = total ? Math.round((solid / total) * 100) : 0;
  const auxPct = 100 - solidPct;
  return `<div class="evidence-bar" title="权威来源 ${solid} / 辅助来源 ${aux}">
      <div class="evidence-seg tier1" style="width: calc(${solidPct}% - 1px)"></div>
      <div class="evidence-seg tier2" style="width: calc(${auxPct}% - 1px)"></div>
    </div>
    <div class="evidence-legend">
      <span class="legend-item"><i class="legend-dot tier1"></i>权威来源 (${solid})</span>
      <span class="legend-item"><i class="legend-dot tier2"></i>辅助来源 (${aux})</span>
    </div>`;
}

/* 调研维度胶囊；无维度名时退回计数文案 */
export function dimTagsHtml(r: Report): string {
  const dims = (r.dims || []).filter((d) => String(d).trim());
  if (dims.length) {
    return dims.map((d) => `<span class="dim-tag">${esc(d)}</span>`).join('');
  }
  return `<span class="dim-tag">${esc(r.headline.value)}</span>`;
}

/* 头部元信息区：上(维度) + 下(时间 | 来源) */
function metaDashboardHtml(r: Report): string {
  const years = (r.metric2.value || '').match(/(19|20)\d{2}/g) || [];
  const startYear = years[0] || '';
  const endYear = years[1] || years[0] || '';
  const nowMatch = (r.updatedAt || '').match(/(19|20)\d{2}/);
  const nowYear = nowMatch ? nowMatch[0] : String(new Date().getFullYear());
  let progress = 0;
  if (startYear && endYear) {
    const s = +startYear, e = +endYear, n = +nowYear;
    progress = e > s ? Math.max(0, Math.min(100, ((n - s) / (e - s)) * 100)) : 0;
  }
  const total = startYear && endYear ? +endYear - +startYear : 0;
  const history = startYear ? Math.max(0, +nowYear - +startYear) : 0;
  const forecast = endYear ? Math.max(0, +endYear - +nowYear) : 0;
  return `
    <div class="meta-dashboard">
      <div class="timeline">
        ${startYear ? `<span class="tl-year">${startYear}</span>` : ''}
        <div class="tl-track">
          <span class="tl-progress" style="width:${progress.toFixed(1)}%"></span>
          <span class="tl-now" style="left:${progress.toFixed(1)}%"></span>
          <span class="tl-now-label" style="left:${progress.toFixed(1)}%">${nowYear} · 当前</span>
        </div>
        ${endYear ? `<span class="tl-year">${endYear}</span>` : ''}
      </div>
      <div class="stat-sub">${total} 年跨度 · 历史 ${history} 年 · 预测 ${forecast} 年</div>
    </div>`;
}

export function fullReportHtml(r: Report, depth: ReportDepth): string {
  const sections = depth === 'deep' ? r.sections : r.sections.filter((s) => s.depth !== 'deep');
  const takeaways = r.takeaways?.length ? r.takeaways : deriveTakeaways(r);
  // 图表按标题归属到对应章节，不再集中堆在报告头部
  const units = buildUnits(sections);
  const buckets = assignCharts(
    units.map((u) => u.heading),
    r.charts ?? [],
  );
  const bodyHtml = renderUnits(units, buckets);
  return `
    <div class="report">
      <div class="report-head">
        <div class="header-top">
          <div class="report-kicker">报告由AI生成，仅供参考，不构成任何建议或决策</div>
        <div class="report-updated">更新于 ${esc(r.updatedAt)}</div>
        </div>
        <h2 class="report-title">${esc(r.topic)}调研报告</h2>
        <div class="hero-rule"></div>
        ${metaDashboardHtml(r)}
        <div class="report-summary">${linkifySummary(r.summary)}</div>
        ${structureHtml(r.structure)}
      </div>

      ${takeaways.length ? `<div class="takeaways">
        <div class="takeaways-title">核心结论</div>
        <ol>
          ${takeaways
            .map((t) => {
              const body = esc(cleanTakeawayText(t.text));
              return `<li>${body}${
                t.refs?.length ? `<span class="trefs">[${t.refs.map((i) => i + 1).join(',')}]</span>` : ''
              }</li>`;
            })
            .join('')}
        </ol>
      </div>` : ''}

      ${bodyHtml}
    </div>`;
}

/* ================================================================
 * 导出：报告 → Markdown
 * ----------------------------------------------------------------
 * 与 fullReportHtml 共用同一份数据与同一套 depth 过滤规则，
 * 保证「页面上看到的」和「导出的」章节集合一致。
 * ================================================================ */

function mdCell(v: string): string {
  return v.replace(/\r?\n+/g, ' ').replace(/\|/g, '\\|').trim();
}

function mdTable(head: string[], rows: string[][]): string {
  const row = (cells: string[]) => `| ${cells.map(mdCell).join(' | ')} |`;
  return [row(head), row(head.map(() => '---')), ...rows.map(row)].join('\n');
}

/* ---------------- HTML → Markdown（正文接口返回的是 HTML 片段） ---------------- */

function inlineMd(node: Node): string {
  if (node.nodeType === Node.TEXT_NODE) return (node.textContent ?? '').replace(/\s+/g, ' ');
  if (node.nodeType !== Node.ELEMENT_NODE) return '';
  const el = node as HTMLElement;
  const tag = el.tagName.toLowerCase();
  if (tag === 'br') return '  \n';
  const inner = Array.from(el.childNodes).map(inlineMd).join('');
  const trimmed = inner.trim();
  switch (tag) {
    case 'strong':
    case 'b':
      return trimmed ? `**${trimmed}**` : '';
    case 'em':
    case 'i':
      return trimmed ? `*${trimmed}*` : '';
    case 'code':
      return trimmed ? `\`${trimmed}\`` : '';
    case 'a': {
      // 引用角标 <a class="cite-ref">[1]</a> 只保留角标文本
      if (el.classList.contains('cite-ref')) return trimmed;
      const href = el.getAttribute('href') ?? '';
      return href ? `[${trimmed}](${href})` : inner;
    }
    case 'img': {
      const src = el.getAttribute('src') ?? '';
      return src ? `![${el.getAttribute('alt') ?? ''}](${src})` : '';
    }
    default:
      return inner;
  }
}

function tableMd(table: HTMLElement): string {
  const rows = Array.from(table.querySelectorAll('tr')).map((tr) =>
    Array.from(tr.children).map((cell) => inlineMd(cell).replace(/\s+/g, ' ').trim()),
  );
  if (!rows.length) return '';
  const width = Math.max(...rows.map((r) => r.length));
  const pad = (cells: string[]) => [...cells, ...Array(width - cells.length).fill('')];
  return mdTable(pad(rows[0]), rows.slice(1).map(pad));
}

function htmlToMarkdown(html: string): string {
  const doc = new DOMParser().parseFromString(html, 'text/html');
  const out: string[] = [];

  const walk = (node: Node): void => {
    if (node.nodeType === Node.TEXT_NODE) {
      const text = (node.textContent ?? '').trim();
      if (text) out.push(text);
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    const el = node as HTMLElement;
    const tag = el.tagName.toLowerCase();
    const text = () => inlineMd(el).replace(/[ \t]+/g, ' ').trim();

    if (/^h[1-6]$/.test(tag)) {
      // 报告页头已有一级标题，正文标题整体下沉一级，最多到 h3
      const level = Math.min(4, Number(tag[1]) + 1);
      const heading = text();
      if (heading) out.push(`${'#'.repeat(level)} ${heading}`);
      return;
    }

    switch (tag) {
      case 'p': {
        const body = text();
        if (body) out.push(body);
        return;
      }
      case 'ul':
      case 'ol': {
        const items = Array.from(el.children).filter((c) => c.tagName.toLowerCase() === 'li');
        const lines = items
          .map((li, i) => {
            const body = inlineMd(li).replace(/\s+/g, ' ').trim();
            return body ? `${tag === 'ol' ? `${i + 1}.` : '-'} ${body}` : '';
          })
          .filter(Boolean);
        if (lines.length) out.push(lines.join('\n'));
        return;
      }
      case 'table': {
        const table = tableMd(el);
        if (table) out.push(table);
        return;
      }
      case 'pre': {
        const code = (el.textContent ?? '').trim();
        if (code) out.push(`\`\`\`\n${code}\n\`\`\``);
        return;
      }
      case 'blockquote': {
        const body = text();
        if (body) out.push(body.split('\n').map((line) => `> ${line}`).join('\n'));
        return;
      }
      case 'hr':
        out.push('---');
        return;
      case 'div':
      case 'section':
      case 'article':
      case 'figure':
      case 'tbody':
      case 'body':
        Array.from(el.childNodes).forEach(walk);
        return;
      default: {
        const body = text();
        if (body) out.push(body);
      }
    }
  };

  Array.from(doc.body.childNodes).forEach(walk);
  return out.join('\n\n');
}

function sectionMarkdown(s: Section): string {
  // markdown 章节的原始正文存在 paragraphs 里；后端给的是 HTML 片段，先转成 Markdown
  if (s.kind === 'markdown') {
    const raw = (s.paragraphs ?? []).join('').trim();
    if (!raw) return s.heading ? `## ${s.heading}` : '';
    return raw.includes('<') ? htmlToMarkdown(raw) : raw;
  }

  const parts: string[] = [];
  if (s.heading) parts.push(`## ${s.heading}`);
  if (s.paragraphs?.length) parts.push(s.paragraphs.filter((p) => p.trim()).join('\n\n'));
  if (s.bullets?.length) parts.push(s.bullets.filter((b) => b.trim()).map((b) => `- ${b}`).join('\n'));
  if (s.series?.length) {
    const unit = s.unit ? `（${s.unit}）` : '';
    parts.push(mdTable(['年份', `数值${unit}`], s.series.map((p) => [p.year, String(p.value)])));
  }
  if (s.bars?.length) parts.push(mdTable(['名称', '占比'], s.bars.map((b) => [b.name, `${b.pct}%`])));
  if (s.swot) {
    const quadrants: [string, string[]][] = [
      ['优势 Strengths', s.swot.strengths],
      ['劣势 Weaknesses', s.swot.weaknesses],
      ['机会 Opportunities', s.swot.opportunities],
      ['威胁 Threats', s.swot.threats],
    ];
    quadrants.forEach(([label, items]) => {
      if (items?.length) parts.push(`### ${label}\n${items.map((i) => `- ${i}`).join('\n')}`);
    });
  }
  if (s.risks?.length) {
    parts.push(
      mdTable(
        ['风险', '可能性', '影响'],
        s.risks.map((r) => [r.name, String(r.likelihood), String(r.impact)]),
      ),
    );
  }
  if (s.deepDive?.length) {
    parts.push(`### 深挖补充\n${s.deepDive.map((d) => `- ${d}`).join('\n')}`);
  }
  return parts.filter(Boolean).join('\n\n');
}

/** 把报告导出为 Markdown 文本（图表转成表格，SWOT/风险转成小节/表格）。 */
export function reportMarkdown(r: Report, depth: ReportDepth): string {
  const sections = depth === 'deep' ? r.sections : r.sections.filter((s) => s.depth !== 'deep');
  const takeaways = r.takeaways?.length ? r.takeaways : deriveTakeaways(r);
  const metric3 = r.metric3 ?? { label: '引用来源', value: `${r.citations?.length ?? 0} 条` };

  const out: string[] = [];
  out.push(`# ${r.topic}`);
  out.push(`> ${r.domain} · ${depth === 'deep' ? '深度报告' : '简版报告'} · 更新于 ${r.updatedAt}`);
  out.push(
    `**${r.headline.label}**：${r.headline.value}　　**${r.metric2.label}**：${r.metric2.value}　　**${metric3.label}**：${metric3.value}`,
  );
  if (r.summary) out.push(`## 执行摘要\n\n${r.summary}`);
  if (takeaways.length) {
    out.push(
      '## 核心结论\n\n' +
        takeaways
          .map((t, i) => {
            const refs = t.refs?.length ? ` [${t.refs.map((x) => x + 1).join(',')}]` : '';
            return `${i + 1}. ${cleanTakeawayText(t.text)}（${STRENGTH_LABEL[t.strength]}${refs}）`;
          })
          .join('\n'),
    );
  }
  sections.map(sectionMarkdown).filter(Boolean).forEach((block) => out.push(block));
  if (r.citations?.length) {
    out.push(
      '## 信息来源\n\n' +
        r.citations.map((c, i) => `${i + 1}. ${c.title} — ${c.source}（${c.date}）`).join('\n'),
    );
  }
  out.push(`---\n\n*由研小报导出 · ${new Date().toLocaleString('zh-CN')}*`);
  return out.join('\n\n') + '\n';
}