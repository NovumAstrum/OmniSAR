// Radar time series for the alert panel (spec A2): backscatter with its same-season baseline, and
// the change against that baseline with the area-wide shift removed. Two charts, one y-axis each.
import { h, s, clear, fmtDate, dayNum, iconBtn, infoTip } from './util.js';

const css = (name, dflt) => getComputedStyle(document.documentElement).getPropertyValue(name).trim() || dflt;
const C = { get value() { return css('--brand', '#0F766E'); }, get baseline() { return css('--baseline', '#A3AAB3'); } };
const M = { l: 36, r: 8, t: 10, b: 4 };

function niceStep(span, target) {
  const raw = span / target;
  const mag = 10 ** Math.floor(Math.log10(raw));
  return [1, 2, 2.5, 5, 10].map((k) => k * mag).find((v) => v >= raw) || raw;
}
function ticks(lo, hi, target = 4) {
  const st = niceStep(hi - lo, target);
  const out = [];
  for (let v = Math.ceil(lo / st) * st; v <= hi + 1e-9; v += st) out.push(Math.round(v * 100) / 100);
  return out;
}
function finite(arr) { return arr.filter((v) => v !== null && Number.isFinite(v)); }

function linePath(xs, ys, x, y) {
  let d = '';
  let pen = false;
  for (let i = 0; i < xs.length; i++) {
    const v = ys[i];
    if (v === null || !Number.isFinite(v)) { pen = false; continue; }
    d += `${pen ? 'L' : 'M'}${x(xs[i]).toFixed(1)},${y(v).toFixed(1)}`;
    pen = true;
  }
  return d;
}
function areaPath(xs, ys, x, y, y0) {
  let d = '';
  let run = [];
  const close = () => {
    if (run.length > 1) {
      d += `M${x(run[0][0]).toFixed(1)},${y(y0).toFixed(1)}`;
      for (const [a, b] of run) d += `L${x(a).toFixed(1)},${y(b).toFixed(1)}`;
      d += `L${x(run[run.length - 1][0]).toFixed(1)},${y(y0).toFixed(1)}Z`;
    }
    run = [];
  };
  for (let i = 0; i < xs.length; i++) {
    const v = ys[i];
    if (v === null || !Number.isFinite(v)) { close(); continue; }
    run.push([xs[i], v]);
  }
  close();
  return d;
}

/**
 * data: /api/alerts/{id}/series. opts: {alertType, band}. Draws into `root`.
 */
export function seriesChart(root, data, opts = {}) {
  const bands = Object.keys(data.bands || {});
  let band = opts.band && bands.includes(opts.band) ? opts.band : (opts.alertType === 'forest' ? 'VH' : 'VV');
  if (!bands.includes(band)) band = bands[0];
  let table = false;

  const draw = () => {
    const b = data.bands[band];
    const W = Math.max(260, root.clientWidth || 360);
    const xs = data.dates.map(dayNum);
    const x0 = xs[0], x1 = xs[xs.length - 1];
    const x = (v) => M.l + ((v - x0) / (x1 - x0)) * (W - M.l - M.r);

    // top chart: value + baseline
    const H1 = 150;
    const vals = finite([...b.value_db, ...b.baseline_db]);
    let lo = Math.min(...vals), hi = Math.max(...vals);
    const pad = Math.max(0.5, (hi - lo) * 0.08);
    lo -= pad; hi += pad;
    const y1 = (v) => M.t + (1 - (v - lo) / (hi - lo)) * (H1 - M.t - M.b);
    // bottom chart: deviation around 0
    const H2 = 92;
    const dv = finite(b.deviation_db);
    const amp = Math.max(2, ...dv.map(Math.abs)) * 1.1;
    const y2 = (v) => M.t + (1 - (v + amp) / (2 * amp)) * (H2 - M.t - 18);

    const det = data.detected ? dayNum(data.detected) : null;
    const ws = data.window_start ? dayNum(data.window_start) : null;
    const years = [];
    for (let yr = new Date(x0 * 864e5).getUTCFullYear() + 1; yr <= new Date(x1 * 864e5).getUTCFullYear(); yr++) years.push(yr);

    const marks = (H, labelled) => {
      const g = s('g');
      if (ws !== null && det !== null && ws < det) g.append(s('rect', { class: 'band', x: x(ws), y: M.t, width: Math.max(1, x(det) - x(ws)), height: H - M.t - (labelled ? 18 : M.b) }));
      if (det !== null) {
        g.append(s('line', { class: 'mark', x1: x(det), x2: x(det), y1: M.t - 2, y2: H - (labelled ? 18 : M.b) }));
      }
      return g;
    };
    const grid = (yt, y, H, bottomAxis) => {
      const g = s('g', { class: 'grid' });
      const ax = s('g', { class: 'axis' });
      for (const t of yt) {
        g.append(s('line', { x1: M.l, x2: W - M.r, y1: y(t), y2: y(t) }));
        ax.append(s('text', { x: M.l - 6, y: y(t) + 3.5, 'text-anchor': 'end' }, String(t)));
      }
      if (bottomAxis) {
        for (const yr of years) {
          const xv = x(Date.UTC(yr, 0, 1) / 864e5);
          ax.append(s('text', { x: xv, y: H - 4, 'text-anchor': 'middle' }, String(yr)));
          g.append(s('line', { x1: xv, x2: xv, y1: H - 18, y2: H - 14 }));
        }
      }
      return [g, ax];
    };

    const svg1 = s('svg', { viewBox: `0 0 ${W} ${H1}`, height: H1, role: 'img', 'aria-label': `${band} backscatter and same-season baseline, dB` });
    svg1.append(...grid(ticks(lo, hi), y1, H1, false), marks(H1, false));
    svg1.append(s('path', { d: linePath(xs, b.baseline_db, x, y1), fill: 'none', stroke: C.baseline, 'stroke-width': 2, 'stroke-linejoin': 'round', 'stroke-linecap': 'round' }));
    svg1.append(s('path', { d: linePath(xs, b.value_db, x, y1), fill: 'none', stroke: C.value, 'stroke-width': 2, 'stroke-linejoin': 'round', 'stroke-linecap': 'round' }));
    if (det !== null) svg1.append(s('text', { class: 'mark-label', x: Math.min(x(det) + 4, W - 46), y: M.t + 8 }, 'detected'));
    const cross1 = s('line', { class: 'cross', y1: M.t, y2: H1 - M.b, visibility: 'hidden' });
    svg1.append(cross1);

    const svg2 = s('svg', { viewBox: `0 0 ${W} ${H2}`, height: H2, role: 'img', 'aria-label': `${band} change against the baseline, dB` });
    svg2.append(...grid(ticks(-amp, amp, 3), y2, H2, true), marks(H2, true));
    svg2.append(s('line', { class: 'zero', x1: M.l, x2: W - M.r, y1: y2(0), y2: y2(0) }));
    svg2.append(s('path', { d: areaPath(xs, b.deviation_db, x, y2, 0), fill: C.value, 'fill-opacity': 0.1 }));
    svg2.append(s('path', { d: linePath(xs, b.deviation_db, x, y2), fill: 'none', stroke: C.value, 'stroke-width': 2, 'stroke-linejoin': 'round', 'stroke-linecap': 'round' }));
    const cross2 = s('line', { class: 'cross', y1: M.t, y2: H2 - 18, visibility: 'hidden' });
    svg2.append(cross2);

    const tip = h('div', { class: 'tip', hidden: true });
    const plots = h('div', { class: 'chart' },
      svg1, h('div', { class: 'chart-title' }, 'Change (dB) ', infoTip('Against the same-season baseline of earlier years, with the area-wide shift removed')), svg2, tip);

    // crosshair: snaps to the nearest date, one tooltip for every series
    const move = (ev) => {
      const r = ev.currentTarget.getBoundingClientRect();
      const px = ((ev.clientX - r.left) / r.width) * W;
      if (px < M.l || px > W - M.r) { leave(); return; }
      const dv0 = x0 + ((px - M.l) / (W - M.l - M.r)) * (x1 - x0);
      let i = 0;
      for (let k = 1; k < xs.length; k++) if (Math.abs(xs[k] - dv0) < Math.abs(xs[i] - dv0)) i = k;
      const cx = x(xs[i]);
      for (const c of [cross1, cross2]) { c.setAttribute('x1', cx); c.setAttribute('x2', cx); c.setAttribute('visibility', 'visible'); }
      const f = (v) => (v === null ? '–' : `${v} dB`);
      clear(tip,
        h('div', { class: 'd' }, fmtDate(data.dates[i])),
        h('div', { class: 'r' }, h('span', {}, h('span', { class: 'key', style: { borderColor: C.value } }), `${band}`), h('b', {}, f(b.value_db[i]))),
        h('div', { class: 'r' }, h('span', {}, 'baseline'), h('b', {}, f(b.baseline_db[i]))),
        h('div', { class: 'r' }, h('span', {}, 'change'), h('b', {}, f(b.deviation_db[i]))));
      tip.hidden = false;
      const pr = plots.getBoundingClientRect();
      const left = (cx / W) * pr.width;
      tip.style.left = `${Math.min(Math.max(left + 10, 0), pr.width - 160)}px`;
      tip.style.top = `${ev.clientY - pr.top + 12}px`;
    };
    const leave = () => {
      tip.hidden = true;
      for (const c of [cross1, cross2]) c.setAttribute('visibility', 'hidden');
    };
    for (const sv of [svg1, svg2]) { sv.addEventListener('pointermove', move); sv.addEventListener('pointerleave', leave); }

    const seg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Radar band' },
      bands.map((bd) => h('button', { class: bd === band ? 'on' : '', onclick: () => { band = bd; draw(); } }, bd)));
    const legend = h('div', { class: 'chart-legend' },
      h('span', {}, h('span', { class: 'key', style: { borderColor: C.value } }), `${band} backscatter (dB)`),
      h('span', {}, h('span', { class: 'key', style: { borderColor: C.baseline } }), 'same-season baseline'));
    const tools = h('span', { class: 'chart-tools' },
      infoTip(`Median of ${data.pixels} px; reference: ${data.reference}`),
      iconBtn('table', table ? 'Hide the table' : 'Show as a table', () => { table = !table; draw(); }, { class: `ico${table ? ' on' : ''}` }));

    const body = [h('div', { class: 'bar', style: { margin: '0 0 2px' } }, seg, legend, h('span', { class: 'sp' }), tools), plots];
    if (table) {
      const rows = data.dates.map((d, i) => h('tr', {}, h('td', {}, d), h('td', { class: 'n' }, String(b.value_db[i] ?? '–')),
        h('td', { class: 'n' }, String(b.baseline_db[i] ?? '–')), h('td', { class: 'n' }, String(b.deviation_db[i] ?? '–'))));
      body.push(h('div', { class: 'tbl-wrap', style: { maxHeight: '220px' } },
        h('table', { class: 'tbl' }, h('thead', {}, h('tr', {}, h('th', {}, 'Date'), h('th', { class: 'n' }, band),
          h('th', { class: 'n' }, 'Baseline'), h('th', { class: 'n' }, 'Change'))), h('tbody', {}, rows))));
    }
    clear(root, ...body);
  };
  draw();
  return { redraw: draw };
}
