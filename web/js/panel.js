// The right-hand panel over the map: an alert, a building or a site of your own.
// Order: what changed, the evidence, who has it (routing), notes.
import { app } from './state.js';
import * as api from './api.js';
import * as M from './map.js';
import { seriesChart } from './chart.js';
import {
  h, clear, fmtDate, fmtDateTime, show, signed, copyText, iconBtn, iconLink, infoTip, directionsUrl, objectLink,
  TYPE_NAMES, STATUS_NAMES, ROLE_NAMES,
} from './util.js';

const panel = document.getElementById('panel');
const wrap = () => document.querySelector('.map-wrap');
let current = null;

export const isOpen = () => !panel.hidden;
export function closePanel() {
  panel.hidden = true;
  wrap().classList.remove('has-panel');
  M.clearSelection();
  current = null;
  M.invalidate();
}
function openShell(kind, id) {
  current = { kind, id };
  panel.hidden = false;
  wrap().classList.add('has-panel');
  panel.scrollTop = 0;
}
const stillCurrent = (kind, id) => current && current.kind === kind && current.id === id;
const isAdmin = () => api.getRole() === 'admin';

/** Title row: the name with a pencil to rename it (renaming: an inline field instead). */
function head({ title, titleTip, sub, extra, rename, tools }) {
  let titleEl;
  if (rename?.editing) titleEl = nameField(rename);
  else titleEl = h('h2', { title: titleTip || null }, title, rename ? iconBtn('edit', 'Rename', rename.start, { class: 'ico inline' }) : null);
  return h('div', { class: 'p-head' },
    h('div', { class: 'p-title' }, titleEl, tools ? h('div', { class: 'p-tools' }, tools) : null,
      h('button', { class: 'p-close', title: 'Close (Esc)', 'aria-label': 'Close', onclick: () => app.closeActive() }, '×')),
    sub ? h('div', { class: 'p-sub' }, sub) : null, extra);
}
function nameField({ targetType, targetId, value, done }) {
  const input = h('input', { value: value || '', maxlength: 60, placeholder: 'Name', 'aria-label': 'Name' });
  const err = h('div', { class: 'err', hidden: true });
  const save = async () => {
    try {
      if (input.value.trim()) await api.send('PUT', `/api/names/${targetType}/${encodeURIComponent(targetId)}`, { name: input.value });
      else await api.send('DELETE', `/api/names/${targetType}/${encodeURIComponent(targetId)}`);
      done(true);
    } catch (e) { err.textContent = e.message; err.hidden = false; }
  };
  input.addEventListener('keydown', (e) => { if (e.key === 'Enter') save(); if (e.key === 'Escape') { e.stopPropagation(); done(false); } });
  setTimeout(() => { input.focus(); input.select(); }, 0);
  return h('div', { class: 'namebox' }, input, iconBtn('check', 'Save', save), iconBtn('x', 'Cancel', () => done(false)), err);
}
/** Previous / next alert in the map's current filter (detection order) and a link to this one. */
function alertTools(id) {
  const nb = M.neighbours(id);
  const go = (to) => () => { if (to) app.stepTo('alert', id, to); };
  const copy = iconBtn('link', 'Copy link', () => copyText(objectLink('alert', id), copy));
  return [
    iconBtn('prev', 'Previous alert', go(nb.prev), { disabled: !nb.prev }),
    nb.index ? h('span', { class: 'p-count', title: 'Position among the alerts on the map, by detection date' }, `${nb.index} / ${nb.total}`) : null,
    iconBtn('next', 'Next alert', go(nb.next), { disabled: !nb.next }),
    copy];
}
const sec = (title, ...body) => h('section', { class: 'p-sec' }, h('h3', {}, title), ...body);
const facts = (rows) => h('dl', { class: 'facts' }, rows.filter(Boolean).map(([k, v]) => [h('dt', {}, k), h('dd', {}, v)]));
const failBox = (e) => h('div', { class: 'p-sec' }, h('div', { class: 'err' }, e.message));

/** "33.65639, 73.01743" with copy, Google Earth (KML) and directions icons. */
function location(lat, lon, kml) {
  const coords = `${lat}, ${lon}`;
  const copy = iconBtn('copy', 'Copy coordinates', () => copyText(coords, copy));
  return h('span', { class: 'loc' }, h('span', { class: 'mono' }, coords), copy,
    kml ? iconLink('earth', 'Open in Google Earth (KML)', kml, { download: '' }) : null,
    iconLink('route', 'Directions (Google Maps)', directionsUrl(lat, lon), { target: '_blank', rel: 'noopener' }));
}

// ---------------------------------------------------------------- notes
function notesSection(targetType, targetId, notes, after, { defaultCategory = 'observation', bright = false } = {}) {
  const role = api.getRole();
  const cats = (app.meta?.note_categories || []).filter((c) => c !== 'known bright object' || (role === 'admin' && bright));
  const list = notes.length ? h('ul', { class: 'list' }, notes.map((n) => h('li', {},
    h('div', { class: 'grow' },
      h('div', {}, h('span', { class: 'mono muted' }, n.category), ' · ', n.text),
      h('div', { class: 'hint' }, `${ROLE_NAMES[n.role] || n.role} · ${fmtDateTime(n.created_at)}`)),
    (role === 'admin' || role === n.role) ? iconBtn('x', 'Remove', async (e) => {
      e.currentTarget.disabled = true;
      try { await api.send('DELETE', `/api/notes/${n.note_id}`); after(n.category === 'known bright object'); } catch (er) { alert(er.message); }
    }) : null))) : null;
  const cat = h('select', { 'aria-label': 'Category' }, cats.map((c) => h('option', { value: c, selected: c === defaultCategory }, c)));
  const text = h('textarea', { maxlength: 200, rows: 2, placeholder: 'Add a note', 'aria-label': 'Note' });
  const err = h('div', { class: 'err', hidden: true });
  const add = h('button', { class: 'btn small primary', onclick: async () => {
    add.disabled = true;
    err.hidden = true;
    try {
      await api.send('POST', '/api/notes', { target_type: targetType, target_id: targetId, category: cat.value, text: text.value });
      after(cat.value === 'known bright object');
    } catch (e) { err.textContent = e.message; err.hidden = false; add.disabled = false; }
  } }, 'Add');
  return sec('Notes', list, h('div', { class: 'note-form' }, text, h('div', { class: 'bar', style: { margin: 0 } }, cat, h('span', { class: 'sp' }), add), err));
}

// ---------------------------------------------------------------- alert
const winters = (period) => (period || '').replace(/winter /g, '').replace(/(\d{4})-\d{2}(\d{2})/g, '$1–$2').replace('->', '→');

function evidence(p) {
  const st = app.method || {};
  if (p.alert_type === 'forest') {
    const fs = st.forest_alerts?.settings || {};
    return {
      rule: 'High: Sentinel-2 and a second source (radar or a fire hotspot) agree. Medium: Sentinel-2 only.',
      rows: [
        ['dNBR', h('span', { title: fs.S2_DNBR_THRESHOLD !== undefined ? `alert at ≤ ${fs.S2_DNBR_THRESHOLD}` : null }, show(p.s2_dnbr_median))],
        ['Radar VH', h('span', { title: fs.RADAR_AGREE_DB !== undefined ? `agrees at ≤ ${fs.RADAR_AGREE_DB} dB` : null }, p.radar_change_db === null || p.radar_change_db === undefined ? '–' : signed(p.radar_change_db, ' dB'))],
        ['Fire hotspots', h('span', { title: fs.FIRE_RADIUS_M ? `within ${fs.FIRE_RADIUS_M} m, between the two images` : null }, show(p.fires_nearby))],
        ['Hansen loss', show(p.hansen_loss_years_nearby)],
      ],
    };
  }
  const us = st.urban_ict?.settings || {};
  const rows = [
    ['Peak VV rise', signed(p.peak_rise_db, ' dB')],
    ['Days bright', show(p.days_elevated)],
    ['Latest rise', signed(p.latest_rise_db, ' dB')],
    ['Pattern', show(p.cause)],
  ];
  if (p.site !== undefined && p.site !== null) {
    rows.push(['Site', show(p.site)]);
    if (p.ndvi_before !== undefined) rows.push(['NDVI', `${show(p.ndvi_before)} (${show(p.before_winter)}) → ${show(p.ndvi_now)} (${show(p.now_winter)})`]);
    if (p.building_share !== undefined && p.building_share !== null) rows.push(['Under footprints', `${Math.round(p.building_share * 100)}%`]);
  }
  return {
    rule: us.HIGH_TIER_PEAK_DB !== undefined ? `High: peak rise ≥ ${us.HIGH_TIER_PEAK_DB} dB and bright ≥ ${us.HIGH_TIER_MIN_DAYS} days. Medium: otherwise.` : null,
    rows,
  };
}

function routing(d, reload) {
  const p = d.properties;
  const rows = [];
  for (const t of d.tickets) {
    const late = ['new', 'pending_approval'].includes(t.status) && t.due_by && t.due_by < new Date().toISOString().slice(0, 10);
    rows.push(h('li', { class: 'click', onclick: () => app.openTicket(t.ticket_id), title: t.ticket_id },
      h('div', { class: 'grow' }, t.assigned_to),
      h('div', { class: 'right' }, h('span', { class: 'status' }, STATUS_NAMES[t.status] || t.status),
        ['new', 'pending_approval', 'acknowledged'].includes(t.status) ? h('div', { class: `hint${late ? ' late' : ''}` }, `due ${fmtDate(t.due_by)}`) : null)));
  }
  for (const w of d.watchlist) {
    rows.push(h('li', {}, h('div', { class: 'grow' }, w.owner), h('div', { class: 'right' }, h('span', { class: 'status' }, 'Watchlist'),
      h('div', { class: 'hint' }, `since ${fmtDate(w.added_at)}`))));
  }
  const parts = [];
  if (rows.length) parts.push(h('ul', { class: 'list' }, rows));
  if (p.suppressed_by) parts.push(h('div', { class: 'muted' }, 'Suppressed: known bright object'));
  else if (!rows.length) parts.push(h('div', { class: 'muted' }, d.routing === 'retired' ? 'Retired' : 'Not routed'));
  if (p.promoted_at) parts.push(h('div', { class: 'hint' }, `Promoted ${fmtDate(p.promoted_at)}${d.promoted_note ? ` · ${d.promoted_note}` : ''}`));
  if (isAdmin() && !p.suppressed_by && d.routing !== 'retired') parts.push(promoteControls(d, reload));
  return sec('Routing', ...parts);
}

/** Admin: send a not-routed or medium alert to its offices, or take the promotion back. */
function promoteControls(d, reload) {
  const p = d.properties;
  const box = h('div', { class: 'acts' });
  const err = h('div', { class: 'err', hidden: true });
  const fail = (e) => { err.textContent = e.message; err.hidden = false; };
  if (p.promoted_at) {
    box.append(h('button', { class: 'btn small', onclick: async () => {
      try { await api.send('DELETE', `/api/alerts/${encodeURIComponent(d.id)}/promote`); await reload(true, d.id); } catch (e) { fail(e); }
    } }, 'Take back'));
    return h('div', {}, box, err);
  }
  if (d.tickets.some((t) => ['new', 'pending_approval', 'acknowledged'].includes(t.status))) return null;
  const start = h('button', { class: 'btn small', onclick: () => {
    const note = h('input', { class: 'field', maxlength: 200, placeholder: 'Note (optional)', 'aria-label': 'Note' });
    const go = h('button', { class: 'btn small primary', onclick: async () => {
      go.disabled = true;
      try {
        const r = await api.send('POST', `/api/alerts/${encodeURIComponent(d.id)}/promote`, { note: note.value });
        await reload(true, r.id);
      } catch (e) { fail(e); go.disabled = false; }
    } }, 'Send to offices');
    note.addEventListener('keydown', (e) => { if (e.key === 'Enter') go.click(); });
    clear(box, h('div', { class: 'promote' }, note, h('div', { class: 'bar', style: { margin: 0 } }, go, h('button', { class: 'btn small', onclick: () => clear(box, start) }, 'Cancel'))));
    note.focus();
  } }, 'Promote to ticket');
  box.append(start);
  return h('div', {}, box, err);
}

async function radarSection(d, box) {
  try {
    const data = await api.get(`/api/alerts/${encodeURIComponent(d.id)}/series`);
    seriesChart(box, data, { alertType: d.properties.alert_type });
  } catch (e) {
    clear(box, h('div', { class: 'muted' }, e.status === 404 ? 'No radar series yet' : e.message));
  }
}

const FALSE_COLOUR = {
  'NIR/red/red': 'NIR/red/red: vegetation red, bare ground and buildings grey-cyan',
  default: 'SWIR2/NIR/red: vegetation green, bare ground and burn scars pink-brown',
};
async function imagesSection(d, box, tipSlot) {
  try {
    const r = await api.get(`/api/alerts/${encodeURIComponent(d.id)}/images`);
    const imgs = r.images;
    if (!imgs.length) { clear(box, h('div', { class: 'muted' }, 'No winter scene before and after')); return; }
    const index = imgs.find((i) => i.kind === 'index')?.bands || 'index';
    let kind = 'false_colour';
    const draw = () => {
      const pick = (role) => imgs.find((i) => i.role === role && i.kind === kind);
      const bands = pick('after')?.bands || pick('before')?.bands;
      clear(tipSlot, infoTip(kind === 'false_colour' ? `${FALSE_COLOUR[bands] || FALSE_COLOUR.default}. White line: the alert outline.`
        : `${index}: green high, red low, same scale in both winters. White line: the alert outline.`));
      const fig = (role) => {
        const im = pick(role);
        const label = role === 'before' ? 'Before' : 'After';
        if (!im) return h('figure', {}, h('div', { class: 'none' }, '–'), h('figcaption', {}, label));
        return h('figure', {}, h('img', { src: im.url, alt: `${label}: winter ${im.winter}`, title: `Scenes ${im.scenes.join(', ')}` }),
          h('figcaption', {}, `${label} · ${im.winter}–${String(im.winter + 1).slice(2)}`));
      };
      clear(box,
        h('div', { class: 'bar', style: { margin: '0 0 6px' } }, h('div', { class: 'seg' },
          [['false_colour', 'False colour'], ['index', index]].map(([k, l]) => h('button', { class: k === kind ? 'on' : '', onclick: () => { kind = k; draw(); } }, l)))),
        h('div', { class: 'pair' }, fig('before'), fig('after')));
    };
    draw();
  } catch (e) {
    clear(box, h('div', { class: 'muted' }, e.message));
  }
}

export async function showAlert(id) {
  openShell('alert', id);
  clear(panel, head({ title: id, sub: '…' }));
  let d;
  try {
    d = await api.get(`/api/alerts/${encodeURIComponent(id)}`);
  } catch (e) {
    clear(panel, head({ title: id }), failBox(e));
    return;
  }
  if (!stillCurrent('alert', id)) return;
  M.focusAlert(d.id);
  renderAlert(d);
}

function renderAlert(d, { renaming = false } = {}) {
  const p = d.properties;
  const id = d.id;
  const ict = p.layer === 'ict';
  const title = p.name || p.alert_id;
  app.setTabLabel('alert', current.id, title);
  const routed = ['open ticket', 'watchlist', 'closed'].includes(p.status);
  const shape = p.alert_type === 'forest' ? 'dot' : 'sq';
  const mark = h('span', { class: shape, style: routed ? { background: `var(--${p.tier})` } : { border: `2px solid var(--${p.tier})` } });
  const statusText = { 'open ticket': 'Ticket open', none: 'Not routed', 'not routed': 'Not routed' }[p.status] || p.status;
  const tierline = h('div', { class: 'tierline' }, mark, h('b', {}, p.tier === 'high' ? 'High' : 'Medium'),
    h('span', { class: 'sep' }, '·'), TYPE_NAMES[p.alert_type], h('span', { class: 'sep' }, '·'),
    p.cause, h('span', { class: 'sep' }, '·'), h('span', { class: 'muted' }, statusText));
  const reload = async (refreshMap = false, newId = id) => {
    if (refreshMap) { await M.refreshAlerts(); app.refreshBadge(); }
    const nd = await api.get(`/api/alerts/${encodeURIComponent(newId)}`);
    if (!current || current.kind !== 'alert') return;
    if (newId !== current.id) { app.replaceTab('alert', current.id, newId); current.id = newId; M.focusAlert(newId); }
    renderAlert(nd);
  };
  const ev = evidence(p);
  const radarBox = h('div', {}, h('div', { class: 'loading' }, '…'));
  const imgBox = h('div', {}, h('div', { class: 'loading' }, '…'));
  const imgTip = h('span');
  const runId = p.source_id && p.source_id !== p.alert_id ? `run ID ${p.source_id}` : null;
  clear(panel,
    head({
      title, titleTip: [p.name ? p.alert_id : null, runId].filter(Boolean).join(' · ') || null,
      sub: p.place, extra: tierline, tools: alertTools(id),
      rename: ict ? null : { editing: renaming, targetType: 'alert', targetId: id, value: p.name,
        start: () => renderAlert(d, { renaming: true }), done: (changed) => (changed ? reload(true) : renderAlert(d)) },
    }),
    h('section', { class: 'p-sec' }, facts([
      p.alert_type === 'forest' ? ['Winters', winters(p.period)] : null,
      ['Detected', fmtDate(p.detected)],
      ['Area', `${p.area_ha} ha`],
      ['Location', location(p.lat, p.lon, d.evidence?.kml)],
    ])),
    h('section', { class: 'p-sec' }, h('h3', {}, 'Evidence', ev.rule ? infoTip(ev.rule) : null), facts(ev.rows)),
    h('section', { class: 'p-sec' }, h('h3', {}, `Radar ${p.alert_type === 'forest' ? 'VH' : 'VV'}`), radarBox),
    h('section', { class: 'p-sec' }, h('h3', {}, 'Sentinel-2', imgTip), imgBox),
    ict && !isAdmin() ? null : routing(d, reload),
    notesSection('alert', id, d.notes, (bright) => reload(bright), { bright: p.alert_type === 'construction' && !ict }));
  radarSection(d, radarBox);
  imagesSection(d, imgBox, imgTip);
}

// ---------------------------------------------------------------- building
export async function showBuilding(id) {
  openShell('building', id);
  clear(panel, head({ title: id, sub: '…' }));
  let b;
  try { b = await api.get(`/api/buildings/${encodeURIComponent(id)}`); } catch (e) {
    clear(panel, head({ title: id }), failBox(e));
    return;
  }
  if (!stillCurrent('building', id)) return;
  M.clearSelection();
  M.fitGeometry(b.geometry);
  renderBuilding(b);
}

function renderBuilding(b, { renaming = false } = {}) {
  const p = b.properties;
  const title = p.name || b.id;
  app.setTabLabel('building', b.id, title);
  const reload = async () => { const nb = await api.get(`/api/buildings/${encodeURIComponent(b.id)}`); if (stillCurrent('building', b.id)) renderBuilding(nb); };
  clear(panel,
    head({ title, titleTip: p.name ? b.id : null, sub: b.place?.label,
      rename: { editing: renaming, targetType: 'building', targetId: b.id, value: p.name,
        start: () => renderBuilding(b, { renaming: true }), done: (changed) => (changed ? reload() : renderBuilding(b)) } }),
    h('section', { class: 'p-sec' }, facts([
      ['Footprint', h('span', {}, `${p.area_m2} m² `, infoTip(b.caveat))],
      ['Centre', location(p.lat, p.lon)]])),
    sec('Alerts', b.alerts.length ? h('ul', { class: 'list' }, b.alerts.map((a) => h('li', { class: 'click', onclick: () => app.openAlert(a.alert_id) },
      h('div', { class: 'grow mono' }, a.alert_id),
      h('div', { class: 'right' }, `${a.tier} · ${fmtDate(a.detected)}`)))) : h('div', { class: 'muted' }, 'None')),
    notesSection('building', b.id, b.notes, async (bright) => { if (bright) { await M.refreshAlerts(); app.refreshBadge(); } reload(); },
      { defaultCategory: 'existing building', bright: true }));
}

// ---------------------------------------------------------------- site
export async function showSite(id) {
  openShell('site', id);
  const [sites, notes] = await Promise.all([api.get('/api/sites'), api.get('/api/notes', { target_type: 'site', target_id: id })]);
  if (!stillCurrent('site', id)) return;
  const f = sites.features.find((x) => x.id === id);
  if (!f) { clear(panel, head({ title: id }), failBox(new Error(`no site ${id}`))); return; }
  const p = f.properties;
  app.setTabLabel('site', id, p.name);
  M.clearSelection();
  M.fitGeometry(f.geometry);
  const c = f.geometry.type === 'Point' ? f.geometry.coordinates : null;
  clear(panel,
    head({ title: p.name, titleTip: id, sub: p.place }),
    h('section', { class: 'p-sec' }, facts([
      c ? ['Location', location(c[1], c[0])] : null,
      ['Saved', `${fmtDateTime(p.created_at)} · ${ROLE_NAMES[p.role] || p.role}`]])),
    notesSection('site', id, notes.notes, async (bright) => { if (bright) { await M.refreshAlerts(); app.refreshBadge(); } showSite(id); }, { bright: true }));
}

export function rerender() {
  if (!current) return;
  const { kind, id } = current;
  if (kind === 'alert') showAlert(id);
  else if (kind === 'building') showBuilding(id);
  else if (kind === 'site') showSite(id);
}
