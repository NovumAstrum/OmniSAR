// Pages beside the map: Tickets (+ detail), Watchlist, Reports, Feedback, Zones, Method, Compare.
import { app } from './state.js';
import * as api from './api.js';
import * as M from './map.js';
import * as PV from './preview.js';
import { t } from './i18n.js';
import {
  h, clear, fmtDate, fmtDateTime, markdown, tierDot, icon, iconBtn, iconLink, infoTip, directionsUrl, objectLink, copyText,
  ROLE_NAMES, ZONE_NAMES, ZONE_TYPES, STATUS_NAMES, MOVE_LABELS, TYPE_NAMES,
} from './util.js';

const page = document.getElementById('screen-page');
const inner = (...c) => h('div', { class: 'page-inner' }, ...c);
const fail = (e) => inner(h('div', { class: 'err' }, e.message));
const select = (label, options, value, onChange) => h('label', {}, label,
  h('select', { onchange: (e) => onChange(e.target.value) }, options.map(([v, l]) => h('option', { value: v, selected: v === value }, l))));
const isAdmin = () => api.getRole() === 'admin';
const OPEN = ['pending_approval', 'new', 'acknowledged'];

/** A list row that opens its object in a background tab (Ctrl / middle click: a browser tab) and
 * shows the alert's hover card. */
function rowFor(kind, id, alertId, extra, ...cells) {
  const tr = h('tr', { class: 'click', onclick: (e) => app.openFromList(kind, id, e),
    onauxclick: (e) => { if (e.button === 1) app.openFromList(kind, id, e); } }, ...cells);
  return PV.attach(tr, alertId, extra);
}
const dirCell = (lat, lon) => h('td', { class: 'n', onclick: (e) => e.stopPropagation() },
  iconLink('route', 'Directions (Google Maps)', directionsUrl(lat, lon), { target: '_blank', rel: 'noopener' }));

// ---------------------------------------------------------------- tickets
const TF = { status: 'open', zone_type: '', alert_type: '', overdue: false, sort: 'due_by' };
export async function tickets() {
  PV.hide();
  clear(page, inner(h('div', { class: 'loading' }, '…')));
  let r;
  try {
    r = await api.get('/api/tickets', {
      status: TF.status === 'open' ? '' : TF.status, zone_type: TF.zone_type, alert_type: TF.alert_type,
      overdue: TF.overdue ? 'true' : '', sort: TF.sort,
    });
  } catch (e) { clear(page, fail(e)); return; }
  const admin = isAdmin();
  let rows = r.tickets;
  if (TF.status === 'open') rows = rows.filter((t) => OPEN.includes(t.status));
  const redo = (k) => (v) => { TF[k] = v; tickets(); };
  const statuses = [['open', 'Open'], ['', 'All'], ...Object.entries(STATUS_NAMES)];
  const cols = ['Ticket', 'Alert', 'Place', admin ? 'Office' : null, 'Status', 'Due', 'ha', ''].filter((c) => c !== null);
  clear(page, inner(
    h('h1', {}, 'Tickets'),
    h('div', { class: 'bar' },
      select('Status', statuses, TF.status, redo('status')),
      admin ? select('Office', [['', 'All'], ...Object.entries(ZONE_NAMES)], TF.zone_type, redo('zone_type')) : null,
      select('Type', [['', 'All'], ['forest', 'Forest loss'], ['construction', 'Construction']], TF.alert_type, redo('alert_type')),
      h('label', {}, h('input', { type: 'checkbox', checked: TF.overdue, onchange: (e) => redo('overdue')(e.target.checked) }), 'Overdue'),
      select('Sort', [['due_by', 'Due date'], ['created_at', 'Opened'], ['area_ha', 'Hectares']], TF.sort, redo('sort')),
      h('span', { class: 'sp' }),
      h('span', { class: 'muted' }, `${rows.length} shown · ${r.counts.open} open · ${r.counts.overdue} overdue`),
      iconLink('download', 'Download these tickets (CSV)', api.href('/api/tickets', {
        format: 'csv', status: TF.status, zone_type: TF.zone_type, alert_type: TF.alert_type, overdue: TF.overdue ? 'true' : '', sort: TF.sort,
      }), { download: '' })),
    h('div', { class: 'tbl-wrap' }, h('table', { class: 'tbl' },
      h('thead', {}, h('tr', {}, cols.map((c) => h('th', { class: c === 'ha' ? 'n' : '' }, c)))),
      h('tbody', {}, rows.length ? rows.map((t) => rowFor('ticket', t.ticket_id, t.alert_id,
        { status: t.status, due: OPEN.includes(t.status) ? t.due_by : null, overdue: t.overdue, office: admin ? t.assigned_to : null },
        h('td', { class: 'mono', style: { whiteSpace: 'nowrap' } }, t.ticket_id),
        h('td', {}, h('div', {}, tierDot(t.tier), ' ', TYPE_NAMES[t.alert_type]), h('div', { class: 'hint' }, t.cause)),
        h('td', { class: 'wrap' }, t.place || '–'),
        admin ? h('td', { class: 'wrap muted' }, t.assigned_to) : null,
        h('td', {}, h('span', { class: 'status' }, STATUS_NAMES[t.status] || t.status)),
        h('td', {}, OPEN.includes(t.status) ? h('span', { class: `status${t.overdue ? ' late' : ''}` }, fmtDate(t.due_by)) : h('span', { class: 'muted' }, '–')),
        h('td', { class: 'n' }, String(t.area_ha)),
        dirCell(t.lat, t.lon)))
        : h('tr', {}, h('td', { colspan: cols.length, class: 'muted' }, 'No tickets')))))));
}

// ---------------------------------------------------------------- ticket detail
function confirmDialog(title, text, okLabel) {
  return new Promise((resolve) => {
    const back = document.getElementById('dialog');
    const done = (v) => { back.hidden = true; clear(back); resolve(v); };
    clear(back, h('div', { class: 'dialog', role: 'dialog', 'aria-modal': 'true' }, h('h3', {}, title), text ? h('p', {}, text) : null,
      h('div', { class: 'acts' }, h('button', { class: 'btn', onclick: () => done(false) }, 'Cancel'),
        h('button', { class: 'btn primary', onclick: () => done(true) }, okLabel))));
    back.hidden = false;
    back.onclick = (e) => { if (e.target === back) done(false); };
    back.querySelector('.primary').focus();
  });
}

// History notes written through the API start with the acting role: "[cda_control] text".
const ROLE_TAG = /^\[(\w+)\]\s*/;
function historyBy(note) {
  const m = ROLE_TAG.exec(note || '');
  return m ? ` · ${ROLE_NAMES[m[1]] || m[1]}` : '';
}
function historyNote(note) {
  const text = (note || '').replace(ROLE_TAG, '');
  return text ? h('div', {}, text) : null;
}

export async function ticket(id, photoError = null) {
  PV.hide();
  clear(page, inner(h('div', { class: 'loading' }, '…')));
  let t;
  try { t = await api.get(`/api/tickets/${encodeURIComponent(id)}`); } catch (e) {
    clear(page, inner(h('h1', {}, id), h('div', { class: 'err' }, e.message)));
    return;
  }
  const needs = t.note_required_for;
  const note = h('textarea', { class: 'field', rows: 3, maxlength: 200, placeholder: 'Note', 'aria-label': 'Note' });
  const err = h('div', { class: 'err', hidden: true });
  const move = async (to) => {
    err.hidden = true;
    if (needs.includes(to) && !note.value.trim()) { err.textContent = `“${MOVE_LABELS[to]}” needs a note`; err.hidden = false; note.focus(); return; }
    if (t.counts_toward_precision.includes(to)) {
      const ok = await confirmDialog(MOVE_LABELS[to], 'Counts toward precision: record it only after a real inspection.', 'Record');
      if (!ok) return;
    }
    try {
      await api.send('POST', `/api/tickets/${encodeURIComponent(id)}/move`, { to_status: to, note: note.value.trim() || null });
      app.refreshBadge();
      PV.forget(t.alert_id);
      ticket(id);
    } catch (e) { err.textContent = e.message; err.hidden = false; }
  };
  let actions;
  if (t.allowed_moves.length) {
    actions = h('div', {}, note, h('div', { class: 'acts' }, t.allowed_moves.map((m) => h('button', {
      class: `btn${m === 'acknowledged' || m === 'new' || m === 'inspected_confirmed' ? ' primary' : ''}`, onclick: () => move(m),
      title: needs.includes(m) ? 'Needs a note' : null,
    }, MOVE_LABELS[m] || m))), err);
  } else if (t.status === 'resolved') {
    actions = h('div', { class: 'muted' }, 'Resolved');
  } else if (t.status === 'pending_approval') {
    actions = h('div', { class: 'muted' }, 'Waiting for the admin');
  } else {
    actions = h('div', { class: 'muted' }, `Read only: ${t.assigned_to} moves this ticket`);
  }
  const hist = h('ul', { class: 'timeline-list' }, t.history.map((e) => h('li', {},
    h('div', { class: 't' }, e.from_status ? `${STATUS_NAMES[e.from_status] || e.from_status} → ` : 'Opened → ', STATUS_NAMES[e.to_status] || e.to_status),
    h('div', { class: 'hint' }, fmtDateTime(e.at), historyBy(e.note)), historyNote(e.note))));
  const open = OPEN.includes(t.status);
  clear(page, inner(
    h('div', { class: 'hint' }, h('button', { class: 'linkbtn', onclick: () => app.showScreen('tickets') }, 'Tickets'), ` / ${id}`),
    h('h1', {}, id, ' ', h('span', { class: 'status', style: { fontSize: '13px', fontWeight: 400 } }, STATUS_NAMES[t.status]),
      (() => { const b = iconBtn('link', 'Copy link', () => copyText(objectLink('ticket', id), b), { class: 'ico inline' }); return b; })()),
    h('p', { class: 'lede' }, `${TYPE_NAMES[t.alert_type]} · ${t.assigned_to}`),
    h('div', { class: 'cols' },
      h('div', { class: 'box' },
        h('section', { class: 'p-sec' }, h('h3', {}, 'Alert'),
          h('dl', { class: 'facts' },
            h('dt', {}, 'Tier'), h('dd', {}, tierDot(t.tier), t.promoted_at ? h('span', { class: 'muted' }, ' · promoted') : null),
            h('dt', {}, t.alert_type === 'forest' ? 'Cause' : 'Pattern'), h('dd', {}, t.cause),
            h('dt', {}, 'Detected'), h('dd', {}, fmtDate(t.detected)),
            h('dt', {}, 'Area'), h('dd', {}, `${t.area_ha} ha`),
            h('dt', {}, 'Place'), h('dd', {}, t.place || '–'),
            h('dt', {}, 'Location'), h('dd', {}, h('span', { class: 'loc' }, h('span', { class: 'mono' }, `${t.lat}, ${t.lon}`),
              iconLink('earth', 'Open in Google Earth (KML)', api.href(`/api/alerts/${encodeURIComponent(t.alert_id)}/kml`), { download: '' }),
              iconLink('route', 'Directions (Google Maps)', directionsUrl(t.lat, t.lon), { target: '_blank', rel: 'noopener' }))),
            h('dt', {}, 'Zone'), h('dd', {}, t.zone_name)),
          h('div', { class: 'acts' }, h('button', { class: 'btn small', onclick: () => app.openAlert(t.alert_id) }, 'Show on map'))),
        h('section', { class: 'p-sec' }, h('h3', {}, 'Status'),
          open ? h('div', { style: { marginBottom: '8px' } }, 'Due ', h('span', { class: `status${t.overdue ? ' late' : ''}` }, fmtDate(t.due_by)),
            t.overdue ? h('span', { class: 'status late' }, ' · overdue') : null) : null,
          actions)),
      h('div', { class: 'box' }, photosSection(t, (msg) => ticket(id, msg), photoError), h('section', { class: 'p-sec' }, h('h3', {}, 'History'), hist)))));
}

/** Site photos: shrunk in the browser first (phone photos are large), then the server saves them
 * again as JPEG, which drops camera metadata and GPS. */
const PHOTO_SEND_SIDE = 2000;
function shrink(file) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    const src = URL.createObjectURL(file);
    img.onload = () => {
      const k = Math.min(1, PHOTO_SEND_SIDE / Math.max(img.naturalWidth, img.naturalHeight));
      const cv = document.createElement('canvas');
      cv.width = Math.round(img.naturalWidth * k);
      cv.height = Math.round(img.naturalHeight * k);
      cv.getContext('2d').drawImage(img, 0, 0, cv.width, cv.height);
      URL.revokeObjectURL(src);
      resolve(cv.toDataURL('image/jpeg', 0.88));
    };
    img.onerror = () => { URL.revokeObjectURL(src); reject(new Error('not a readable image')); };
    img.src = src;
  });
}
function photosSection(t, reload, firstError) {
  const err = h('div', { class: 'err', hidden: !firstError }, firstError || '');
  const say = (e) => { err.textContent = e.message; err.hidden = false; };
  const input = h('input', { type: 'file', accept: 'image/jpeg,image/png,image/webp', hidden: true, multiple: true,
    onchange: async () => {
      err.hidden = true;
      const files = [...input.files];
      input.value = '';
      add.disabled = true;
      add.classList.add('busy');
      let sent = 0;
      try {
        for (const f of files) { await api.send('POST', `/api/tickets/${encodeURIComponent(t.ticket_id)}/photos`, { data: await shrink(f) }); sent += 1; }
        reload();
      } catch (e) {
        if (sent) reload(e.message);       // show the ones that arrived, keep the error
        else { say(e); add.disabled = false; add.classList.remove('busy'); }
      }
    } });
  const add = h('button', { class: 'btn small', onclick: () => input.click() }, icon('camera'), 'Add photo');
  const grid = t.photos.length ? h('div', { class: 'photos' }, t.photos.map((ph) => h('figure', {},
    h('a', { href: api.href(ph.url), target: '_blank', rel: 'noopener', title: 'Open full size' },
      h('img', { src: api.href(ph.url), alt: `Site photo, ${fmtDateTime(ph.created_at)}`, loading: 'lazy', width: ph.width, height: ph.height })),
    h('figcaption', {}, h('span', {}, `${fmtDate(ph.created_at)} · ${ROLE_NAMES[ph.role] || ph.role}`),
      ph.removable ? iconBtn('trash', 'Remove photo', async () => {
        if (!(await confirmDialog('Remove photo', null, 'Remove'))) return;
        try { await api.send('DELETE', `/api/photos/${encodeURIComponent(ph.photo_id)}`); reload(); } catch (e) { say(e); }
      }) : null)))) : h('div', { class: 'muted' }, 'No photos');
  return h('section', { class: 'p-sec' }, h('h3', {}, 'Site photos'), grid,
    t.can_add_photo ? h('div', { class: 'acts' }, add, input) : null, err);
}

// ---------------------------------------------------------------- watchlist
const WF = { alert_type: '', zone: '', owner: '' };
export async function watchlist() {
  PV.hide();
  clear(page, inner(h('div', { class: 'loading' }, '…')));
  let r;
  try { r = await api.get('/api/watchlist'); } catch (e) { clear(page, fail(e)); return; }
  const admin = isAdmin();
  const rows = r.entries.filter((w) => (!WF.alert_type || w.alert_type === WF.alert_type) && (!WF.zone || w.zone_name === WF.zone) && (!WF.owner || w.owner === WF.owner));
  const uniq = (k) => [...new Set(r.entries.map((w) => w[k]))].sort();
  const redo = (k) => (v) => { WF[k] = v; watchlist(); };
  const cols = ['Alert', 'Place', admin ? 'Office' : null, 'ha', 'Detected', 'Added', ''].filter((c) => c !== null);
  clear(page, inner(
    h('h1', {}, 'Watchlist'),
    h('div', { class: 'bar' },
      select('Type', [['', 'All'], ['forest', 'Forest loss'], ['construction', 'Construction']], WF.alert_type, redo('alert_type')),
      admin ? select('Office', [['', 'All'], ...uniq('owner').map((z) => [z, z])], WF.owner, redo('owner')) : null,
      h('span', { class: 'sp' }),
      h('span', { class: 'muted' }, `${rows.length} shown`)),
    h('div', { class: 'tbl-wrap' }, h('table', { class: 'tbl' },
      h('thead', {}, h('tr', {}, cols.map((c) => h('th', { class: c === 'ha' ? 'n' : '' }, c)))),
      h('tbody', {}, rows.length ? rows.map((w) => rowFor('alert', w.alert_id, w.alert_id, { office: admin ? w.owner : null },
        h('td', {}, h('div', {}, tierDot(w.tier), ' ', TYPE_NAMES[w.alert_type]), h('div', { class: 'hint' }, w.cause)),
        h('td', { class: 'wrap' }, w.place || '–'),
        admin ? h('td', { class: 'wrap muted' }, w.owner) : null,
        h('td', { class: 'n' }, String(w.area_ha)),
        h('td', {}, fmtDate(w.detected)),
        h('td', { class: 'muted' }, fmtDate(w.added_at)),
        dirCell(w.lat, w.lon)))
        : h('tr', {}, h('td', { colspan: cols.length, class: 'muted' }, 'Nothing on the watchlist')))))));
}

// ---------------------------------------------------------------- reports (admin)
let reportSel = null;
let lastGenerated = null;
export async function reports() {
  PV.hide();
  clear(page, inner(h('div', { class: 'loading' }, '…')));
  let r;
  try { r = await api.get('/api/reports'); } catch (e) { clear(page, fail(e)); return; }
  reportSel = reportSel && r.reports.some((x) => x.as_of === reportSel) ? reportSel : r.reports[0]?.as_of || null;
  const days = h('select', { 'aria-label': 'Period' }, [7, 30, 90].map((d) => h('option', { value: d, selected: d === 30 }, `Last ${d} days`)));
  const llm = h('input', { type: 'checkbox', checked: true });
  const status = h('span', { class: 'muted' });
  const gen = h('button', { class: 'btn primary', onclick: async () => {
    gen.disabled = true;
    status.textContent = '…';
    try {
      const out = await api.send('POST', '/api/reports', { days: Number(days.value), use_llm: llm.checked });
      lastGenerated = { as_of: out.as_of, askedLlm: llm.checked, source: out.text_source };
      reportSel = out.as_of;
      reports();
    } catch (e) { status.textContent = e.message; gen.disabled = false; }
  } }, 'Generate report');
  const srcLabel = (src) => (src?.startsWith('llm') ? 'LLM, checked' : 'Template');
  const list = h('div', { class: 'report-list' }, r.reports.length ? r.reports.map((x) => h('button', {
    class: x.as_of === reportSel ? 'on' : '', onclick: () => { reportSel = x.as_of; reports(); },
  }, h('div', {}, fmtDate(x.as_of), x.days ? h('span', { class: 'muted' }, ` · ${x.days} days`) : null),
  h('div', { class: `source${x.text_source.startsWith('llm') ? ' llm' : ''}` }, srcLabel(x.text_source))))
    : h('div', { class: 'p-sec muted' }, 'No reports yet'));
  const view = h('div', { class: 'box' }, h('div', { class: 'report-text' }, h('div', { class: 'loading' }, reportSel ? '…' : '')));
  clear(page, inner(
    h('h1', {}, 'Reports'),
    h('div', { class: 'bar' }, days, h('label', { title: 'Shown only if every number and checklist item matches the database' }, llm, 'LLM text'), gen, status),
    h('div', { class: 'cols', style: { gridTemplateColumns: '240px minmax(0, 1fr)' } }, h('div', { class: 'box' }, list), view)));
  if (!reportSel) return;
  try {
    const [md, json] = await Promise.all([api.get(`/api/reports/${reportSel}`), api.get(`/api/reports/${reportSel}`, { format: 'json' })]);
    const flag = lastGenerated && lastGenerated.as_of === reportSel && lastGenerated.askedLlm && !lastGenerated.source.startsWith('llm')
      ? h('div', { class: 'flag' }, 'LLM text failed a check or was unreachable: template shown') : null;
    const body = markdown(md, (id, e) => app.openFromList(id.startsWith('T-') ? 'ticket' : 'alert', id, e));
    for (const a of body.querySelectorAll('a[data-kind]')) {
      const alertId = a.dataset.kind === 'alert' ? a.dataset.id : null;
      if (alertId) PV.attach(a, alertId);
    }
    clear(view, h('div', { class: 'report-text' }, flag,
      h('div', { class: 'bar' }, h('span', { class: `source${json.text_source?.startsWith('llm') ? ' llm' : ''}` }, srcLabel(json.text_source)),
        h('span', { class: 'sp' }),
        h('a', { class: 'btn small', href: `/api/reports/${reportSel}?format=json`, target: '_blank', rel: 'noopener' }, 'Data (JSON)'),
        h('a', { class: 'btn small', href: `/api/reports/${reportSel}`, download: `omnisar_report_${reportSel}.md` }, 'Download')),
      body));
  } catch (e) { clear(view, h('div', { class: 'report-text err' }, e.message)); }
}

// ---------------------------------------------------------------- feedback from the offices (admin)
export async function feedback() {
  PV.hide();
  clear(page, inner(h('div', { class: 'loading' }, '…')));
  let r;
  try { r = await api.get('/api/feedback'); } catch (e) { clear(page, fail(e)); return; }
  const n = (v) => h('td', { class: 'n' }, v ? String(v) : h('span', { class: 'muted' }, '0'));
  clear(page, inner(
    h('h1', {}, 'Feedback'),
    h('h2', { class: 'sub-h' }, 'Offices'),
    h('div', { class: 'tbl-wrap' }, h('table', { class: 'tbl' },
      h('thead', {}, h('tr', {}, ['Office', 'Tickets', 'Open', 'Overdue', 'Acknowledged', 'Confirmed', 'False alarm', 'Not actionable', 'Days to acknowledge']
        .map((c, i) => h('th', { class: i ? 'n' : '' }, c)))),
      h('tbody', {}, r.offices.map((o) => h('tr', {},
        h('td', { class: 'wrap' }, o.office, h('div', { class: 'hint' }, ZONE_NAMES[o.zone_type] || o.zone_type)),
        n(o.tickets), n(o.open), h('td', { class: `n${o.overdue ? ' late' : ''}` }, String(o.overdue)),
        n(o.acknowledged), n(o.inspected_confirmed), n(o.inspected_false), n(o.not_actionable),
        h('td', { class: 'n' }, o.median_days_to_acknowledge === null ? h('span', { class: 'muted' }, '–') : String(o.median_days_to_acknowledge))))))),
    h('h2', { class: 'sub-h' }, 'Moves and notes', h('span', { class: 'muted' }, ` · ${r.events_total}`)),
    h('div', { class: 'tbl-wrap' }, h('table', { class: 'tbl' },
      h('thead', {}, h('tr', {}, ['When', 'Office', 'Ticket', 'Move', 'Note'].map((c) => h('th', {}, c)))),
      h('tbody', {}, r.events.length ? r.events.map((e) => rowFor('ticket', e.ticket_id, e.alert_id, { office: e.assigned_to },
        h('td', { style: { whiteSpace: 'nowrap' } }, fmtDateTime(e.at)),
        h('td', { class: 'wrap' }, e.assigned_to),
        h('td', {}, h('div', { class: 'mono' }, e.ticket_id), h('div', { class: 'hint' }, tierDot(e.tier), ' ', TYPE_NAMES[e.alert_type])),
        h('td', { style: { whiteSpace: 'nowrap' } }, `${STATUS_NAMES[e.from_status] || e.from_status} → ${STATUS_NAMES[e.to_status] || e.to_status}`),
        h('td', { class: 'wrap' }, (e.note || '').replace(ROLE_TAG, '') || h('span', { class: 'muted' }, '–'))))
        : h('tr', {}, h('td', { colspan: 5, class: 'muted' }, 'No moves yet')))))));
}

// ---------------------------------------------------------------- zones and rules (admin)
/** Zones changed: the map's zone layer, the office list, alert statuses and the badge follow. */
async function zonesMoved() {
  M.zonesChanged();
  await app.refreshOffices();
  await M.refreshAlerts();
  app.refreshBadge();
}
function dialog(title, body, saveLabel, onSave, { onCancel } = {}) {
  const err = h('div', { class: 'err', hidden: true });
  const back = document.getElementById('dialog');
  const close = () => { back.hidden = true; clear(back); };
  const save = h('button', { class: 'btn primary', onclick: async () => {
    save.disabled = true;
    err.hidden = true;
    try { await onSave(); close(); } catch (e) { err.textContent = e.message; err.hidden = false; save.disabled = false; }
  } }, saveLabel);
  clear(back, h('div', { class: 'dialog', role: 'dialog', 'aria-modal': 'true' }, h('h3', {}, title), body, err,
    h('div', { class: 'acts' }, h('button', { class: 'btn', onclick: () => { close(); onCancel?.(); } }, 'Cancel'), save)));
  back.hidden = false;
  back.onclick = (e) => { if (e.target === back) { close(); onCancel?.(); } };
  back.querySelector('input, select')?.focus();
}

async function drawZone() {
  app.showScreen('map');
  const geom = await M.drawPolygon();
  if (!geom) { app.showScreen('zones'); return; }
  const type = h('select', { class: 'field' }, ZONE_TYPES.map((t) => h('option', { value: t }, ZONE_NAMES[t])));
  const name = h('input', { class: 'field', maxlength: 60, placeholder: 'Name, e.g. Sector G-13' });
  const owner = h('input', { class: 'field', maxlength: 60, placeholder: 'Office, e.g. Golra Police Station' });
  dialog('New zone', h('div', { class: 'form' }, h('label', {}, 'Type', type), h('label', {}, 'Name', name), h('label', {}, 'Office', owner)),
    'Save zone', async () => {
      await api.send('POST', '/api/zones', { zone_type: type.value, name: name.value, owner: owner.value, geometry: geom });
      await zonesMoved();
      app.showScreen('zones');
    }, { onCancel: () => app.showScreen('zones') });
}

function editZone(p) {
  const name = h('input', { class: 'field', maxlength: 60, value: p.name });
  const owner = h('input', { class: 'field', maxlength: 60, value: p.owner });
  dialog(`Edit ${p.zone_id}`, h('div', { class: 'form' }, h('label', {}, 'Name', name), h('label', {}, 'Office', owner)), 'Save', async () => {
    await api.send('PATCH', `/api/zones/${encodeURIComponent(p.zone_id)}`, { name: name.value, owner: owner.value });
    await zonesMoved();
    zones();
  });
}

const MAX_BOUNDARY_FILE = 10 * 1024 * 1024;
const PLURAL = { forest_beat: 'forest beats', cda_control: 'CDA building control zones', police_area: 'police areas' };
const plural = (types) => types.map((t) => PLURAL[t] || t).join(', ');
function uploadZones() {
  const input = h('input', { type: 'file', accept: '.geojson,.json,application/geo+json,application/json', hidden: true });
  input.onchange = async () => {
    const f = input.files[0];
    if (!f) return;
    let gj, problem = null;
    if (f.size > MAX_BOUNDARY_FILE) problem = 'File larger than 10 MB';
    else {
      try { gj = JSON.parse(await f.text()); } catch { problem = 'Not a JSON file'; }
      if (!problem && (gj?.type !== 'FeatureCollection' || !Array.isArray(gj.features))) problem = 'Expected a GeoJSON FeatureCollection';
    }
    const types = {};
    for (const ft of problem ? [] : gj.features) { const t = ft?.properties?.zone_type; types[t] = (types[t] || 0) + 1; }
    const known = Object.keys(types).filter((t) => ZONE_TYPES.includes(t));
    const replace = h('input', { type: 'checkbox' });
    const body = h('div', {},
      h('dl', { class: 'facts' },
        h('dt', {}, 'File'), h('dd', { class: 'wrap' }, f.name),
        h('dt', {}, 'Zones'), h('dd', {}, problem ? '–' : String(gj.features.length)),
        problem ? null : Object.entries(types).map(([t, n]) => [h('dt', {}, ZONE_NAMES[t] || String(t)), h('dd', {}, String(n))])),
      problem ? h('div', { class: 'err' }, problem)
        : known.length ? h('label', { class: 'check' }, replace, `Replace the illustrative ${plural(known)}`) : null,
      h('div', { class: 'hint' }, 'Properties per zone: zone_type, name, owner. Coordinates in degrees (EPSG:4326).'));
    dialog('Upload boundaries', body, 'Upload', async () => {
      if (problem) throw new Error(problem);
      const out = await api.send('POST', '/api/zones/upload', { geojson: gj, replace: replace.checked, file_name: f.name });
      await zonesMoved();
      zones(`${out.zone_ids.length} zones added`);
    });
  };
  input.click();
}

async function restoreZones(types) {
  const ok = await confirmDialog(`Use the illustrative ${plural(types)} again?`,
    'They route alerts again wherever no drawn or uploaded zone covers them.', 'Restore');
  if (!ok) return;
  try {
    await api.send('POST', '/api/zones/restore', { zone_types: types });
    await zonesMoved();
    zones();
  } catch (e) { zones(null, e.message); }
}

async function setGate(on) {
  try {
    await api.send('PUT', '/api/settings/approval', { on });
    app.rules = await api.get('/api/rules');
    zones();
  } catch (e) { zones(null, e.message); }
}

export async function zones(flash = null, problem = null) {
  PV.hide();
  clear(page, inner(h('div', { class: 'loading' }, '…')));
  let z, rules;
  try { [z, rules] = await Promise.all([api.get('/api/zones'), api.get('/api/rules')]); } catch (e) { clear(page, fail(e)); return; }
  const offices = (route) => route.map((z) => t(ZONE_NAMES[z] || z)).join(' + ');
  const remove = async (p) => {
    const ok = await confirmDialog(`Remove ${p.name}?`, 'Tickets nobody has acted on go to the zone that owns the alert now.', 'Remove');
    if (!ok) return;
    try {
      await api.send('DELETE', `/api/zones/${encodeURIComponent(p.zone_id)}`);
      await zonesMoved();
      zones();
    } catch (e) { zones(null, e.message); }
  };
  const construction = rules.construction_routing === 'promoted' ? 'only when the admin promotes them' : 'by tier';
  const replaced = rules.replaced_zone_types || [];
  const origin = (p) => {
    if (!p.editable) return h('span', { class: 'hint', title: 'config/zones.geojson (OpenStreetMap)' }, 'OSM');
    if (p.added?.startsWith('upload')) return h('span', { class: 'hint', title: p.added.replace(/^upload:\s*/, '') }, 'Uploaded');
    return h('span', { class: 'hint' }, 'Drawn');
  };
  const gate = h('input', { type: 'checkbox', role: 'switch', checked: !!rules.require_admin_approval,
    'aria-label': 'Approval gate', onchange: (e) => setGate(e.target.checked) });
  clear(page, inner(
    h('h1', {}, 'Zones'),
    h('div', { class: 'bar' }, h('button', { class: 'btn primary', onclick: drawZone }, 'Draw a zone'),
      h('button', { class: 'btn', onclick: uploadZones }, icon('upload'), 'Upload boundaries'),
      h('span', { class: 'sp' }), h('span', { class: 'muted' }, `${z.features.length} zones`)),
    flash ? h('div', { class: 'flag ok' }, flash) : null,
    problem ? h('div', { class: 'err', style: { marginBottom: '10px' } }, problem) : null,
    replaced.length ? h('div', { class: 'flag' }, `Illustrative ${plural(replaced)} replaced by uploaded boundaries · `,
      h('button', { class: 'linkbtn', onclick: () => restoreZones(replaced) }, 'Use them again')) : null,
    h('div', { class: 'cols' },
      h('div', { class: 'tbl-wrap' }, h('table', { class: 'tbl' },
        h('thead', {}, h('tr', {}, ['Zone', 'Type', 'Name', 'Office', 'Open', ''].map((c, i) => h('th', { class: i === 4 ? 'n' : '' }, c)))),
        h('tbody', {}, z.features.map((f) => {
          const p = f.properties;
          return h('tr', { class: 'click', title: 'Show on the map',
            onclick: async () => { app.showScreen('map'); await M.highlightZone(p.zone_id, p.zone_type); } },
          h('td', { class: 'mono' }, p.zone_id), h('td', {}, ZONE_NAMES[p.zone_type]), h('td', { class: 'wrap' }, p.name),
          h('td', { class: 'wrap muted' }, p.owner), h('td', { class: 'n' }, String(p.open_tickets)),
          h('td', { class: 'n nowrap', onclick: (e) => e.stopPropagation() }, origin(p),
            p.editable ? [iconBtn('edit', 'Edit name and office', () => editZone(p)), iconBtn('trash', 'Remove zone', () => remove(p))] : null));
        })))),
      h('div', { class: 'box' },
        h('section', { class: 'p-sec' }, h('h3', {}, 'Routing'), h('ul', { class: 'list' }, rules.rules.map((r) => h('li', {},
          h('div', { class: 'grow' }, TYPE_NAMES[r.alert_type], r.cause ? h('span', { class: 'muted' }, ` · ${t(r.cause)}`) : null),
          h('div', { class: 'right' }, offices(r.route_to)))))),
        h('section', { class: 'p-sec' }, h('h3', {}, 'Settings'), h('dl', { class: 'facts' },
          h('dt', {}, 'High tier'), h('dd', {}, 'ticket'),
          h('dt', {}, 'Medium tier'), h('dd', {}, 'watchlist'),
          h('dt', {}, 'Construction'), h('dd', {}, construction),
          h('dt', {}, 'Approval gate'), h('dd', {}, h('label', { class: 'switch', title: 'New tickets wait for the admin before an office sees them' },
            gate, h('span', { class: 'track', 'aria-hidden': 'true' }), rules.require_admin_approval ? 'on' : 'off')),
          h('dt', {}, 'Acknowledge in'), h('dd', {}, `${rules.acknowledge_within_days} days`),
          h('dt', {}, 'Note required'), h('dd', {}, rules.require_note_for_outcomes ? 'for outcomes' : 'no')))))));
}

// ---------------------------------------------------------------- method and limits (admin)
export async function method() {
  PV.hide();
  clear(page, inner(h('div', { class: 'loading' }, '…')));
  let m;
  try { m = await api.get('/api/method'); app.method = m; } catch (e) { clear(page, fail(e)); return; }
  const v = m.validation_hansen;
  const fa = m.forest_alerts;
  const ict = m.urban_ict;
  // small rates keep one significant digit (0.0001 -> 0.01%, not 0%)
  const pct = (x) => (x === null || x === undefined ? '–'
    : x > 0 && x < 0.001 ? `${Number((x * 100).toPrecision(1))}%` : `${Math.round(x * 1000) / 10}%`);
  const stat = (val, label) => h('div', { class: 'stat' }, h('div', { class: 'v' }, val), h('div', { class: 'l' }, label));
  const sensorRows = (m.sensors || []);
  const us = ict?.settings || {};
  clear(page, inner(h('div', { class: 'method' },
    h('h1', {}, 'Method and limits'),
    h('section', {}, h('h2', {}, 'How it works'),
      h('p', {}, `Forest: Sentinel-2 compares the clearest November–December scenes of consecutive winters (dNBR ≤ ${fa?.settings?.S2_DNBR_THRESHOLD}, at least ${m.smallest_forest_alert?.pixels} pixels). Radar (Sentinel-1 VH) agrees when the patch drops by ${Math.abs(fa?.settings?.RADAR_AGREE_DB)} dB or more between the same winters, and works through cloud. A NASA FIRMS hotspot within ${fa?.settings?.FIRE_RADIUS_M} m between the two images gives the cause “fire”; otherwise “no fire detected”.`),
      h('p', {}, `Construction: a sustained Sentinel-1 VV rise of ${us.URBAN_RISE_DB} dB or more against the same season of earlier years, after removing the area-wide shift. High tier: peak ≥ ${us.HIGH_TIER_PEAK_DB} dB and bright ≥ ${us.HIGH_TIER_MIN_DAYS} days. Sentinel-2 and building footprints then remove green land, water and existing buildings. Construction alerts reach offices only when the admin promotes them.`)),
    fa ? h('section', {}, h('h2', {}, 'Alerts so far'), h('div', { class: 'stats' },
      stat(String(fa.total_alerts), `forest alerts, ${fa.total_area_ha} ha (park)`),
      stat(String(fa.by_cause?.fire ?? '–'), 'with a fire hotspot'),
      ict ? stat(String(ict.total_alerts), `construction alerts, ICT (${ict.monitored_area_ha} ha)`) : null,
      stat(String(m.construction_promoted), 'construction alerts promoted'))) : null,
    v ? h('section', {}, h('h2', {}, 'Validation against Hansen Global Forest Change'),
      h('p', {}, `Radar-only detector vs ${v.hansen_version}, ${v.window?.[0]}–${v.window?.[1]}, forest inside the OSM park outline.`),
      h('div', { class: 'stats' },
        stat(pct(v.pixels.precision), 'pixel precision'),
        stat(pct(v.pixels.recall), 'pixel recall'),
        stat(pct(v.pixels.false_alarm_rate_on_stable_forest), 'false alarms on stable forest'),
        stat(`${v.patches.hansen_detected_by_us} of ${v.patches.hansen}`, 'Hansen loss patches found'))) : null,
    sensorRows.length ? h('section', {}, h('h2', {}, 'Which sensor sees Hansen loss ', infoTip('Share of Hansen loss pixels flagged at a 1% false-alarm rate on stable forest. Hansen is optical (Landsat), so optical agreeing with it is partly expected.')),
      h('div', { class: 'tbl-wrap' }, h('table', { class: 'tbl' },
        h('thead', {}, h('tr', {}, ['Loss year', 'Sensor', 'Winters', 'Pixels flagged', 'Share', 'Patches touched'].map((c, i) => h('th', { class: i === 4 ? 'n' : '' }, c)))),
        h('tbody', {}, sensorRows.map((r) => h('tr', {}, h('td', {}, String(r.hansen_year)), h('td', {}, r.sensor), h('td', { class: 'muted' }, `${r.before} → ${r.after}`),
          h('td', { class: 'mono' }, r.loss_px_flagged), h('td', { class: 'n' }, pct(r.share_flagged)), h('td', { class: 'mono' }, r.hansen_patches_touched))))))) : null,
    h('section', {}, h('h2', {}, 'Limits'), h('ul', {},
      m.smallest_forest_alert ? h('li', {}, `Smallest forest alert: ${m.smallest_forest_alert.pixels} pixels (${m.smallest_forest_alert.area_ha} ha).`) : null,
      h('li', {}, 'Radar misses most partial canopy loss in Margalla (see the sensor table); it is the all-weather and high-confidence tier.'),
      h('li', {}, 'Zones are illustrative, built from OpenStreetMap; tickets name offices, never people.'),
      h('li', {}, 'An alert is a site to inspect, not proof. Building footprints come from imagery older than most alerts, so a new building may be missing from them.'),
      h('li', {}, 'Sentinel-2 images here are false colour or an index: the stored scenes hold no blue or green band.'))),
    h('section', {}, h('h2', {}, 'Precision so far'),
      m.precision ? h('div', { class: 'stats' }, Object.entries(m.precision).map(([k, d]) => stat(`${d.confirmed} of ${d.inspected}`,
        `${k.replace('/', ', ')} confirmed on inspection${d.inspected >= 10 && d.precision !== null ? ` (${pct(d.precision)})` : ''}`)))
        : h('p', {}, m.precision_message)),
    h('section', {}, h('h2', {}, 'Data sources and licences'), h('ul', {}, m.credits.map((c) => h('li', {}, c)),
      h('li', {}, 'Basemaps: © Stadia Maps, © OpenMapTiles, © OpenStreetMap contributors; Sentinel-2 cloudless 2024 by EOX IT Services GmbH (CC BY-NC-SA 4.0).'))))));
}

// ---------------------------------------------------------------- compare two dates
const CMP = { left: { sensor: 's1', kind: 'VH', day: null }, right: { sensor: 's1', kind: 'VH', day: null }, area: 'park' };
let cmpMaps = [];
export async function compare() {
  PV.hide();
  for (const m of cmpMaps) m.remove();
  cmpMaps = [];
  const cat = app.catalogue || {};
  if (!M.AREAS[CMP.area]) CMP.area = 'park';
  const box = h('div', { class: 'compare' });
  clear(page, box);
  page.style.overflow = 'hidden';
  const sides = ['left', 'right'];
  const kinds = { s1: [['VV', 'Radar VV'], ['VH', 'Radar VH']], s2: [['false_colour', 'Optical false colour'], ['ndvi', 'Optical NDVI']] };
  const dates = (side) => cat[CMP.area]?.[CMP[side].sensor]?.dates || [];
  for (const side of sides) {
    const ds = dates(side);
    if (!CMP[side].day || !ds.includes(CMP[side].day)) CMP[side].day = side === 'left' ? ds[Math.max(0, ds.length - 31)] : ds[ds.length - 1];
  }
  const layers = {};
  const load = async (side, map) => {
    const c = CMP[side];
    if (!c.day) return;
    try {
      const im = await api.image(`/api/imagery/${CMP.area}/${c.sensor}/${c.day}`, { kind: c.kind });
      if (layers[side]) map.removeLayer(layers[side]);
      layers[side] = L.imageOverlay(im.src, im.bounds, { pane: 'imagery', opacity: 1 }).addTo(map);
    } catch (e) { /* the picker shows the date; a failed image leaves the basemap */ }
  };
  sides.forEach((side, k) => {
    const el = h('div', { class: 'map' });
    const pick = h('div', { class: 'pick' });
    box.append(h('div', { class: 'side-map' }, el, pick));
    const map = L.map(el, { zoomControl: k === 1, attributionControl: k === 1, minZoom: 9 });
    map.createPane('imagery').style.zIndex = 350;
    M.basemapFactory.light().addTo(map);
    cmpMaps.push(map);
    const draw = () => {
      const c = CMP[side];
      clear(pick,
        k === 0 ? h('select', { 'aria-label': 'Area', onchange: (e) => { CMP.area = e.target.value; compare(); } },
          Object.entries(M.AREAS).map(([v, l]) => h('option', { value: v, selected: v === CMP.area }, l))) : null,
        h('select', { 'aria-label': 'Layer', onchange: (e) => { const [sn, kd] = e.target.value.split('|'); c.sensor = sn; c.kind = kd; c.day = null; compare(); } },
          Object.entries(kinds).flatMap(([sn, ks]) => ks.map(([kd, l]) => h('option', { value: `${sn}|${kd}`, selected: sn === c.sensor && kd === c.kind }, l)))),
        h('select', { 'aria-label': 'Date', onchange: (e) => { c.day = e.target.value; load(side, map); } },
          dates(side).map((d) => h('option', { value: d, selected: d === c.day }, fmtDate(d)))));
    };
    draw();
    load(side, map);
  });
  const [a, b] = cmpMaps;
  const box0 = app.meta?.place_buttons?.[CMP.area === 'park' ? 'margalla' : 'ict'];
  for (const m of cmpMaps) {
    if (box0) m.fitBounds([[box0[1], box0[0]], [box0[3], box0[2]]]);
    else m.setView([33.7, 73.05], 12);
  }
  let syncing = false;
  const sync = (from, to) => () => { if (syncing) return; syncing = true; to.setView(from.getCenter(), from.getZoom(), { animate: false }); syncing = false; };
  a.on('move', sync(a, b));
  b.on('move', sync(b, a));
}
export function leaveCompare() {
  for (const m of cmpMaps) m.remove();
  cmpMaps = [];
  page.style.overflow = '';
}
