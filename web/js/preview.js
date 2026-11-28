// Hover card for list rows (tickets, watchlist, feedback, reports): the alert's outline on a small
// map plus its key facts, so a row can be judged without leaving the list. Like Wikipedia's page
// previews, it stays open while the pointer is on it (a short grace period covers the way from the
// row to the card), and a click on it opens the row.
import * as api from './api.js';
import { h, clear, fmtDate, TYPE_NAMES, STATUS_NAMES } from './util.js';

const COL = { high: '#C93434', medium: '#D4920A' };
const cache = new Map();
let card, info, mapEl, mini, shape, showTimer, hideTimer, owner = null, currentId = null;
const SHOW_MS = 280, HIDE_MS = 250;

function ensure() {
  if (card) return;
  mapEl = h('div', { class: 'pv-map' });
  info = h('div', { class: 'pv-info' });
  card = h('div', { class: 'preview', hidden: true, 'aria-hidden': 'true' }, mapEl, info);
  document.body.append(card);
  mini = L.map(mapEl, { zoomControl: false, attributionControl: false, dragging: false, scrollWheelZoom: false,
    doubleClickZoom: false, boxZoom: false, keyboard: false, touchZoom: false });
  const style = document.documentElement.dataset.theme === 'dark' ? 'alidade_smooth_dark' : 'alidade_smooth';
  L.tileLayer(`https://tiles.stadiamaps.com/tiles/${style}/{z}/{x}/{y}{r}.png`, { maxZoom: 20 }).addTo(mini);
  mini.setView([33.69, 73.05], 11);
  card.addEventListener('mouseenter', () => clearTimeout(hideTimer));
  card.addEventListener('mouseleave', later);
  card.addEventListener('click', () => { const row = owner; hide(); row?.click(); });
  window.addEventListener('scroll', hide, true);
}
/** Hide after the grace period, unless the pointer reaches the card or a row first. */
function later() {
  clearTimeout(showTimer);
  clearTimeout(hideTimer);
  hideTimer = setTimeout(hide, HIDE_MS);
}

function place(x, y) {
  const w = 300, hgt = 290, gap = 16;
  let left = x + gap, top = y + gap;
  if (left + w > window.innerWidth - 8) left = Math.max(8, x - w - gap);
  if (top + hgt > window.innerHeight - 8) top = Math.max(8, y - hgt - gap);
  card.style.left = `${left}px`;
  card.style.top = `${top}px`;
}

async function show(id, extra, x, y) {
  ensure();
  currentId = id;
  place(x, y);
  card.hidden = false;
  mini.invalidateSize();
  clear(info, h('div', { class: 'muted' }, '…'));
  let d = cache.get(id);
  if (!d) {
    try { d = await api.get(`/api/alerts/${encodeURIComponent(id)}`); cache.set(id, d); } catch (e) {
      if (currentId === id) clear(info, h('div', { class: 'err' }, e.message));
      return;
    }
  }
  if (currentId !== id) return;
  const p = d.properties;
  if (shape) mini.removeLayer(shape);
  shape = L.geoJSON(d, { style: () => ({ color: COL[p.tier], weight: 2, fillColor: COL[p.tier], fillOpacity: 0.25 }) }).addTo(mini);
  mini.invalidateSize();
  mini.fitBounds(shape.getBounds(), { padding: [24, 24], maxZoom: 16, animate: false });
  const routed = ['open ticket', 'watchlist', 'closed'].includes(p.status);
  clear(info,
    h('div', { class: 'pv-t' }, p.name || p.place || p.alert_id),
    h('div', { class: 'tierline' }, h('span', { class: p.alert_type === 'forest' ? 'dot' : 'sq', style: routed ? { background: `var(--${p.tier})` } : { border: `2px solid var(--${p.tier})` } }),
      h('b', {}, p.tier === 'high' ? 'High' : 'Medium'), h('span', { class: 'sep' }, '·'), TYPE_NAMES[p.alert_type],
      h('span', { class: 'sep' }, '·'), p.cause),
    h('dl', { class: 'facts' },
      h('dt', {}, 'Detected'), h('dd', {}, fmtDate(p.detected)),
      h('dt', {}, 'Area'), h('dd', {}, `${p.area_ha} ha`),
      p.name && p.place ? [h('dt', {}, 'Place'), h('dd', {}, p.place)] : null,
      extra?.status ? [h('dt', {}, 'Ticket'), h('dd', {}, STATUS_NAMES[extra.status] || extra.status)] : null,
      extra?.due ? [h('dt', {}, 'Due'), h('dd', { class: extra.overdue ? 'late' : '' }, fmtDate(extra.due))] : null,
      extra?.office ? [h('dt', {}, 'Office'), h('dd', {}, extra.office)] : null));
}

export function hide() {
  clearTimeout(showTimer);
  clearTimeout(hideTimer);
  currentId = null;
  owner = null;
  if (card) card.hidden = true;
}

/** Show the card for alertId while the pointer rests on el. */
export function attach(el, alertId, extra) {
  let x = 0, y = 0;
  el.addEventListener('mousemove', (e) => { x = e.clientX; y = e.clientY; });
  el.addEventListener('mouseenter', (e) => {
    x = e.clientX; y = e.clientY;
    clearTimeout(hideTimer);
    clearTimeout(showTimer);
    if (owner === el && card && !card.hidden) return;        // back on the row whose card is open
    showTimer = setTimeout(() => { owner = el; show(alertId, extra, x, y); }, SHOW_MS);
  });
  el.addEventListener('mouseleave', later);
  return el;
}
export function forget(id) { cache.delete(id); }
