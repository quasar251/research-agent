import {
  STRENGTH_LABEL,
  type Report,
  type ReportChart,
  type ReportDepth,
  type Section,
  type EvidenceStrength,
  type Takeaway,
  type ReportStructure,
  type TrendChart,
  type ChartMeta,
  type CompareChart,
  type ShareChart,
  type TimelineChart,
} from './mock';
import { esc } from './common';

/* ================================================================
 * 完整报告渲染（全部为虚拟数据，来源 mock.ts）
 * ----------------------------------------------------------------
 * 1. 章节渲染：prose / bullets / chart / bars / swot / risk
 * 2. fullReportHtml：头部指标 + 核心结论 + 章节 + 信息来源
 *    （由 dialog.ts 阅读模式在卡片内展示，不新建页面）
 * ================================================================ */

function strengthChip(s: EvidenceStrength): string {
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

const CHART_COLORS = ['#ea5b34', '#d7a45c', '#5b8def', '#4fb39a', '#9b7fe8', '#d4779a'];
const CHART_NUMBER = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 });
const CHART_KIND_LABEL: Record<string, string> = {
  trend: 'TREND',
  compare: 'COMPARE',
  share: 'SHARE',
  timeline: 'ROADMAP',
};

function fmtNum(v: number): string {
  return CHART_NUMBER.format(v);
}

function chartCard(kind: string, chart: ChartMeta, body: string): string {
  const sub = chart.subtitle ? `<p class="insight-sub">${esc(chart.subtitle)}</p>` : '';
  const note = chart.note ? `<div class="insight-note">${esc(chart.note)}</div>` : '';
  return `
    <article class="insight-card insight-${kind}">
      <div class="insight-head">
        <span class="insight-kicker">${CHART_KIND_LABEL[kind] ?? kind}</span>
        <h4>${esc(chart.title)}</h4>
        ${sub}
      </div>
      <div class="insight-body">${body}</div>
      ${note}
    </article>`;
}

/* 趋势面积图（横向铺满：viewBox 880×180，接近 1:1 渲染，字号不被放大） */
function trendChart(chart: TrendChart, idx: number): string {
  const pts = chart.points.filter((p) => Number.isFinite(p.value));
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
  const items = chart.items.filter((i) => Number.isFinite(i.value));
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
  const items = chart.items.filter((i) => Number.isFinite(i.value) && i.value >= 0);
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
  if (!chart.items.length) return '';
  const nodes = chart.items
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
  const parts = html.split(/(?=<h[1-4][\s>])/i);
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

/** 图表落到最匹配的章节；单章节最多 2 张，避免图表堆在一起 */
function assignCharts(headings: string[], charts: ReportChart[]): ReportChart[][] {
  const buckets: ReportChart[][] = headings.map(() => []);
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
    if (best < 0) return;
    if (buckets[best].length >= 2) {
      const alt = headings.findIndex(
        (h, i) => i !== best && buckets[i].length < 2 && headingScore(key, h) > 0,
      );
      if (alt >= 0) {
        buckets[alt].push(chart);
        return;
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
        units.push({ heading: section.heading || '', html: '', markdown: true, sectionIdx: idx, deepHtml: '' });
        return;
      }
      usable.forEach((b) =>
        units.push({ heading: b.heading, html: b.html, markdown: true, sectionIdx: idx, deepHtml: '' }),
      );
      return;
    }
    const deep = (section.deepDive ?? []).map((d) => `<li>${esc(d)}</li>`).join('');
    units.push({
      heading: section.heading,
      html: sectionBody(section),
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
      }
    })
    .filter(Boolean)
    .join('');
  if (!cards) return '';
  return `<div class="section-charts">${cards}</div>`;
}

function renderUnits(units: ReportUnit[], buckets: ReportChart[][]): string {
  return units
    .map((u, i) => {
      const charts = chartBlockHtml(buckets[i] ?? []);
      if (u.markdown) {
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

/* 格式体检提示：只提示「必需要素」缺失；推荐主题覆盖度放在 tooltip 里 */
function structureHtml(s: ReportStructure | undefined): string {
  if (!s) return '';
  const missing = s.missing ?? [];
  const suggested = s.suggested ?? [];
  const pct = Math.round((s.coverage ?? 0) * 100);
  const label = s.ok
    ? '格式体检 · 通过'
    : `格式体检 · 缺少 ${missing.join('、')}`;
  const tip = [
    `要素：${(s.invariants ?? []).map((i) => `${i.label}${i.ok ? '✓' : '✗'}`).join(' ')}`,
    `主题覆盖 ${pct}%`,
    suggested.length ? `可考虑补充：${suggested.join('、')}` : '',
  ]
    .filter(Boolean)
    .join(' · ');
  return `<div class="report-structure${s.ok ? ' is-ok' : ' is-warn'}" title="${esc(tip)}"><span class="rs-dot"></span>${esc(label)}</div>`;
}

/* ---------------- 完整报告 ---------------- */
export function fullReportHtml(r: Report, depth: ReportDepth): string {
  const sections = depth === 'deep' ? r.sections : r.sections.filter((s) => s.depth !== 'deep');
  const takeaways = r.takeaways?.length ? r.takeaways : deriveTakeaways(r);
  const depthLabel = depth === 'deep' ? '深度' : '简版';
  // 图表按标题归属到对应章节，不再集中堆在报告头部
  const units = buildUnits(sections);
  const buckets = assignCharts(
    units.map((u) => u.heading),
    r.charts ?? [],
  );
  const bodyHtml = renderUnits(units, buckets);
  // 第二个指标：真实报告按实际数据给（metric2），demo 仍是「三年 CAGR」
  const m2 = r.metric2 ?? { label: '三年 CAGR', value: r.cagr };
  return `
    <div class="report">
      <div class="report-head">
        <div class="report-kicker">deep research · ${esc(r.domain)} · ${depthLabel}报告</div>
        <h2 class="report-title">${esc(r.topic)}深度洞察</h2>
        <div class="report-meta">
          ${r.tags.map((t) => `<span class="tag">${esc(t)}</span>`).join('')}
          <span class="updated">更新于 ${esc(r.updatedAt)}</span>
        </div>
        <div class="report-metrics">
          <div class="report-metric"><span>${esc(r.headline.label)}</span><b>${esc(r.headline.value)}</b></div>
          <div class="report-metric"><span>${esc(m2.label)}</span><b class="report-cagr">${esc(m2.value)}</b></div>
        </div>
        <div class="report-summary">${esc(r.summary)}</div>
        ${structureHtml(r.structure)}
      </div>

      ${takeaways.length ? `<div class="takeaways">
        <div class="takeaways-title">核心结论 KEY TAKEAWAYS</div>
        <ol>
          ${takeaways
            .map(
              (t) =>
                `<li>${esc(t.text)}${strengthChip(t.strength)}${
                  t.refs?.length ? `<span class="trefs">[${t.refs.map((i) => i + 1).join(',')}]</span>` : ''
                }</li>`,
            )
            .join('')}
        </ol>
      </div>` : ''}

      ${bodyHtml}
    </div>`;
}
