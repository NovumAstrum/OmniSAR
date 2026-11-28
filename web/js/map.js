// The map screen: basemaps, alert layers, filters, the month timeline, imagery layers, search,
// place buttons, the legend, an office's own area, drawing a zone, and the full-map mode.
import { app } from './state.js';
import * as api from './api.js';
import { t } from './i18n.js';
import { h, s, clear, fmtDate, debounce, dayNum, TYPE_NAMES, MONTHS, copyText, icon, iconBtn, iconLink, directionsUrl } from './util.js';

const COL = { high: '#C93434', medium: '#D4920A', ink: '#1B1F24', muted: '#5B6470', faint: '#8A929C', brand: '#0F766E', line: '#C5CBD3', page: '#F6F7F9' };
/** Line and ink colours follow the theme's tokens; the tier hues stay fixed (validated pair). */
function readTheme() {
  const cs = getComputedStyle(document.documentElement);
  for (const [k, v] of [['ink', '--ink'], ['muted', '--muted'], ['faint', '--faint'], ['brand', '--brand'], ['line', '--line-strong'], ['page', '--page']]) {
    COL[k] = cs.getPropertyValue(v).trim() || COL[k];
  }
}
const dark = () => document.documentElement.dataset.theme === 'dark';
const POLY_ZOOM = 15;          // outlines from this zoom, markers below it
const BUILDING_ZOOM = 16;
const AREA_NAMES = { park: 'Margalla park', ict: 'ICT outside the park' };
// one row per type and tier: construction rows show the routed alerts (database) and, for the
// admin, the not-routed ICT-wide ones (hollow)
const LAYER_ROWS = [
  ['forest:high', 'Forest loss, high'],
  ['forest:medium', 'Forest loss, medium'],
  ['construction:high', 'Construction, high'],
  ['construction:medium', 'Construction, medium'],
];
const STATUS_CHIPS = [['open ticket', 'Ticket'], ['watchlist', 'Watchlist'], ['closed', 'Closed'],
  ['suppressed', 'Suppressed'], ['not routed', 'Not routed']];
const ROUTED = new Set(['open ticket', 'watchlist', 'closed']);
const statusKey = (p) => (p.status === 'none' ? 'not routed' : p.status);
const isRouted = (p) => ROUTED.has(p.status);
const isAdmin = () => api.getRole() === 'admin';

// ---------------------------------------------------------------- state
const saved = (() => { try { return JSON.parse(localStorage.getItem('omnisar.map2') || '{}'); } catch { return {}; } })();
// Layer switches are kept per view: the admin starts on the high tier, an office on everything routed
// to it (its watchlist is the medium tier; hiding it made offices with only watchlist alerts look empty).
const SHOW_DEFAULT = {
  admin: { 'forest:high': true, 'forest:medium': false, 'construction:high': true, 'construction:medium': false },
  office: { 'forest:high': true, 'forest:medium': true, 'construction:high': true, 'construction:medium': true },
};
const showKind = () => (isAdmin() ? 'admin' : 'office');
const knownRows = (o) => Object.fromEntries(Object.entries(o || {}).filter(([k]) => LAYER_ROWS.some(([r]) => r === k)));
export const S = {
  show: null,
  status: Object.fromEntries(STATUS_CHIPS.map(([k]) => [k, true])),
  cause: '', pattern: '', range: null,
  fires: false, zones: 'none', park: true, ictLine: true, buildings: false, sites: true, hansen: false,
  basemap: 'light',
  img: { sensor: 'off', radar: 'VH', optical: 'false_colour', area: 'park', opacity: 0.85 },
  selected: null,
  ...saved,
};
S.shows = { admin: { ...SHOW_DEFAULT.admin, ...knownRows(saved.shows?.admin || saved.show) },
  office: { ...SHOW_DEFAULT.office, ...knownRows(saved.shows?.office) } };
S.show = S.shows[showKind()];
S.status = { ...Object.fromEntries(STATUS_CHIPS.map(([k]) => [k, true])), ...(saved.status || {}) };
if (saved.img) S.img = { ...S.img, ...saved.img, area: AREA_NAMES[saved.img.area] ? saved.img.area : 'park' };
S.selected = null;
S.range = null;
const persist = debounce(() => {
  try {
    const { selected, range, show, ...keep } = S;
    localStorage.setItem('omnisar.map2', JSON.stringify(keep));
  } catch { /* storage may be blocked */ }
}, 400);

const D = { db: [], ict: null, ictLoading: null, fires: null, zones: null, areas: null, sites: [] };
let map, svgR, fireR, canvasR, markerLayer, polyLayer, selLayer, fireLayer, zoneLayer, maskLayer, areaLayers = {}, buildingLayer, siteLayer;
let imgLayer = null, imgSeq = 0, hansenLayer = null, hansenMeta = null;
const T = {};                    // the timeline
let highlighted = null;
let drawing = null;              // the zone being drawn, or null

// ---------------------------------------------------------------- shapes
const SquareMarker = L.CircleMarker.extend({ _updatePath() { this._renderer._updateSquare(this); } });
L.Canvas.include({
  _updateSquare(layer) {
    if (!this._drawing || layer._empty()) return;
    const p = layer._point;
    const ctx = this._ctx;
    const r = Math.max(Math.round(layer._radius), 1);
    ctx.beginPath();
    ctx.rect(p.x - r, p.y - r, r * 2, r * 2);
    this._fillStroke(ctx, layer);
  },
});

/** A layer row's swatch: the tier's colour, circle = forest, square = construction. */
function swatch(key) {
  const [type, tier] = key.split(':');
  const c = COL[tier];
  if (type === 'forest') return s('svg', { viewBox: '0 0 14 14' }, s('circle', { cx: 7, cy: 7, r: 5.5, fill: c, stroke: '#fff', 'stroke-width': 1.5 }));
  return s('svg', { viewBox: '0 0 14 14' }, s('rect', { x: 1.5, y: 1.5, width: 11, height: 11, fill: c, stroke: '#fff', 'stroke-width': 1.5 }));
}
const lineSwatch = (stroke, dash, w = 2) => s('svg', { viewBox: '0 0 14 14' },
  s('line', { x1: 0, y1: 7, x2: 14, y2: 7, stroke, 'stroke-width': w, 'stroke-dasharray': dash || null }));

function ensureHatch() {
  const svg = svgR && svgR._container;
  if (!svg || svg.querySelector('#hatch-high')) return;
  const defs = s('defs');
  for (const t of ['high', 'medium']) {
    const p = s('pattern', { id: `hatch-${t}`, width: 6, height: 6, patternUnits: 'userSpaceOnUse', patternTransform: 'rotate(45)' });
    p.append(s('rect', { width: 6, height: 6, fill: COL[t], 'fill-opacity': 0.12 }),
      s('line', { x1: 0, y1: 0, x2: 0, y2: 6, stroke: COL[t], 'stroke-width': 2.2, 'stroke-opacity': 0.85 }));
    defs.append(p);
  }
  svg.prepend(defs);
}

// ---------------------------------------------------------------- loading state
// While a layer loads, the map is blurred and says what it is waiting for, so a toggle that has not
// drawn yet does not look broken. Shown only if the wait passes 150 ms (no flicker on fast loads).
const jobs = new Map();
let busyEl = null, busyTimer = null;
function drawBusy() {
  const wrap = document.querySelector('.map-wrap');
  if (!wrap) return;
  if (!busyEl) {
    busyEl = h('div', { class: 'busy', role: 'status', 'aria-live': 'polite', hidden: true }, h('div', { class: 'busy-pill' }, h('span', { class: 'spin' }), h('span', { class: 'busy-t' })));
    wrap.append(busyEl);
  }
  const labels = [...jobs.values()];
  clearTimeout(busyTimer);
  const side = document.getElementById('side');
  if (!labels.length) { busyEl.hidden = true; wrap.classList.remove('busy-on'); side?.classList.remove('busy-on'); return; }
  busyEl.querySelector('.busy-t').textContent = t(labels[labels.length - 1]);
  const show = () => { busyEl.hidden = false; wrap.classList.add('busy-on'); side?.classList.add('busy-on'); };
  if (busyEl.hidden) busyTimer = setTimeout(show, 150); else show();
}
/** Run a load with the map's waiting message; resolves to the load's result. */
export function busy(label, work) {
  const id = Symbol(label);
  jobs.set(id, label);
  drawBusy();
  return Promise.resolve().then(() => (typeof work === 'function' ? work() : work)).finally(() => { jobs.delete(id); drawBusy(); });
}

// ---------------------------------------------------------------- months (the timeline's unit)
const mIndex = (iso) => (Number(iso.slice(0, 4)) - T.y0) * 12 + (Number(iso.slice(5, 7)) - T.m0);
function mYM(i) {
  const t = T.m0 - 1 + i;
  return [T.y0 + Math.floor(t / 12), (t % 12) + 1];
}
const pad2 = (n) => String(n).padStart(2, '0');
const mStart = (i) => { const [y, m] = mYM(i); return `${y}-${pad2(m)}-01`; };
const mEnd = (i) => { const [y, m] = mYM(i); return new Date(Date.UTC(y, m, 0)).toISOString().slice(0, 10); };
const mLabel = (i) => { const [y, m] = mYM(i); return `${MONTHS[m - 1]} ${y}`; };
const rangeNow = () => S.range || [0, T.n - 1];
const clampM = (i) => Math.max(0, Math.min(T.n - 1, i));

// ---------------------------------------------------------------- data
function prep(f) {
  const p = f.properties;
  p._key = `${p.alert_type}:${p.tier}`;
  p._m = T.n ? clampM(mIndex(String(p.detected))) : null;   // the timeline (built after the first load) sets it then
  let w = 180, so = 90, e = -180, n = -90;
  const walk = (c) => {
    if (typeof c[0] === 'number') { w = Math.min(w, c[0]); e = Math.max(e, c[0]); so = Math.min(so, c[1]); n = Math.max(n, c[1]); } else c.forEach(walk);
  };
  walk(f.geometry.coordinates);
  p._bbox = [w, so, e, n];
  return f;
}

export async function loadDb() {
  const fc = await api.get('/api/alerts', { layer: 'db' });
  D.db = fc.features.map(prep);
  drawEmpty();
}
// an office with nothing routed to it says so, instead of showing a map that looks broken
let emptyEl = null;
function drawEmpty() {
  const wrap = document.querySelector('.map-wrap');
  if (!wrap) return;
  if (!emptyEl) { emptyEl = h('div', { class: 'map-empty', role: 'status' }, 'No alerts routed to this office'); wrap.append(emptyEl); }
  emptyEl.hidden = isAdmin() || D.db.length > 0;
}
const wantIct = () => isAdmin() && S.status['not routed'] && (S.show['construction:high'] || S.show['construction:medium']);
async function loadIct() {
  if (!isAdmin()) return [];
  if (D.ict) return D.ict;
  if (!D.ictLoading) {
    setHint('construction', 'loading…');
    D.ictLoading = busy('Loading construction alerts across ICT', api.get('/api/alerts', { layer: 'ict' })).then((fc) => {
      D.ict = fc.features.map(prep);
      setHint('construction', null);
      return D.ict;
    }).catch((e) => { D.ictLoading = null; setHint('construction', e.message); return []; });
  }
  return D.ictLoading;
}
export function getFeature(id) {
  return D.db.find((f) => f.id === id) || (D.ict || []).find((f) => f.id === id) || null;
}
const allFeatures = () => (isAdmin() && D.ict ? [...D.db, ...D.ict] : D.db);

/** Everything the filters let through, except the date range (the histogram counts these). */
function filtered() {
  return allFeatures().filter(({ properties: p }) => S.show[p._key]
    && (!S.cause || p.alert_type !== 'forest' || p.cause === S.cause)
    && (!S.pattern || p.alert_type === 'forest' || p.cause === S.pattern)
    && S.status[statusKey(p)] !== false);
}
function visible() {
  const [a, b] = rangeNow();
  return filtered().filter(({ properties: p }) => p._m >= a && p._m <= b);
}

// ---------------------------------------------------------------- alert rendering
function tooltipFor(p) {
  const what = `${TYPE_NAMES[p.alert_type]} · ${p.tier} · ${p.area_ha} ha · ${fmtDate(p.detected)}`;
  return h('div', {}, h('div', { class: 't1' }, p.name || p.place || p.alert_id), h('div', { class: 't2' }, what),
    h('div', { class: 't2' }, isRouted(p) ? p.status : statusKey(p)));
}
function onAlert(layer, f) {
  layer.bindTooltip(() => tooltipFor(f.properties), { direction: 'top', offset: [0, -6], opacity: 1 });
  layer.on('click', (e) => { L.DomEvent.stop(e); if (!drawing) app.openAlert(f.id); });
}

const renderAlerts = () => {
  if (!map) return;
  markerLayer.clearLayers();
  polyLayer.clearLayers();
  selLayer.clearLayers();
  const feats = visible().sort((a, b) => (a.properties.tier === 'high') - (b.properties.tier === 'high')
    || isRouted(a.properties) - isRouted(b.properties));
  const z = map.getZoom();
  // the marker canvas covers the whole map: once outlines are drawn it must let clicks through
  map.getPane('markers').style.pointerEvents = z < POLY_ZOOM ? '' : 'none';
  if (z < POLY_ZOOM) {
    for (const f of feats) {
      const p = f.properties;
      const c = COL[p.tier];
      const opt = { renderer: canvasR, bubblingMouseEvents: false, radius: p.tier === 'high' ? 5 : 4 };
      const routed = isRouted(p);
      const Shape = p.alert_type === 'forest' ? L.CircleMarker : SquareMarker;
      const m = routed
        ? new Shape([p.lat, p.lon], { ...opt, color: '#fff', weight: 1.5, fillColor: c, fillOpacity: 1 })
        : new Shape([p.lat, p.lon], { ...opt, radius: opt.radius - 0.5, color: c, weight: 2, fillColor: '#fff', fillOpacity: 1 });
      onAlert(m, f);
      markerLayer.addLayer(m);
    }
  } else {
    const b = map.getBounds().pad(0.3);
    for (const f of feats) {
      const [w, so, e, n] = f.properties._bbox;
      if (e < b.getWest() || w > b.getEast() || n < b.getSouth() || so > b.getNorth()) continue;
      const p = f.properties;
      const c = COL[p.tier];
      const routed = isRouted(p);
      let style;
      if (!routed) style = { color: c, weight: 2, dashArray: '5 3', fillColor: c, fillOpacity: 0.02 };
      else if (p.alert_type === 'forest') style = { color: c, weight: 1.5, fillColor: c, fillOpacity: 0.35 };
      else style = { color: c, weight: 1.5, fillColor: `url(#hatch-${p.tier})`, fillOpacity: 1 };
      const g = L.geoJSON(f, { renderer: svgR, style: () => style, bubblingMouseEvents: false });
      onAlert(g, f);
      polyLayer.addLayer(g);
    }
    ensureHatch();
  }
  const sel = S.selected && getFeature(S.selected);
  if (sel) {
    const p = sel.properties;
    if (z < POLY_ZOOM) selLayer.addLayer(L.circleMarker([p.lat, p.lon], { renderer: canvasR, radius: 10, color: COL.ink, weight: 2, fill: false, interactive: false }));
    else selLayer.addLayer(L.geoJSON(sel, { renderer: svgR, interactive: false, style: () => ({ color: COL.ink, weight: 3, fill: false }) }));
  }
  summary();
};
let rafPending = false;
const renderSoon = () => {
  if (rafPending) return;
  rafPending = true;
  requestAnimationFrame(() => { rafPending = false; renderAlerts(); });
};
/** Filters or layers changed: the map, the histogram and the fires follow. */
function refilter() {
  if (wantIct() && !D.ict) loadIct().then(refilter);
  renderSoon();
  renderHistogram();
  renderFires();
}

// ---------------------------------------------------------------- summary (numbers from the API)
/** False while a page covers the map: its size is 0, so its bounds are a point. */
function onScreen() {
  const z = map?.getSize();
  return Boolean(z && z.x > 0 && z.y > 0);
}
function showKeys() {
  const out = [];
  for (const [k, on] of Object.entries(S.show)) {
    if (!on) continue;
    out.push(`db:${k}`);
    if (k.startsWith('construction:') && isAdmin() && S.status['not routed']) out.push(`ict:${k}`);
  }
  return out;
}
let sumCtl = null;
/** The map's filters as API parameters (summary, export); null when nothing can show. */
function filterParams() {
  const show = showKeys();
  const statuses = Object.entries(S.status).filter(([, v]) => v).flatMap(([k]) => (k === 'not routed' ? ['not routed', 'none'] : [k]));
  if (!show.length || !statuses.length) return null;
  const b = map.getBounds();
  const [a, z] = rangeNow();
  return {
    layer: isAdmin() ? 'all' : 'db', show: show.join(','), cause: S.cause, pattern: S.pattern, status: statuses.join(','),
    date_from: mStart(a), date_to: mEnd(z),
    bbox: [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()].map((v) => v.toFixed(5)).join(','),
  };
}

const summary = debounce(async () => {
  const el = T.summary;
  if (!el) return;
  const q = filterParams();
  if (!q) { clear(el, '0 alerts'); return; }
  if (!onScreen()) return; // hidden behind a page: invalidate() asks again when the map is back
  sumCtl?.abort();
  sumCtl = new AbortController();
  try {
    const r = await api.get('/api/summary', q, { signal: sumCtl.signal });
    clear(el, h('b', {}, String(r.alerts)), ' in view · ', h('b', {}, `${r.area_ha} ha`),
      r.by_tier.high ? [' · ', h('b', {}, String(r.by_tier.high)), ' high'] : null);
  } catch (e) {
    if (e.name !== 'AbortError') clear(el, '–');
  }
}, 250);

// ---------------------------------------------------------------- context layers
async function renderFires() {
  if (!fireLayer) return;
  fireLayer.clearLayers();
  if (!S.fires) return;
  if (!D.fires) D.fires = (await busy('Loading fire hotspots', api.get('/api/fires'))).features;
  const [a, b] = rangeNow();
  const from = mStart(a), to = mEnd(b);
  for (const f of D.fires) {
    const p = f.properties;
    if (p.date > to || p.date < from) continue;
    const [lon, lat] = f.geometry.coordinates;
    const m = L.circleMarker([lat, lon], { renderer: fireR, radius: 2.4, color: '#fff', weight: 0.8, fillColor: COL.ink, fillOpacity: 0.8, bubblingMouseEvents: false });
    m.bindTooltip(() => h('div', {}, h('div', { class: 't1' }, `Fire hotspot · ${fmtDate(p.date)}`),
      h('div', { class: 't2' }, `${p.satellite} ${p.instrument} · confidence ${p.confidence} · ${p.daynight === 'N' ? 'night' : 'day'}`)), { direction: 'top', opacity: 1 });
    fireLayer.addLayer(m);
  }
}

async function zonesData() {
  if (!D.zones) D.zones = (await busy('Loading zones', api.get('/api/zones'))).features;
  return D.zones;
}
/** The office's own zone(s): one zone, or every zone of its type. */
async function myZones() {
  const role = api.getRole();
  if (role === 'admin') return [];
  const zid = api.getZone();
  return (await zonesData()).filter((z) => z.properties.zone_type === role && (!zid || z.id === zid));
}

async function renderZones() {
  zoneLayer.clearLayers();
  const zs = await zonesData();
  if (isAdmin() && S.zones !== 'none') {
    for (const f of zs.filter((z) => z.properties.zone_type === S.zones)) {
      const on = highlighted === f.id;
      const g = L.geoJSON(f, {
        pane: 'zones', bubblingMouseEvents: false,
        style: () => ({ color: on ? COL.brand : COL.muted, weight: on ? 3 : 1, fillColor: on ? COL.brand : COL.muted, fillOpacity: on ? 0.08 : 0.03 }),
      });
      const p = f.properties;
      g.bindPopup(() => h('div', { class: 'pop' }, h('h4', {}, p.name), h('div', { class: 'm' }, p.owner),
        h('div', {}, `${p.open_tickets} open ticket${p.open_tickets === 1 ? '' : 's'}`), h('div', { class: 'm mono' }, p.zone_id)));
      g.on('mouseover', () => g.setStyle({ weight: on ? 3 : 2 }));
      g.on('mouseout', () => g.setStyle({ weight: on ? 3 : 1 }));
      zoneLayer.addLayer(g);
    }
  }
  renderJurisdiction();
}

/** Office roles: their own area outlined, the rest of the map dimmed. */
async function renderJurisdiction() {
  maskLayer.clearLayers();
  const mine = await myZones();
  if (!mine.length) return;
  const holes = [];
  for (const f of mine) {
    const g = f.geometry;
    const polys = g.type === 'Polygon' ? [g.coordinates] : g.type === 'MultiPolygon' ? g.coordinates : [];
    for (const poly of polys) holes.push(poly[0].map(([x, y]) => [y, x]));
  }
  const world = [[30, 68], [30, 78], [37, 78], [37, 68]];
  maskLayer.addLayer(L.polygon([world, ...holes], { pane: 'mask', interactive: false, stroke: false, fillColor: COL.page, fillOpacity: dark() ? 0.55 : 0.62 }));
  for (const f of mine) maskLayer.addLayer(L.geoJSON(f, { pane: 'mask', interactive: false, style: () => ({ color: COL.brand, weight: 2, fill: false }) }));
}
async function fitMine() {
  const mine = await myZones();
  if (!mine.length || !map) return false;
  map.fitBounds(L.geoJSON({ type: 'FeatureCollection', features: mine }).getBounds(), { padding: [30, 30], maxZoom: 15 });
  return true;
}

export async function highlightZone(zoneId, zoneType) {
  highlighted = zoneId;
  S.zones = zoneType;
  syncControls();
  await renderZones();
  const f = D.zones.find((z) => z.id === zoneId);
  if (f) map.fitBounds(L.geoJSON(f).getBounds(), { padding: [30, 30] });
  persist();
}
export function zonesChanged() { D.zones = null; renderZones(); }

/** The viewer switched light / dark: redraw everything drawn with theme colours. */
export function themeChanged() {
  if (!map) return;
  readTheme();
  setBasemap(S.basemap);
  buildControls();
  renderAreas();
  renderZones();
  renderFires();
  renderSites();
  refilter();
}

async function renderAreas() {
  if (!D.areas) D.areas = (await busy('Loading outlines', api.get('/api/areas'))).features;
  const styles = {
    margalla_park: ['park', { color: COL.brand, weight: 2, dashArray: '6 4', fill: false }],
    ict: ['ictLine', { color: COL.faint, weight: 1.2, fill: false }],
  };
  for (const f of D.areas) {
    const st = styles[f.id];
    if (!st) continue;
    if (!areaLayers[f.id]) areaLayers[f.id] = L.geoJSON(f, { pane: 'areas', interactive: false, style: () => st[1] });
    const on = S[st[0]];
    if (on && !map.hasLayer(areaLayers[f.id])) areaLayers[f.id].addTo(map);
    if (!on && map.hasLayer(areaLayers[f.id])) map.removeLayer(areaLayers[f.id]);
  }
}

let bCtl = null;
const renderBuildings = debounce(async () => {
  buildingLayer.clearLayers();
  if (!S.buildings) { setHint('buildings', null); return; }
  if (map.getZoom() < BUILDING_ZOOM) { setHint('buildings', `zoom ${BUILDING_ZOOM}+`); return; }
  if (!onScreen()) return;
  const b = map.getBounds();
  bCtl?.abort();
  bCtl = new AbortController();
  try {
    const fc = await api.get('/api/buildings', { bbox: [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()].map((v) => v.toFixed(5)).join(',') }, { signal: bCtl.signal });
    setHint('buildings', `${fc.features.length} in view`);
    for (const f of fc.features) {
      const named = !!f.properties.name;
      const g = L.geoJSON(f, {
        pane: 'buildings', bubblingMouseEvents: false,
        style: () => ({ color: named ? COL.brand : COL.muted, weight: named ? 1.5 : 0.8, fillColor: named ? COL.brand : COL.muted, fillOpacity: 0.1 }),
      });
      g.bindTooltip(() => h('div', {}, h('div', { class: 't1' }, f.properties.name || f.id), h('div', { class: 't2' }, `${f.properties.area_m2} m² footprint`)), { direction: 'top', opacity: 1 });
      g.on('click', (e) => { L.DomEvent.stop(e); if (!drawing) app.openBuilding(f.id); });
      buildingLayer.addLayer(g);
    }
  } catch (e) {
    if (e.name !== 'AbortError') setHint('buildings', e.message);
  }
}, 300);

export async function loadSites() {
  D.sites = (await api.get('/api/sites')).features;
  renderSites();
}
function renderSites() {
  siteLayer.clearLayers();
  if (!S.sites) return;
  for (const f of D.sites) {
    const tip = () => h('div', {}, h('div', { class: 't1' }, f.properties.name), h('div', { class: 't2' }, f.properties.place || ''));
    let g;
    if (f.geometry.type === 'Point') {
      const [lon, lat] = f.geometry.coordinates;
      g = L.circleMarker([lat, lon], { pane: 'sel', radius: 5, color: COL.ink, weight: 2, fillColor: '#fff', fillOpacity: 1, bubblingMouseEvents: false });
    } else {
      g = L.geoJSON(f, { pane: 'sel', bubblingMouseEvents: false, style: () => ({ color: COL.ink, weight: 1.5, dashArray: '3 3', fillColor: COL.ink, fillOpacity: 0.04 }) });
    }
    g.bindTooltip(tip, { direction: 'top', opacity: 1 });
    g.on('click', (e) => { L.DomEvent.stop(e); if (!drawing) app.openSite(f.id); });
    siteLayer.addLayer(g);
  }
}

// ---------------------------------------------------------------- imagery
function sceneDates() {
  const cat = app.catalogue?.[S.img.area];
  if (!cat || S.img.sensor === 'off') return [];
  return cat[S.img.sensor === 'radar' ? 's1' : 's2'].dates;
}
/** The latest scene on or before the end of the timeline's range. */
function sceneFor() {
  const ds = sceneDates();
  if (!ds.length) return null;
  const end = mEnd(rangeNow()[1]);
  let pick = null;
  for (const d of ds) if (d <= end) pick = d;
  return pick;
}
const renderImagery = debounce(async () => {
  const st = states.img;
  const day = sceneFor();
  if (S.img.sensor === 'off' || !day) {
    if (imgLayer) { map.removeLayer(imgLayer); imgLayer = null; }
    if (st) clear(st, S.img.sensor === 'off' ? '' : 'no scene yet');
    return;
  }
  const sensor = S.img.sensor === 'radar' ? 's1' : 's2';
  const kind = S.img.sensor === 'radar' ? S.img.radar : S.img.optical;
  const seq = ++imgSeq;
  if (st) clear(st, `${fmtDate(day)}…`);
  try {
    const im = await api.image(`/api/imagery/${S.img.area}/${sensor}/${day}`, { kind });
    if (seq !== imgSeq) { URL.revokeObjectURL(im.src); return; }
    const old = imgLayer;
    imgLayer = L.imageOverlay(im.src, im.bounds, { pane: 'imagery', opacity: S.img.opacity, interactive: false }).addTo(map);
    if (old) { map.removeLayer(old); URL.revokeObjectURL(old._url); }
    if (st) clear(st, fmtDate(day));
  } catch (e) {
    if (seq === imgSeq && st) clear(st, e.message);
  }
}, 220);

/** Imagery arrows: move the range's end to the previous / next scene's month. */
function stepScene(dir) {
  const ds = sceneDates();
  if (!ds.length) return;
  const cur = sceneFor();
  let i = cur ? ds.indexOf(cur) + dir : (dir > 0 ? 0 : -1);
  i = Math.max(0, Math.min(ds.length - 1, i));
  const m = clampM(mIndex(ds[i]));
  const [a] = rangeNow();
  setRange([Math.min(a, m), m]);
}

// ---------------------------------------------------------------- side panel controls
const hints = {};
function setHint(key, text) {
  const el = hints[key];
  if (el) { el.textContent = text || ''; el.hidden = !text; }
}
const states = {};

function toggleRow(key, label, sw, on, onChange) {
  const input = h('input', { type: 'checkbox', checked: on, onchange: (e) => onChange(e.target.checked) });
  const hint = h('div', { class: 'sub', hidden: true });
  hints[key] = hint;
  return h('label', { class: `layer${on ? '' : ' off'}`, dataset: { key } }, input,
    h('span', { class: 'sw' }, sw), h('span', { class: 'name' }, label, hint), h('span', { class: 'chk', 'aria-hidden': 'true' }));
}

function segmented(options, value, onChange) {
  const el = h('div', { class: 'seg', role: 'group' });
  for (const [v, label] of options) {
    el.append(h('button', { class: v === value ? 'on' : '', 'aria-pressed': v === value ? 'true' : 'false', onclick: () => onChange(v) }, label));
  }
  return el;
}

function buildAlertLayers() {
  const root = document.getElementById('alert-layers');
  clear(root, LAYER_ROWS.map(([k, label]) => toggleRow(k, label, swatch(k), S.show[k], (on) => {
    S.show[k] = on;
    syncControls();
    refilter();
    persist();
  })));
  hints.construction = hints['construction:high'];
}

function buildFilters() {
  const root = document.getElementById('filters');
  const set = (k, v) => { S[k] = v; buildFilters(); refilter(); persist(); };
  const chips = STATUS_CHIPS.filter(([k]) => k !== 'not routed' || isAdmin());
  clear(root,
    h('div', { class: 'row' }, h('label', {}, 'Cause'), segmented([['', 'All'], ['fire', 'Fire'], ['no fire detected', 'No fire']], S.cause, (v) => set('cause', v))),
    h('div', { class: 'row' }, h('label', {}, 'Pattern'), segmented([['', 'All'], ['transient', 'Transient'], ['persistent', 'Persistent']], S.pattern, (v) => set('pattern', v))),
    h('div', { class: 'row top' }, h('label', {}, 'Status'), h('div', { class: 'chips', role: 'group', 'aria-label': 'Status' },
      chips.map(([k, l]) => h('button', {
        class: S.status[k] ? 'on' : '', 'aria-pressed': S.status[k] ? 'true' : 'false',
        onclick: () => { S.status = { ...S.status, [k]: !S.status[k] }; buildFilters(); refilter(); persist(); },
      }, l)))));
}

function buildContext() {
  const root = document.getElementById('context-layers');
  const flip = (k, fn) => (on) => { S[k] = on; syncControls(); fn(); persist(); };
  const zoneSel = isAdmin() ? h('select', { id: 'f-zones', onchange: (e) => { S.zones = e.target.value; highlighted = null; renderZones(); persist(); } },
    [['none', 'None'], ['police_area', 'Police areas'], ['forest_beat', 'Forest areas'], ['cda_control', 'CDA building control']]
      .map(([v, l]) => h('option', { value: v, selected: v === S.zones }, l))) : null;
  clear(root,
    toggleRow('fires', 'Fire hotspots', s('svg', { viewBox: '0 0 14 14' }, s('circle', { cx: 7, cy: 7, r: 2.6, fill: COL.ink })), S.fires, flip('fires', renderFires)),
    zoneSel ? h('div', { class: 'row' }, h('label', { for: 'f-zones' }, 'Zones'), zoneSel) : null,
    toggleRow('park', 'Margalla park', lineSwatch(COL.brand, '4 2'), S.park, flip('park', renderAreas)),
    toggleRow('ictLine', 'ICT boundary', lineSwatch(COL.faint, null, 1.2), S.ictLine, flip('ictLine', renderAreas)),
    toggleRow('buildings', 'Building footprints', s('svg', { viewBox: '0 0 14 14' }, s('rect', { x: 2, y: 3, width: 10, height: 8, fill: 'rgb(91 100 112 / 12%)', stroke: COL.muted, 'stroke-width': 1 })), S.buildings, flip('buildings', renderBuildings)),
    toggleRow('sites', 'Your sites', s('svg', { viewBox: '0 0 14 14' }, s('circle', { cx: 7, cy: 7, r: 4.5, fill: '#fff', stroke: COL.ink, 'stroke-width': 2 })), S.sites, flip('sites', renderSites)),
    isAdmin() ? toggleRow('hansen', 'Hansen forest loss', s('svg', { viewBox: '0 0 14 14' }, s('rect', { x: 1.5, y: 1.5, width: 5.5, height: 11, fill: HANSEN.recent }), s('rect', { x: 7, y: 1.5, width: 5.5, height: 11, fill: HANSEN.older })), S.hansen, flip('hansen', renderHansen)) : null);
  if (S.buildings) renderBuildings();
  renderHansen();
}

// Hansen Global Forest Change loss (validation reference, admin only): dark since 2022, light earlier
const HANSEN = { recent: 'rgb(37 74 196)', older: 'rgb(143 168 232)' };
let hansenImg = null, hansenSeq = 0;
async function renderHansen() {
  const seq = ++hansenSeq;
  if (hansenLayer) { map.removeLayer(hansenLayer); hansenLayer = null; }
  if (!S.hansen || !isAdmin()) return;
  try {
    hansenImg ||= await busy('Loading Hansen forest loss', api.image('/api/hansen/ict'));
    if (seq !== hansenSeq || !S.hansen || !isAdmin()) return;
    hansenMeta = hansenImg.meta;
    hansenLayer = L.imageOverlay(hansenImg.src, hansenImg.bounds, { pane: 'imagery', interactive: false, className: 'hansen' }).addTo(map);
    const y = hansenMeta?.years;
    setHint('hansen', y ? `Reference, ${y[0]}–${y[1]}` : null);
  } catch (e) { setHint('hansen', e.message); }
}

function buildImagery() {
  const root = document.getElementById('imagery');
  const set = (fn) => { fn(); buildImagery(); renderImagery(); persist(); };
  const kinds = S.img.sensor === 'radar'
    ? segmented([['VV', 'VV'], ['VH', 'VH']], S.img.radar, (v) => set(() => { S.img.radar = v; }))
    : segmented([['false_colour', 'False colour'], ['ndvi', 'NDVI']], S.img.optical, (v) => set(() => { S.img.optical = v; }));
  const st = h('div', { class: 'imgstate' });
  states.img = st;
  clear(root,
    h('div', { class: 'row' }, h('label', {}, 'Sensor'), segmented([['off', 'Off'], ['radar', 'Radar'], ['optical', 'Optical']], S.img.sensor, (v) => set(() => { S.img.sensor = v; }))),
    S.img.sensor === 'off' ? null : [
      h('div', { class: 'row' }, h('label', {}, 'Band'), kinds),
      h('div', { class: 'row' }, h('label', { for: 'f-area' }, 'Area'),
        h('select', { id: 'f-area', onchange: (e) => set(() => { S.img.area = e.target.value; }) },
          Object.entries(AREA_NAMES).map(([v, l]) => h('option', { value: v, selected: v === S.img.area }, l)))),
      h('div', { class: 'row' }, h('label', {}, 'Scene'),
        h('button', { class: 'step', title: 'Previous scene', 'aria-label': 'Previous scene', onclick: () => stepScene(-1) }, '‹'),
        h('div', { style: { flex: 1, minWidth: 0, textAlign: 'center' } }, st),
        h('button', { class: 'step', title: 'Next scene', 'aria-label': 'Next scene', onclick: () => stepScene(1) }, '›')),
      h('div', { class: 'row' }, h('label', { for: 'f-op' }, 'Opacity'),
        h('input', { id: 'f-op', type: 'range', min: 0, max: 1, step: 0.05, value: S.img.opacity, style: { flex: 1 },
          oninput: (e) => { S.img.opacity = Number(e.target.value); imgLayer?.setOpacity(S.img.opacity); persist(); } })),
    ],
    h('div', { class: 'acts' }, h('button', { class: 'btn small', onclick: () => app.openCompare() }, 'Compare two dates')));
}

function syncControls() {
  for (const el of document.querySelectorAll('#alert-layers .layer, #context-layers .layer')) {
    const k = el.dataset.key;
    const on = k.includes(':') ? !!S.show[k] : !!S[k];
    el.classList.toggle('off', !on);
    el.querySelector('input').checked = on;
  }
  const z = document.getElementById('f-zones');
  if (z) z.value = S.zones;
  renderQuick();
}

// ---------------------------------------------------------------- timeline: a month range with two handles
function setRange(r, { quiet = false } = {}) {
  let [a, b] = r.map(clampM);
  if (a > b) [a, b] = [b, a];
  S.range = a === 0 && b === T.n - 1 ? null : [a, b];
  placeHandles();
  if (quiet) return;
  renderSoon();
  renderFires();
  renderImagery();
}
function placeHandles() {
  if (!T.track) return;
  const [a, b] = rangeNow();
  const pa = (a / T.n) * 100, pb = ((b + 1) / T.n) * 100;
  T.ha.style.left = `${pa}%`;
  T.hb.style.left = `${pb}%`;
  T.sel.style.left = `${pa}%`;
  T.sel.style.width = `${pb - pa}%`;
  T.ha.setAttribute('aria-valuenow', a);
  T.ha.setAttribute('aria-valuetext', mLabel(a));
  T.hb.setAttribute('aria-valuenow', b);
  T.hb.setAttribute('aria-valuetext', mLabel(b));
  clear(T.label, a === b ? mLabel(a) : `${mLabel(a)} – ${mLabel(b)}`);
  for (const [k, btn] of Object.entries(T.presets)) btn.classList.toggle('on', presetOf() === k);
  for (const [i, bar] of T.bars.entries()) bar.classList.toggle('in', i >= a && i <= b);
}
const PRESETS = { '3': 3, '12': 12, all: null };
function presetOf() {
  const [a, b] = rangeNow();
  if (!S.range) return 'all';
  if (b !== T.n - 1) return null;
  return Object.keys(PRESETS).find((k) => PRESETS[k] === b - a + 1) || null;
}

function renderHistogram() {
  if (!T.hist) return;
  const counts = new Array(T.n).fill(0);
  for (const f of filtered()) counts[f.properties._m] += 1;
  const max = Math.max(1, ...counts);
  const H = 26;
  T.bars = counts.map((c, i) => {
    const hgt = c ? Math.max(2, Math.round((c / max) * H)) : 0;
    return s('rect', { class: 'bar', x: i + 0.12, width: 0.76, y: H - hgt, height: hgt }, s('title', {}, `${mLabel(i)}: ${c} alert${c === 1 ? '' : 's'}`));
  });
  clear(T.hist, ...T.bars);
  T.hist.setAttribute('viewBox', `0 0 ${T.n} ${H}`);
  placeHandles();
}

function renderTicks() {
  if (!T.ticks) return;
  const w = T.track.clientWidth || 600;
  const per = w / T.n;
  const step = [1, 2, 3, 6, 12].find((k) => per * k >= 30) || 12;
  const out = [];
  for (let i = 0; i < T.n; i++) {
    const [y, m] = mYM(i);
    const left = `${((i + 0.5) / T.n) * 100}%`;
    if (m === 1) out.push(h('span', { class: 'yr', style: { left } }, String(y)));
    else if ((m - 1) % step === 0 && step < 12) out.push(h('span', { style: { left } }, MONTHS[m - 1]));
    else out.push(h('i', { style: { left } }));
  }
  clear(T.ticks, out);
}

function buildTimeline() {
  const root = document.getElementById('timeline');
  const f = app.freshness || {};
  const latest = [f.latest_radar_scene, f.latest_optical_scene, ...D.db.map((x) => String(x.properties.detected))].filter(Boolean).sort().pop();
  const first = [app.catalogue?.park?.s1?.dates?.[0], '2022-06-01'].filter(Boolean).sort()[0];
  T.y0 = Number(first.slice(0, 4));
  T.m0 = Number(first.slice(5, 7));
  T.n = mIndex(latest || first) + 1;
  for (const x of [...D.db, ...(D.ict || [])]) x.properties._m = clampM(mIndex(String(x.properties.detected)));

  T.label = h('div', { class: 'tl-range' });
  T.summary = h('div', { class: 'summary' });
  T.presets = {};
  const presets = h('div', { class: 'seg tl-presets' }, Object.entries({ '3': '3 mo', '12': '12 mo', all: 'All' }).map(([k, l]) => {
    T.presets[k] = h('button', { onclick: () => { stopPlay(); const n = PRESETS[k]; setRange(n ? [T.n - n, T.n - 1] : [0, T.n - 1]); } }, l);
    return T.presets[k];
  }));
  const playIcon = () => s('svg', { viewBox: '0 0 12 12' }, s('path', { d: T.timer ? 'M2 1h3v10H2zM7 1h3v10H7z' : 'M2 1l9 5-9 5z' }));
  T.play = h('button', { class: 'play', title: 'Play', 'aria-label': 'Play through time' });
  T.play.onclick = () => {
    if (T.timer) { stopPlay(); return; }
    let [a, b] = rangeNow();
    if (!S.range || b >= T.n - 1) { const w = S.range ? b - a : 2; a = 0; b = w; }
    setRange([a, b]);
    T.timer = setInterval(() => {
      const [x, y] = rangeNow();
      if (y >= T.n - 1) { stopPlay(); return; }
      setRange([x + 1, y + 1]);
    }, S.img.sensor === 'off' ? 600 : 1000);
    clear(T.play, playIcon());
  };
  T.playIcon = playIcon;
  clear(T.play, playIcon());

  T.hist = s('svg', { class: 'tl-hist', preserveAspectRatio: 'none', 'aria-hidden': 'true' });
  T.sel = h('div', { class: 'tl-sel' });
  const handle = (which) => h('div', {
    class: `tl-handle ${which}`, role: 'slider', tabindex: 0, 'aria-valuemin': 0, 'aria-valuemax': T.n - 1,
    'aria-label': which === 'a' ? 'First month' : 'Last month',
  });
  T.ha = handle('a');
  T.hb = handle('b');
  T.ticks = h('div', { class: 'tl-ticks', 'aria-hidden': 'true' });
  T.track = h('div', { class: 'tl-track' }, T.hist, T.sel, T.ha, T.hb);
  T.bars = [];

  // dragging: a handle moves its end, the shaded range moves both, a click elsewhere moves the nearer end
  const binAt = (clientX, edge) => {
    const r = T.track.getBoundingClientRect();
    const x = ((clientX - r.left) / r.width) * T.n;
    return clampM(edge === 'b' ? Math.ceil(x) - 1 : Math.floor(x));
  };
  let drag = null;
  T.track.addEventListener('pointerdown', (e) => {
    stopPlay();
    const [a, b] = rangeNow();
    if (e.target === T.ha) drag = { kind: 'a' };
    else if (e.target === T.hb) drag = { kind: 'b' };
    else if (e.target === T.sel && S.range) drag = { kind: 'move', start: binAt(e.clientX), a, b };
    else {
      const m = binAt(e.clientX);
      drag = { kind: Math.abs(m - a) <= Math.abs(m - b) ? 'a' : 'b' };
      setRange(drag.kind === 'a' ? [m, b] : [a, m]);
    }
    T.track.setPointerCapture(e.pointerId);
    T.track.classList.add('dragging');
    e.preventDefault();
  });
  T.track.addEventListener('pointermove', (e) => {
    if (!drag) return;
    const [a, b] = rangeNow();
    if (drag.kind === 'a') setRange([Math.min(binAt(e.clientX, 'a'), b), b]);
    else if (drag.kind === 'b') setRange([a, Math.max(binAt(e.clientX, 'b'), a)]);
    else {
      const d = Math.max(-drag.a, Math.min(T.n - 1 - drag.b, binAt(e.clientX) - drag.start));
      setRange([drag.a + d, drag.b + d]);
    }
  });
  const end = () => { drag = null; T.track.classList.remove('dragging'); };
  T.track.addEventListener('pointerup', end);
  T.track.addEventListener('pointercancel', end);
  for (const [el, which] of [[T.ha, 'a'], [T.hb, 'b']]) {
    el.addEventListener('keydown', (e) => {
      const step = { ArrowLeft: -1, ArrowDown: -1, ArrowRight: 1, ArrowUp: 1, PageDown: -12, PageUp: 12 }[e.key];
      const [a, b] = rangeNow();
      let v = which === 'a' ? a : b;
      if (step) v += step;
      else if (e.key === 'Home') v = which === 'a' ? 0 : a;
      else if (e.key === 'End') v = which === 'a' ? b : T.n - 1;
      else return;
      e.preventDefault();
      stopPlay();
      setRange(which === 'a' ? [Math.min(clampM(v), b), b] : [a, Math.max(clampM(v), a)]);
    });
  }

  clear(root,
    h('div', { class: 'tl-left' }, T.play, presets),
    h('div', { class: 'tl-mid' }, T.track, T.ticks),
    h('div', { class: 'tl-right' }, T.label, T.summary));
  new ResizeObserver(() => renderTicks()).observe(T.track);
  renderHistogram();
  renderTicks();
  setRange(rangeNow(), { quiet: true });
}
function stopPlay() {
  if (!T.timer) return;
  clearInterval(T.timer);
  T.timer = null;
  clear(T.play, T.playIcon());
}

// ---------------------------------------------------------------- legend
function buildLegend() {
  const tools = document.querySelector('.map-tools');
  const sq = (fill, stroke, w = 1.5) => s('svg', { viewBox: '0 0 14 14' }, s('rect', { x: 2, y: 2, width: 10, height: 10, fill, stroke, 'stroke-width': w }));
  const dot = (fill, stroke = '#fff', r = 5.5) => s('svg', { viewBox: '0 0 14 14' }, s('circle', { cx: 7, cy: 7, r, fill, stroke, 'stroke-width': 1.5 }));
  const hatch = s('svg', { viewBox: '0 0 14 14' },
    s('defs', {}, s('pattern', { id: 'lg-hatch', width: 4, height: 4, patternUnits: 'userSpaceOnUse', patternTransform: 'rotate(45)' },
      s('line', { x1: 0, y1: 0, x2: 0, y2: 4, stroke: COL.muted, 'stroke-width': 1.6 }))),
    s('rect', { x: 1.5, y: 1.5, width: 11, height: 11, fill: 'url(#lg-hatch)', stroke: COL.muted, 'stroke-width': 1.2 }));
  const row = (sw, label) => h('div', { class: 'lg-row' }, h('span', { class: 'sw' }, sw), label);
  const pop = h('div', { class: 'legend', hidden: true, role: 'dialog', 'aria-label': 'Legend' });
  const draw = () => clear(pop,
    h('div', { class: 'lg-h' }, 'Alerts'),
    row(dot(COL.high), 'High'), row(dot(COL.medium), 'Medium'),
    row(dot(COL.muted), 'Forest loss'), row(sq(COL.muted, '#fff'), 'Construction'),
    row(sq(COL.muted, '#fff'), 'Routed to an office'), row(sq('#fff', COL.muted, 2), 'Not routed'),
    row(hatch, `Outline, zoom ${POLY_ZOOM}+`),
    h('div', { class: 'lg-h' }, 'Map'),
    isAdmin() ? row(lineSwatch(COL.muted, null, 1), 'Zone') : row(lineSwatch(COL.brand, null, 2), 'Your area'),
    row(lineSwatch(COL.brand, '4 2'), 'Margalla park'),
    row(lineSwatch(COL.faint, null, 1.2), 'ICT boundary'),
    row(dot(COL.ink, '#fff', 2.6), 'Fire hotspot'),
    row(s('svg', { viewBox: '0 0 14 14' }, s('rect', { x: 2, y: 3, width: 10, height: 8, fill: 'rgb(91 100 112 / 12%)', stroke: COL.muted, 'stroke-width': 1 })), 'Building footprint'),
    row(dot('#fff', COL.ink, 4.5), 'Your site'),
    S.hansen && isAdmin() ? [
      row(s('svg', { viewBox: '0 0 14 14' }, s('rect', { x: 2, y: 2, width: 10, height: 10, fill: HANSEN.recent })), `Hansen loss ${hansenMeta?.recent_from || 2022}+`),
      row(s('svg', { viewBox: '0 0 14 14' }, s('rect', { x: 2, y: 2, width: 10, height: 10, fill: HANSEN.older })), `Hansen loss before ${hansenMeta?.recent_from || 2022}`)] : null);
  const btn = h('button', { class: 'tool lg-btn', title: 'Legend', 'aria-label': 'Legend', 'aria-expanded': 'false' },
    s('svg', { viewBox: '0 0 24 24' }, s('path', { d: 'M9 6h11M9 12h11M9 18h11' }), s('circle', { cx: 4.5, cy: 6, r: 1.4, fill: 'currentColor' }),
      s('circle', { cx: 4.5, cy: 12, r: 1.4, fill: 'currentColor' }), s('circle', { cx: 4.5, cy: 18, r: 1.4, fill: 'currentColor' })));
  const toggle = (on) => {
    if (on) draw();
    pop.hidden = !on;
    btn.classList.toggle('on', on);
    btn.setAttribute('aria-expanded', on ? 'true' : 'false');
  };
  btn.onclick = () => toggle(pop.hidden);
  document.addEventListener('click', (e) => { if (!pop.hidden && !e.target.closest('.legend:not(.export), .lg-btn')) toggle(false); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !pop.hidden) toggle(false); });
  tools.insertBefore(btn, document.getElementById('maximize'));
  document.querySelector('.map-wrap').append(pop);
}

// ---------------------------------------------------------------- download the alerts in view
function buildExport() {
  const tools = document.querySelector('.map-tools');
  const pop = h('div', { class: 'legend export', hidden: true, role: 'menu', 'aria-label': 'Download alerts in view' });
  const btn = h('button', { class: 'tool exp-btn', title: 'Download alerts in view', 'aria-label': 'Download alerts in view', 'aria-expanded': 'false' }, icon('download'));
  const toggle = (on) => {
    if (on) {
      const q = filterParams();
      clear(pop, h('div', { class: 'lg-h' }, 'Alerts in view'),
        q ? [['csv', 'CSV (table)'], ['geojson', 'GeoJSON'], ['kml', 'KML (Google Earth)']].map(([f, l]) => h('a', {
          class: 'lg-row', role: 'menuitem', href: api.href('/api/alerts/export', { ...q, fmt: f }), download: '', onclick: () => toggle(false),
        }, l)) : h('div', { class: 'muted' }, 'No layer is on'));
    }
    pop.hidden = !on;
    btn.classList.toggle('on', on);
    btn.setAttribute('aria-expanded', on ? 'true' : 'false');
  };
  btn.onclick = () => toggle(pop.hidden);
  document.addEventListener('click', (e) => { if (!pop.hidden && !e.target.closest('.export, .exp-btn')) toggle(false); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !pop.hidden) toggle(false); });
  tools.insertBefore(btn, document.querySelector('.lg-btn'));
  document.querySelector('.map-wrap').append(pop);
}

/** The alerts before and after this one in the map's current filter, in detection order. */
export function neighbours(id) {
  const list = visible().slice().sort((a, b) => String(a.properties.detected).localeCompare(String(b.properties.detected)) || String(a.id).localeCompare(String(b.id)));
  const i = list.findIndex((f) => f.id === id);
  if (i < 0) return { prev: null, next: null, index: null, total: list.length };
  return { prev: list[i - 1]?.id || null, next: list[i + 1]?.id || null, index: i + 1, total: list.length };
}

// ---------------------------------------------------------------- search, places, basemaps, full map
function buildSearch() {
  const input = document.getElementById('search');
  const box = document.getElementById('search-results');
  let ctl = null;
  const act = (r) => {
    box.hidden = true;
    if (r.kind === 'alert') app.openAlert(r.id);
    else if (r.kind === 'ticket') app.openTicket(r.id);
    else if (r.kind === 'building') app.openBuilding(r.id);
    else if (r.kind === 'site') app.openSite(r.id);
    else {
      app.showScreen('map');
      // the popup waits for the flight: its auto-pan would cut the flight short (and the outlines with it)
      if (r.kind === 'point') map.once('moveend', () => placePopup(L.latLng(r.lat, r.lon)));
      map.flyTo([r.lat, r.lon], r.kind === 'point' ? 17 : 15);
    }
  };
  const run = debounce(async () => {
    const q = input.value.trim();
    if (q.length < 2) { box.hidden = true; return; }
    ctl?.abort();
    ctl = new AbortController();
    try {
      const r = await api.get('/api/search', { q }, { signal: ctl.signal });
      const items = r.results.slice(0, 30);
      clear(box, items.length ? items.map((x) => h('button', { onclick: () => act(x) },
        h('span', { class: 'k' }, x.kind),
        h('span', {}, x.name ? [x.name, x.id ? h('span', { class: 'muted' }, ` ${x.id}`) : null] : (x.id || `${x.lat}, ${x.lon}`))))
        : h('div', { class: 'empty' }, 'Nothing found'));
      box.hidden = false;
      box._items = items;
    } catch (e) {
      if (e.name !== 'AbortError') { clear(box, h('div', { class: 'empty' }, e.message)); box.hidden = false; }
    }
  }, 250);
  input.addEventListener('input', run);
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && box._items?.length) act(box._items[0]);
    if (e.key === 'Escape') { box.hidden = true; input.blur(); }
  });
  document.addEventListener('click', (e) => { if (!e.target.closest('.search')) box.hidden = true; });
}

function buildPlaces() {
  const root = document.getElementById('places');
  const boxes = app.meta?.place_buttons || {};
  const fit = (k) => { const [w, so, e, n] = boxes[k]; map.fitBounds([[so, w], [n, e]], { padding: [20, 20] }); };
  clear(root,
    isAdmin() ? null : h('button', { onclick: fitMine }, 'Your area'),
    boxes.margalla ? h('button', { onclick: () => fit('margalla') }, 'Margalla') : null,
    boxes.ict ? h('button', { onclick: () => fit('ict') }, 'All ICT') : null);
}

const OSM_ATTR = '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors';
// Light: Stadia Maps "Alidade Smooth" (Latin labels; free for non-commercial use; no key on localhost,
// a free domain registration when hosted). Streets: OpenStreetMap's own tiles (local-script labels).
// Satellite: EOX Sentinel-2 cloudless 2024 (CC BY-NC-SA 4.0), 10 m, so it blurs past zoom 15.
const BASEMAPS = {
  light: () => L.tileLayer(`https://tiles.stadiamaps.com/tiles/${dark() ? 'alidade_smooth_dark' : 'alidade_smooth'}/{z}/{x}/{y}{r}.png`, {
    maxZoom: 20, attribution: `© <a href="https://stadiamaps.com/">Stadia Maps</a> © <a href="https://openmaptiles.org/">OpenMapTiles</a> ${OSM_ATTR}` }),
  streets: () => L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19, attribution: OSM_ATTR }),
  satellite: () => L.tileLayer('https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-2024_3857/default/g/{z}/{y}/{x}.jpg', {
    maxZoom: 19, maxNativeZoom: 15,
    attribution: '<a href="https://s2maps.eu">Sentinel-2 cloudless 2024</a> by EOX IT Services GmbH (contains modified Copernicus Sentinel data 2024)' }),
};
let baseLayer = null;
function setBasemap(k) {
  S.basemap = BASEMAPS[k] ? k : 'light';
  if (baseLayer) map.removeLayer(baseLayer);
  baseLayer = BASEMAPS[S.basemap]().addTo(map);
  const root = document.getElementById('basemaps');
  clear(root, [['light', 'Light'], ['streets', 'Streets'], ['satellite', 'Satellite']].map(([v, l]) =>
    h('button', { class: v === S.basemap ? 'on' : '', onclick: () => { setBasemap(v); persist(); } }, l)));
}

let quick;
function renderQuick() {
  if (!quick) return;
  clear(quick, h('button', { class: 'btn', onclick: () => setMax(false) }, 'Exit full map'),
    h('div', { class: 'seg' }, LAYER_ROWS.map(([k, label]) => h('button', {
      class: S.show[k] ? 'on' : '', title: label,
      onclick: () => { S.show[k] = !S.show[k]; syncControls(); refilter(); persist(); },
    }, swatch(k), label.replace('Forest loss, ', 'Forest ').replace('Construction, ', 'Constr. ')))));
}
export function setMax(on) {
  document.body.classList.toggle('max', on);
  setTimeout(() => map.invalidateSize(), 30);
}

function placePopup(latlng) {
  const pop = L.popup({ maxWidth: 280 }).setLatLng(latlng).setContent(h('div', { class: 'pop' }, h('div', { class: 'm' }, '…'))).openOn(map);
  api.get('/api/places/describe', { lat: latlng.lat.toFixed(6), lon: latlng.lng.toFixed(6) }).then((p) => {
    const coords = `${latlng.lat.toFixed(5)}, ${latlng.lng.toFixed(5)}`;
    const body = h('div', { class: 'pop' }, h('h4', {}, p.label || 'No named place nearby'),
      h('div', { class: 'm loc' }, h('span', { class: 'mono' }, coords), iconBtn('copy', 'Copy coordinates', (e) => copyText(coords, e.currentTarget)),
        iconLink('route', 'Directions (Google Maps)', directionsUrl(latlng.lat.toFixed(6), latlng.lng.toFixed(6)), { target: '_blank', rel: 'noopener' })));
    const acts = h('div', { class: 'acts' });
    const saveBtn = h('button', { class: 'btn small', onclick: () => {
      const name = h('input', { placeholder: 'Name', maxlength: 60 });
      const err = h('div', { class: 'err', hidden: true });
      const go = async () => {
        try {
          const site = await api.send('POST', '/api/sites', { name: name.value, geometry: { type: 'Point', coordinates: [Number(latlng.lng.toFixed(6)), Number(latlng.lat.toFixed(6))] } });
          map.closePopup(pop);
          await loadSites();
          app.openSite(site.id);
        } catch (e) { err.textContent = e.message; err.hidden = false; }
      };
      name.addEventListener('keydown', (e) => { if (e.key === 'Enter') go(); });
      clear(acts, h('button', { class: 'btn small primary', onclick: go }, 'Save'), h('button', { class: 'btn small', onclick: () => map.closePopup(pop) }, 'Cancel'));
      body.insertBefore(name, acts);
      body.append(err);
      name.focus();
    } }, 'Save as a site');
    acts.append(saveBtn);
    body.append(acts);
    pop.setContent(body);
  }).catch((e) => pop.setContent(h('div', { class: 'pop' }, e.message)));
}

async function onMapClick(e) {
  if (drawing) return;
  if (map.getZoom() >= BUILDING_ZOOM) {
    try {
      const b = await api.get('/api/buildings/at', { lat: e.latlng.lat.toFixed(6), lon: e.latlng.lng.toFixed(6) });
      if (b) { app.openBuilding(b.id); return; }
    } catch { /* no footprint data: fall through to the place popup */ }
  }
  placePopup(e.latlng);
}

// ---------------------------------------------------------------- drawing a zone (admin)
/** Click corners on the map; resolves to a GeoJSON polygon, or null if cancelled. */
export function drawPolygon() {
  if (drawing) drawing.finish(null);
  return new Promise((resolve) => {
    const pts = [];
    const line = L.polyline([], { pane: 'sel', color: COL.brand, weight: 2, interactive: false }).addTo(map);
    const ghost = L.polyline([], { pane: 'sel', color: COL.brand, weight: 1.5, dashArray: '4 4', interactive: false }).addTo(map);
    const dots = L.layerGroup().addTo(map);
    const count = h('span', { class: 'mono' });
    const done = h('button', { class: 'btn small primary', disabled: true, onclick: () => close() }, 'Finish');
    const bar = h('div', { class: 'drawbar' }, count,
      h('button', { class: 'btn small', onclick: () => { pts.pop(); redraw(); } }, 'Undo'), done,
      h('button', { class: 'btn small', onclick: () => finish(null) }, 'Cancel'));
    document.querySelector('.map-wrap').append(bar);
    map.getContainer().classList.add('drawing');
    map.doubleClickZoom.disable();
    const redraw = (hover) => {
      line.setLatLngs(pts);
      ghost.setLatLngs(pts.length && hover ? [pts[pts.length - 1], hover, pts[0]] : []);
      dots.clearLayers();
      for (const p of pts) dots.addLayer(L.circleMarker(p, { pane: 'sel', radius: 3.5, color: COL.brand, weight: 2, fillColor: '#fff', fillOpacity: 1, interactive: false }));
      count.textContent = `${pts.length} corner${pts.length === 1 ? '' : 's'}`;
      done.disabled = pts.length < 3;
    };
    const onClick = (e) => { pts.push(e.latlng); redraw(); };
    const onMove = (e) => redraw(e.latlng);
    const onDbl = () => { if (pts.length >= 3) close(); };
    const onKey = (e) => {
      if (e.key === 'Escape') finish(null);
      else if (e.key === 'Enter' && pts.length >= 3) close();
      else if (e.key === 'Backspace' && !e.target.closest?.('input, textarea')) { pts.pop(); redraw(); }
    };
    const close = () => {
      const ring = pts.map((p) => [Number(p.lng.toFixed(6)), Number(p.lat.toFixed(6))]);
      finish({ type: 'Polygon', coordinates: [[...ring, ring[0]]] });
    };
    const finish = (geom) => {
      map.off('click', onClick);
      map.off('mousemove', onMove);
      map.off('dblclick', onDbl);
      document.removeEventListener('keydown', onKey, true);
      for (const l of [line, ghost, dots]) map.removeLayer(l);
      bar.remove();
      map.getContainer().classList.remove('drawing');
      map.doubleClickZoom.enable();
      drawing = null;
      resolve(geom);
    };
    map.on('click', onClick);
    map.on('mousemove', onMove);
    map.on('dblclick', onDbl);
    document.addEventListener('keydown', onKey, true);
    drawing = { finish };
    redraw();
  });
}

// ---------------------------------------------------------------- public
export async function initMap() {
  readTheme();
  map = L.map('map', { zoomControl: false, preferCanvas: false, minZoom: 9, maxZoom: 19, worldCopyJump: false }).setView([33.69, 73.05], 11);
  L.control.zoom({ position: 'topright' }).addTo(map);
  const panes = { imagery: 350, labels: 390, mask: 400, zones: 402, areas: 405, buildings: 408, alerts: 420, fires: 425, markers: 430, sel: 440 };
  for (const [name, z] of Object.entries(panes)) map.createPane(name).style.zIndex = z;
  for (const p of ['labels', 'imagery', 'mask']) map.getPane(p).style.pointerEvents = 'none';
  svgR = L.svg({ pane: 'alerts', padding: 0.3 });
  fireR = L.svg({ pane: 'fires', padding: 0.3 });        // SVG: its root lets clicks through to the outlines
  canvasR = L.canvas({ pane: 'markers', padding: 0.3, tolerance: 4 });
  maskLayer = L.layerGroup().addTo(map);
  markerLayer = L.layerGroup().addTo(map);
  polyLayer = L.layerGroup().addTo(map);
  selLayer = L.layerGroup().addTo(map);
  fireLayer = L.layerGroup().addTo(map);
  zoneLayer = L.layerGroup().addTo(map);
  buildingLayer = L.layerGroup().addTo(map);
  siteLayer = L.layerGroup().addTo(map);
  setBasemap(S.basemap);

  quick = h('div', { class: 'quick' });
  document.querySelector('.map-wrap').append(quick);
  document.getElementById('maximize').onclick = () => setMax(!document.body.classList.contains('max'));
  const side = document.getElementById('side');
  const sideBtn = h('button', { class: 'tool side-toggle', title: 'Layers and filters', 'aria-label': 'Layers and filters', onclick: () => side.classList.toggle('open') },
    s('svg', { viewBox: '0 0 24 24' }, s('path', { d: 'M4 6h16M4 12h16M4 18h16' })));
  document.querySelector('.map-tools').prepend(sideBtn);

  await busy('Loading alerts', loadDb);
  buildTimeline();
  buildControls();
  buildSearch();
  buildLegend();
  buildExport();
  renderAreas();
  loadSites();
  if (!(await fitMine())) {
    const ict = app.meta?.place_buttons?.ict;
    if (ict) map.fitBounds([[ict[1], ict[0]], [ict[3], ict[2]]], { padding: [10, 10] });
  }
  refilter();

  map.on('zoomend moveend', () => { renderSoon(); renderBuildings(); });
  map.on('click', onMapClick);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && document.body.classList.contains('max') && document.getElementById('panel').hidden) setMax(false);
  });
  renderImagery();
}
function buildControls() {
  buildAlertLayers();
  buildFilters();
  buildContext();
  buildImagery();
  buildPlaces();
  renderQuick();
  renderZones();
}

/** The demo role or office changed: reload what it may see and show its area. */
export async function roleChanged() {
  if (!map) return;
  D.ict = null;
  D.ictLoading = null;
  S.selected = null;
  S.show = S.shows[showKind()];
  await busy(isAdmin() ? 'Loading the admin view' : 'Loading this office\'s area', async () => {
    await loadDb();
    buildControls();
    await renderZones();
    if (!(await fitMine())) {
      const ict = app.meta?.place_buttons?.ict;
      if (ict) map.fitBounds([[ict[1], ict[0]], [ict[3], ict[2]]], { padding: [10, 10] });
    }
    refilter();
    if (wantIct()) await loadIct();
  });
}

export function invalidate() {
  setTimeout(() => { if (!map) return; map.invalidateSize(); summary(); renderBuildings(); }, 30);
}

/** Select an alert and bring it into view (turns its layer, status and month on if they were off). */
export async function focusAlert(id, { fly = true } = {}) {
  if (id.startsWith('ict:')) await loadIct();
  const f = getFeature(id);
  if (!f) return null;
  const p = f.properties;
  let changed = false;
  if (!S.show[p._key]) { S.show[p._key] = true; changed = true; }
  if (S.status[statusKey(p)] === false) { S.status = { ...S.status, [statusKey(p)]: true }; changed = true; }
  if (changed) { buildAlertLayers(); buildFilters(); syncControls(); persist(); renderHistogram(); }
  const [a, b] = rangeNow();
  if (p._m < a || p._m > b) setRange([Math.min(a, p._m), Math.max(b, p._m)]);
  S.selected = id;
  if (fly) {
    const [w, so, e, n] = p._bbox;
    const panelW = window.innerWidth > 760 ? 400 : 0;
    map.fitBounds([[so, w], [n, e]], { paddingTopLeft: [40, 40], paddingBottomRight: [panelW + 40, 130], maxZoom: 16 });
  }
  renderSoon();
  return f;
}
export function clearSelection() { S.selected = null; renderSoon(); }
export async function refreshAlerts() { D.ict = null; D.ictLoading = null; await busy('Updating alerts', loadDb); refilter(); }
export function flyTo(lat, lon, zoom = 17) { map.flyTo([lat, lon], zoom); }
export function fitGeometry(geom) {
  const b = L.geoJSON(geom).getBounds();
  const panelW = window.innerWidth > 760 ? 400 : 0;
  map.fitBounds(b, { paddingTopLeft: [40, 40], paddingBottomRight: [panelW + 40, 130], maxZoom: 18 });
}
export const AREAS = AREA_NAMES;
export const basemapFactory = BASEMAPS;
