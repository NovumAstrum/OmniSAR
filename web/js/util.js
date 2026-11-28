// Small DOM and formatting helpers. Data from the API is always inserted as text, never as HTML.
import { t, TRANSLATED_ATTRS } from './i18n.js';

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

/** h('div', {class: 'x', onclick: fn}, 'text', child) -> element. Strings become text nodes
 * (UI labels in Urdu when that language is on: see i18n.js). */
export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'text') el.textContent = v;
    else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
    else if (k === 'dataset') Object.assign(el.dataset, v);
    else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
    else if (v === true) el.setAttribute(k, '');
    else el.setAttribute(k, TRANSLATED_ATTRS.has(k) ? t(v) : v);
  }
  append(el, children);
  return el;
}

export function append(el, children) {
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(t(String(c))));
  }
  return el;
}

export function clear(el, ...children) {
  el.replaceChildren();
  return append(el, children);
}

const SVGNS = 'http://www.w3.org/2000/svg';
export function s(tag, attrs = {}, ...children) {
  const el = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== null && v !== undefined) el.setAttribute(k, v);
  for (const c of children.flat()) if (c !== null && c !== undefined) el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return el;
}

export const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
/** '2024-05-29' or an ISO timestamp -> '29 May 2024' */
export function fmtDate(iso) {
  if (!iso) return '–';
  const [y, m, d] = String(iso).slice(0, 10).split('-').map(Number);
  if (!y) return String(iso);
  return `${d} ${MONTHS[m - 1]} ${y}`;
}
export function fmtMonth(iso) {
  const [y, m] = String(iso).slice(0, 10).split('-').map(Number);
  return `${MONTHS[m - 1]} ${y}`;
}
/** An ISO timestamp -> '28 Nov 2026 11:16' in the viewer's local time (the DB stores UTC). */
export function fmtDateTime(iso) {
  if (!iso) return '–';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getDate()} ${MONTHS[d.getMonth()]} ${d.getFullYear()} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
/** A value from the API, shown as given (the API rounds); null -> '–'. */
export const show = (v, unit = '') => (v === null || v === undefined || v === '' ? '–' : `${v}${unit}`);
export const signed = (v, unit = '') => (v === null || v === undefined ? '–' : `${v > 0 ? '+' : ''}${v}${unit}`);

export function debounce(fn, ms = 200) {
  let t;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}

export const isoDay = (d) => d.toISOString().slice(0, 10);
export const dayNum = (iso) => Date.parse(String(iso).slice(0, 10) + 'T00:00:00Z') / 86400000;
export const numDay = (n) => isoDay(new Date(n * 86400000));

export const ROLE_NAMES = { admin: 'Admin', analyst: 'Admin', forest_beat: 'Forest office', cda_control: 'CDA building control', police_area: 'Police station' };
export const ZONE_NAMES = { forest_beat: 'Forest area', cda_control: 'CDA building control', police_area: 'Police area' };
export const ZONE_TYPES = Object.keys(ZONE_NAMES);
export const STATUS_NAMES = {
  pending_approval: 'Pending approval', new: 'New', acknowledged: 'Acknowledged',
  inspected_confirmed: 'Inspected: confirmed', inspected_false: 'Inspected: false alarm',
  not_actionable: 'Not actionable', resolved: 'Resolved',
};
export const MOVE_LABELS = {
  new: 'Approve and send', acknowledged: 'Acknowledge', inspected_confirmed: 'Inspected: confirmed',
  inspected_false: 'Inspected: false alarm', not_actionable: 'Not actionable', resolved: 'Resolve',
};
export const TYPE_NAMES = { forest: 'Forest loss', construction: 'Construction' };

export function tierDot(tier) {
  return h('span', { class: 'tier' }, h('i', { style: { background: `var(--${tier})` } }), tier);
}

const ID_RE = /\b([FC]-[0-9a-f]{8}|T-[0-9a-f]{8}-(?:\d{3}|A\d{2,}))\b/g;
/** Text with alert / ticket IDs turned into links (onId(id) is called on click). */
export function linkify(text, onId) {
  const out = [];
  let last = 0;
  for (const m of text.matchAll(ID_RE)) {
    out.push(text.slice(last, m.index));
    const id = m[1];
    const kind = id.startsWith('T-') ? 'ticket' : 'alert';
    out.push(h('a', { href: `#${kind}=${id}`, dataset: { kind, id }, onclick: (e) => { if (e.ctrlKey || e.metaKey) return; e.preventDefault(); onId(id, e); } }, id));
    last = m.index + id.length;
  }
  out.push(text.slice(last));
  return out;
}

/** Inline **bold** and _italic_ with ID links, as DOM nodes. */
function inline(text, onId) {
  const out = [];
  const re = /\*\*(.+?)\*\*|(?<![\w])_(.+?)_(?![\w])/g;
  let last = 0;
  for (const m of text.matchAll(re)) {
    out.push(...linkify(text.slice(last, m.index), onId));
    out.push(m[1] !== undefined ? h('strong', {}, linkify(m[1], onId)) : h('em', {}, linkify(m[2], onId)));
    last = m.index + m[0].length;
  }
  out.push(...linkify(text.slice(last), onId));
  return out;
}

/** The report markdown subset (headings, paragraphs, lists, bold, italic) -> DOM, safely. */
export function markdown(md, onId) {
  const root = h('div');
  let list = null;
  let para = [];
  const flush = () => {
    if (para.length) root.append(h('p', {}, inline(para.join(' '), onId)));
    para = [];
  };
  for (const raw of md.split('\n')) {
    const line = raw.trimEnd();
    const head = line.match(/^(#{1,4})\s+(.*)$/);
    const ol = line.match(/^\s*\d+[.)]\s+(.*)$/);
    const ul = line.match(/^\s*[-*]\s+(.*)$/);
    if (!line.trim()) { flush(); list = null; continue; }
    if (head) { flush(); list = null; root.append(h(`h${Math.min(head[1].length + 1, 4)}`, {}, inline(head[2], onId))); continue; }
    if (ol || ul) {
      flush();
      const tag = ol ? 'ol' : 'ul';
      if (!list || list.tagName.toLowerCase() !== tag) { list = h(tag); root.append(list); }
      list.append(h('li', {}, inline((ol || ul)[1], onId)));
      continue;
    }
    list = null;
    para.push(line.trim());
  }
  flush();
  return root;
}

export async function copyText(text, btn) {
  try {
    await navigator.clipboard.writeText(text);
    if (btn && btn.classList.contains('ico')) { btn.classList.add('done'); setTimeout(() => btn.classList.remove('done'), 1200); }
    else if (btn) { const t = btn.textContent; btn.textContent = 'Copied'; setTimeout(() => { btn.textContent = t; }, 1200); }
  } catch {
    window.prompt('Copy:', text);
  }
}

// ---------------------------------------------------------------- icons (24 px stroke icons)
const ICONS = {
  copy: 'M9 9h10v10H9zM5 15V5h10',
  edit: 'M4 20h4L19 9l-4-4L4 16v4ZM13.5 6.5l4 4',
  earth: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Zm-9 9h18M12 3c2.5 2.6 3.8 5.6 3.8 9s-1.3 6.4-3.8 9c-2.5-2.6-3.8-5.6-3.8-9S9.5 5.6 12 3Z',
  route: 'M6 19a2 2 0 1 0 0-4 2 2 0 0 0 0 4ZM18 9a2 2 0 1 0 0-4 2 2 0 0 0 0 4ZM6 15V9a3 3 0 0 1 3-3h6M18 9v6a3 3 0 0 1-3 3H9',
  info: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Zm0 8v5m0-8.5v.5',
  table: 'M4 5h16v14H4zM4 10h16M4 15h16M10 5v14',
  check: 'M5 12l5 5 9-10',
  x: 'M6 6l12 12M18 6 6 18',
  open: 'M14 4h6v6M20 4l-9 9M18 14v6H4V6h6',
  link: 'M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1',
  prev: 'M15 5l-7 7 7 7',
  next: 'M9 5l7 7-7 7',
  download: 'M12 4v11M7 10l5 5 5-5M5 20h14',
  upload: 'M12 20V9M7 14l5-5 5 5M5 4h14',
  camera: 'M4 8h3l2-3h6l2 3h3v11H4zM12 17a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7Z',
  trash: 'M5 7h14M10 7V4h4v3M7 7l1 13h8l1-13',
  moon: 'M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5Z',
  sun: 'M12 16a4 4 0 1 0 0-8 4 4 0 0 0 0 8ZM12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4',
};
export function icon(name) {
  return s('svg', { viewBox: '0 0 24 24', class: 'i', 'aria-hidden': 'true' }, s('path', { d: ICONS[name] }));
}
/** A small icon button with a tooltip (title) as its only label. */
export function iconBtn(name, title, onclick, extra = {}) {
  return h('button', { class: 'ico', title, 'aria-label': title, onclick, ...extra }, icon(name), name === 'copy' || name === 'link' ? icon('check') : null);
}
export function iconLink(name, title, href, extra = {}) {
  return h('a', { class: 'ico', title, 'aria-label': title, href, ...extra }, icon(name));
}
/** An ⓘ with the explanation in its tooltip. */
export const infoTip = (text) => h('span', { class: 'info', title: text, tabindex: 0, 'aria-label': text }, icon('info'));
/** A link that opens this object in the viewer (#alert=ID, #ticket=ID). */
export const objectLink = (kind, id) => `${location.origin}${location.pathname}#${kind}=${encodeURIComponent(id)}`;
export const directionsUrl = (lat, lon) => `https://www.google.com/maps/dir/?api=1&destination=${lat},${lon}`;
