// Shell: left rail (screens), top bar (tabs for opened objects, freshness, demo role and office), routing.
import { app } from './state.js';
import * as api from './api.js';
import * as M from './map.js';
import * as P from './panel.js';
import * as X from './screens.js';
import { h, clear, fmtDate, iconBtn } from './util.js';
import { lang, LANGS, setLang, translateTree, t } from './i18n.js';

const tabsEl = document.getElementById('tabs');
const mapScreen = document.getElementById('screen-map');
const pageScreen = document.getElementById('screen-page');
const KIND = { alert: 'alert', building: 'bldg', site: 'site', ticket: 'ticket', compare: 'view' };
const HOME = { alert: 'map', building: 'map', site: 'map', ticket: 'tickets', compare: 'map' };
const PAGES = { tickets: X.tickets, watchlist: X.watchlist, reports: X.reports, feedback: X.feedback, zones: X.zones, method: X.method };
const ADMIN_PAGES = new Set(['reports', 'feedback', 'zones', 'method']);

const tabs = [];
let active = { type: 'screen', name: 'map' };

function railOn(name) {
  for (const b of document.querySelectorAll('.rail-item')) b.classList.toggle('on', b.dataset.screen === name);
}
function showMap() {
  if (active.type === 'tab' && tabs[active.index]?.kind === 'compare') X.leaveCompare();
  mapScreen.hidden = false;
  pageScreen.hidden = true;
  M.invalidate();
}
function showPage() {
  X.leaveCompare();
  mapScreen.hidden = true;
  pageScreen.hidden = false;
  pageScreen.scrollTop = 0;
}

function renderTabs(flash) {
  clear(tabsEl, tabs.map((t, i) => {
    const on = active.type === 'tab' && active.index === i;
    return h('div', { class: `tab${on ? ' on' : ''}${flash === i ? ' flash' : ''}`, role: 'tab', 'aria-selected': on ? 'true' : 'false', tabindex: 0,
      title: t.label, onclick: () => activate(i), onkeydown: (e) => { if (e.key === 'Enter') activate(i); } },
    h('span', { class: 'kind' }, KIND[t.kind]), h('span', { class: 'label' }, t.label),
    h('button', { class: 'x', title: 'Close', 'aria-label': `Close ${t.label}`, onclick: (e) => { e.stopPropagation(); closeTab(i); } }, '×'));
  }));
  if (flash !== undefined) tabsEl.children[flash]?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
}

function showScreen(name) {
  if (ADMIN_PAGES.has(name) && api.getRole() !== 'admin') name = 'map';
  if (active.type === 'tab' && tabs[active.index]?.kind === 'compare') X.leaveCompare();
  active = { type: 'screen', name };
  railOn(name);
  P.closePanel();
  if (name === 'map') showMap(); else { showPage(); PAGES[name]?.(); }
  renderTabs();
}

function activate(i) {
  const t = tabs[i];
  if (!t) return;
  const leavingCompare = active.type === 'tab' && tabs[active.index]?.kind === 'compare' && t.kind !== 'compare';
  if (leavingCompare) X.leaveCompare();
  active = { type: 'tab', index: i };
  railOn(HOME[t.kind]);
  renderTabs();
  if (t.kind === 'ticket') { P.closePanel(); showPage(); X.ticket(t.id); return; }
  if (t.kind === 'compare') { P.closePanel(); mapScreen.hidden = true; pageScreen.hidden = false; X.compare(); return; }
  showMap();
  if (t.kind === 'alert') P.showAlert(t.id);
  else if (t.kind === 'building') P.showBuilding(t.id);
  else if (t.kind === 'site') P.showSite(t.id);
}

/** background: add the tab but stay where you are (lists and reports open objects this way). */
function openTab(kind, id, label, { background = false } = {}) {
  let i = tabs.findIndex((t) => t.kind === kind && t.id === id);
  if (i < 0) { tabs.push({ kind, id, label: label || id }); i = tabs.length - 1; }
  if (background) { renderTabs(i); return; }
  activate(i);
}

function closeTab(i) {
  const t = tabs[i];
  const wasActive = active.type === 'tab' && active.index === i;
  if (t.kind === 'compare') X.leaveCompare();
  tabs.splice(i, 1);
  if (!wasActive) {
    if (active.type === 'tab' && active.index > i) active.index -= 1;
    renderTabs();
    return;
  }
  // back to the screen this object was opened from
  showScreen(HOME[t.kind]);
}

app.openAlert = (id, opts) => openTab('alert', id, id, opts);
app.openBuilding = (id, opts) => openTab('building', id, id, opts);
app.openSite = (id, opts) => openTab('site', id, id, opts);
app.openTicket = (id, opts) => openTab('ticket', id, id, opts);
app.openCompare = () => openTab('compare', 'compare', 'Compare two dates');
app.showScreen = showScreen;
app.closeActive = () => { if (active.type === 'tab') closeTab(active.index); else P.closePanel(); };
app.setTabLabel = (kind, id, label) => {
  const t = tabs.find((x) => x.kind === kind && x.id === id);
  if (t && t.label !== label) { t.label = label; renderTabs(); }
};
/** An alert changed ID (promoted from the ICT layer into the database). */
app.replaceTab = (kind, oldId, newId) => {
  const t = tabs.find((x) => x.kind === kind && x.id === oldId);
  if (t) { t.id = newId; renderTabs(); }
};
/** Previous / next: show toId in the tab that holds fromId (or the tab already holding toId). */
app.stepTo = (kind, fromId, toId) => {
  const have = tabs.findIndex((t) => t.kind === kind && t.id === toId);
  if (have >= 0) { activate(have); return; }
  const t = tabs.find((x) => x.kind === kind && x.id === fromId);
  if (!t) { openTab(kind, toId, toId); return; }
  t.id = toId;
  t.label = toId;
  activate(tabs.indexOf(t));
};
/** Open an object from a list: in a background tab; Ctrl / Cmd / middle click opens a browser tab. */
app.openFromList = (kind, id, e) => {
  if (e && (e.ctrlKey || e.metaKey || e.button === 1)) { window.open(`#${kind}=${encodeURIComponent(id)}`, '_blank', 'noopener'); return; }
  openTab(kind, id, id, { background: true });
};

// ---------------------------------------------------------------- badge, freshness, role, notice
app.refreshBadge = async () => {
  const b = document.getElementById('ticket-badge');
  try {
    const r = await api.get('/api/tickets');
    b.textContent = r.counts.open > 999 ? '999+' : String(r.counts.open);
    b.hidden = r.counts.open === 0;
    b.classList.toggle('late', r.counts.overdue > 0);
    b.title = `${r.counts.open} open${r.counts.overdue ? `, ${r.counts.overdue} overdue` : ''}`;
  } catch { b.hidden = true; }
};

function freshnessChip() {
  const f = app.freshness || {};
  const el = document.getElementById('fresh');
  el.textContent = `${t('Radar')} ${fmtDate(f.latest_radar_scene)} · ${t('Optical')} ${fmtDate(f.latest_optical_scene)} · ${t('Fire')} ${fmtDate(f.latest_fire_data)}`;
  el.onclick = () => {
    const back = document.getElementById('dialog');
    const close = () => { back.hidden = true; clear(back); };
    clear(back, h('div', { class: 'dialog', role: 'dialog', 'aria-modal': 'true' },
      h('h3', {}, 'Latest data'),
      h('dl', { class: 'facts' },
        h('dt', {}, 'Radar'), h('dd', {}, `Sentinel-1, ${fmtDate(f.latest_radar_scene)}`),
        h('dt', {}, 'Optical'), h('dd', {}, `Sentinel-2, ${fmtDate(f.latest_optical_scene)}`),
        h('dt', {}, 'Fire'), h('dd', {}, `NASA FIRMS, ${fmtDate(f.latest_fire_data)}`)),
      h('div', { class: 'acts' }, h('button', { class: 'btn primary', onclick: close }, 'Close'))));
    back.hidden = false;
    back.onclick = (e) => { if (e.target === back) close(); };
  };
}

const officeLabel = (o) => (o.zone_type === 'police_area' ? o.owner : o.name.replace(/\s*\(illustrative\)\s*$/, ''))
  .replace(/^CDA building control, ICT outside the park$/, 'CDA building control');
function officesOf(type) {
  return (app.meta?.offices || []).filter((o) => o.zone_type === type);
}
// the number after each office = alerts routed to it, so an empty office is not taken for a broken view
const firstOffice = (type) => { const l = officesOf(type); return (l.find((o) => o.alerts > 0) || l[0])?.zone_id || ''; };
function fillOffice(type, zone) {
  const sel = document.getElementById('office');
  const list = officesOf(type);
  sel.hidden = type === 'admin' || list.length < 2;
  const total = app.meta?.office_totals?.[type];
  clear(sel, list.map((o) => h('option', { value: o.zone_id, selected: o.zone_id === zone },
    o.alerts == null ? officeLabel(o) : `${t(officeLabel(o))} (${o.alerts})`)),
  list.length > 1 ? h('option', { value: '', selected: !zone }, `${t('All')} (${total ?? list.length})`) : null);
  return sel.hidden ? '' : sel.value;
}
async function loadOffices() {
  try {
    const r = await api.get('/api/offices');
    app.meta = { ...app.meta, offices: r.offices, office_totals: r.totals };
  } catch { /* keep the list we have */ }
}
function applyRole() {
  const admin = api.getRole() === 'admin';
  for (const b of document.querySelectorAll('.rail [data-admin]')) b.hidden = !admin;
}
function rolePicker() {
  const role = document.getElementById('role');
  const office = document.getElementById('office');
  role.value = api.getRole();
  // an office remembered from an older zone set falls back to the first one
  const zone = officesOf(api.getRole()).some((o) => o.zone_id === api.getZone()) || api.getZone() === '' ? api.getZone() : firstOffice(api.getRole());
  api.setRole(api.getRole(), fillOffice(api.getRole(), zone));
  const changed = async () => {
    api.setRole(role.value, role.value === 'admin' ? '' : office.value);
    applyRole();
    tabs.splice(0, tabs.length);           // another office is another user: its own tabs
    active = { type: 'screen', name: 'map' };
    showScreen('map');
    app.refreshBadge();
    await M.roleChanged();
  };
  role.onchange = async () => {
    if (role.value !== 'admin') await loadOffices();   // counts change when the admin promotes or syncs
    fillOffice(role.value, firstOffice(role.value));
    changed();
  };
  office.onchange = changed;
  applyRole();
}

/** Zones changed (admin drew or removed one): reload the office list behind the role picker. */
app.refreshOffices = async () => {
  await loadOffices();
  if (api.getRole() !== 'admin') fillOffice(api.getRole(), api.getZone());
};

/** Theme (light / dark) and language switches, per viewer. */
function prefs() {
  const root = document.getElementById('prefs');
  if (!root) return;
  const draw = () => {
    const dark = document.documentElement.dataset.theme === 'dark';
    clear(root,
      iconBtn(dark ? 'sun' : 'moon', dark ? 'Light theme' : 'Dark theme', () => {
        if (dark) delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = 'dark';
        try { localStorage.setItem('omnisar.theme', dark ? 'light' : 'dark'); } catch { /* ignore */ }
        draw();
        M.themeChanged();
        if (active.type === 'tab') activate(active.index);     // charts and chips in the open panel
      }),
      h('select', { class: 'lang', 'aria-label': 'Language', title: 'Language', onchange: (e) => setLang(e.target.value) },
        Object.entries(LANGS).map(([v, l]) => h('option', { value: v, lang: v, selected: v === lang }, l))));
  };
  draw();
}

function notice() {
  document.getElementById('notice-x').onclick = () => {
    document.body.classList.add('no-notice');
    M.invalidate();
  };
}

/** #alert=ID, #ticket=ID ... (a list item opened with Ctrl / middle click) */
function openFromHash() {
  const m = /^#(alert|ticket|building|site)=(.+)$/.exec(location.hash);
  if (!m) return;
  const id = decodeURIComponent(m[2]);
  history.replaceState(null, '', location.pathname);
  ({ alert: app.openAlert, ticket: app.openTicket, building: app.openBuilding, site: app.openSite })[m[1]](id);
}

// ---------------------------------------------------------------- boot
async function boot() {
  for (const b of document.querySelectorAll('.rail [data-screen]')) b.onclick = () => showScreen(b.dataset.screen);
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    const dlg = document.getElementById('dialog');
    if (!dlg.hidden) { dlg.hidden = true; clear(dlg); return; }
    if (e.target.closest?.('input, textarea, select')) return;
    if (P.isOpen()) app.closeActive();
  });
  translateTree(document.body);
  prefs();
  notice();
  try {
    const [meta, freshness, rules, catalogue] = await M.busy('Starting', Promise.all([
      api.get('/api/meta'), api.get('/api/freshness'), api.get('/api/rules'), api.get('/api/imagery')]));
    Object.assign(app, { meta, freshness, rules, catalogue });
    api.get('/api/method').then((m) => { app.method = m; }).catch(() => {});
    freshnessChip();
    rolePicker();
    railOn('map');
    renderTabs();
    await M.initMap();
    app.refreshBadge();
    openFromHash();
  } catch (e) {
    clear(document.getElementById('main'), h('div', { class: 'page-inner' }, h('h1', {}, 'OmniSAR could not start'),
      h('p', { class: 'err' }, e.message), h('p', { class: 'muted' }, 'python src/api.py')));
  }
}
boot();
