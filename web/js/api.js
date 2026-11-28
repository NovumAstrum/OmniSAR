// Every number and object the page shows comes through here (spec: "Numbers come from the API").

// demo identity: a role, and for an office role its zone (one police station's area, one beat)
let role = 'admin';
let zone = '';
try {
  role = localStorage.getItem('omnisar.role') || 'admin';
  zone = localStorage.getItem('omnisar.zone') || '';
} catch { /* storage may be blocked */ }
if (role === 'analyst') role = 'admin';

export const getRole = () => role;
export const getZone = () => (role === 'admin' ? '' : zone);
export function setRole(r, z = '') {
  role = r;
  zone = r === 'admin' ? '' : z;
  try { localStorage.setItem('omnisar.role', role); localStorage.setItem('omnisar.zone', zone); } catch { /* ignore */ }
}
const who = () => (getZone() ? { 'X-Role': role, 'X-Zone': getZone() } : { 'X-Role': role });

function url(path, params) {
  const u = new URL(path, location.origin);
  for (const [k, v] of Object.entries(params || {})) {
    if (v !== null && v !== undefined && v !== '' && v !== false) u.searchParams.set(k, v);
  }
  return u;
}

async function fail(r) {
  let msg = `${r.status} ${r.statusText}`;
  try {
    const j = await r.json();
    if (j.detail) msg = typeof j.detail === 'string' ? j.detail : j.detail.map((d) => d.msg).join('; ');
  } catch { /* not JSON */ }
  const e = new Error(msg);
  e.status = r.status;
  throw e;
}

export async function get(path, params, opts = {}) {
  const r = await fetch(url(path, params), { headers: who(), signal: opts.signal });
  if (!r.ok) await fail(r);
  return r.headers.get('content-type')?.includes('json') ? r.json() : r.text();
}

export async function send(method, path, body) {
  const r = await fetch(url(path), {
    method,
    headers: { ...who(), 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!r.ok) await fail(r);
  return r.json();
}

/** A link the browser opens itself (download, <img>, new tab): it cannot send headers, so the
 * demo role and office go in the query string. */
export function href(path, params) {
  return url(path, { ...params, role: getRole(), zone: getZone() || null }).toString();
}

/** A map image: {src (object URL), bounds [[s, w], [n, e]], meta (X-Meta header, if any)}. */
export async function image(path, params, opts = {}) {
  const r = await fetch(url(path, params), { headers: who(), signal: opts.signal });
  if (!r.ok) await fail(r);
  const bounds = JSON.parse(r.headers.get('X-Bounds'));
  const meta = r.headers.get('X-Meta') ? JSON.parse(r.headers.get('X-Meta')) : null;
  return { src: URL.createObjectURL(await r.blob()), bounds, meta };
}
