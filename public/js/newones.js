/*
 * newones.js — what is NEW for the logged-in operator, judged from THEIR OWN
 * QSO log: a new country (DXCC), a country not yet worked on this band
 * (PASMO/BAND), or - optional, off by default - a new station (NOWA/NEW).
 * Used by Band Activity (wsjtx.js), the DX cluster list (dxcluster.js) and
 * the log statistics (stats.js). Deliberately NOT shown on the waterfalls.
 */
window.NewOnes = (function () {
'use strict';

// ── Callsign -> DXCC entity (cty_data.js) ───────────────────────────────────
const _prefix = new Map(), _exact = new Map();
(window.CTY_DATA || []).forEach(([name, main, cont, pfx, exact]) => {
  const e = { name, main, cont };
  pfx.split(' ').forEach(p => p && _prefix.set(p, e));
  exact.split(' ').forEach(c => c && _exact.set(c, e));
});
const _OP_SUFFIX = new Set(['P', 'M', 'QRP', 'QRPP', 'A', 'LH', 'R', 'B', 'J', 'PM']);

function _byPrefix(s) {
  // KG4xx (two-letter suffix) = Guantanamo Bay, any other KG4 = USA
  if (/^KG4/.test(s) && !/^KG4[A-Z]{2}$/.test(s)) return _prefix.get('K') || null;
  for (let n = Math.min(s.length, 6); n > 0; n--) {
    const e = _prefix.get(s.slice(0, n));
    if (e) return e;
  }
  return null;
}

function _resolve(call) {
  if (!/^[A-Z0-9/]+$/.test(call)) return null;          // hashed <...>, text
  if (_exact.has(call)) return _exact.get(call);
  let parts = call.split('/').filter(Boolean);
  if (parts.includes('MM') || parts.includes('AM')) return null;   // at sea / in the air
  parts = parts.filter((p, i) => i === 0 || !_OP_SUFFIX.has(p));
  if (parts.length === 2 && /^\d$/.test(parts[1])) {    // UA1ABC/9, EA1ABC/8
    parts = [parts[0].replace(/\d(?=[A-Z]*$)/, parts[1])];
  }
  if (parts.length === 1) return _exact.get(parts[0]) || _byPrefix(parts[0]);
  if (!parts.length) return null;
  // "W1/DL3ABC" or "SP1ABC/W1": the shorter part is where the station is
  const [a, b] = parts;
  const loc = b.length < a.length ? b : a, home = loc === a ? b : a;
  return _byPrefix(loc) || _byPrefix(home);
}

const _cache = new Map();
function entity(call) {
  const c = String(call || '').trim().toUpperCase();
  if (!c) return null;
  if (!_cache.has(c)) {
    if (_cache.size > 20000) _cache.clear();
    _cache.set(c, _resolve(c));
  }
  return _cache.get(c);
}

// ── The operator's own log ──────────────────────────────────────────────────
let _ready = false;             // no badges until the log is loaded and non-empty
let _dxcc = new Set(), _dxccBand = new Set(), _callBand = new Set();
let _sig = '';

function _put(call, band) {
  const c = String(call || '').toUpperCase(), b = String(band || '').toUpperCase();
  if (!c) return;
  _callBand.add(c + '|' + b);
  const e = entity(c);
  if (e) { _dxcc.add(e.main); _dxccBand.add(e.main + '|' + b); }
}

async function load() {
  try {
    const token = localStorage.getItem('token') || '';
    const r = await fetch('/api/qsolog/calls?mine=1', {
      headers: token ? { 'Authorization': `Bearer ${token}` } : {},
    });
    if (!r.ok) return;
    const calls = (await r.json()).calls || [];
    _dxcc = new Set(); _dxccBand = new Set(); _callBand = new Set();
    calls.forEach(q => _put(q.call, q.band));
    _ready = calls.length > 0;
    const sig = _dxcc.size + '/' + _dxccBand.size + '/' + _callBand.size;
    if (sig !== _sig) { _sig = sig; _refresh(); }
  } catch (e) {}
}

// A QSO logged just now - don't wait for the next load()
function add(call, band) { _ready = true; _put(call, band); window.DXCluster?.renderSpots?.(); }

let _showCall = localStorage.getItem('newones_call') === '1';
function setShowCall(on) {
  _showCall = !!on;
  localStorage.setItem('newones_call', on ? '1' : '0');
  _refresh();
}
function _refresh() {
  window.WSJTX?.rerender?.();
  window.DXCluster?.renderSpots?.();
}

// 'dxcc' | 'band' | 'call' | null
function status(call, band) {
  if (!_ready) return null;
  const e = entity(call), b = String(band || '').toUpperCase();
  if (!e) return null;
  if (!_dxcc.has(e.main)) return 'dxcc';
  if (!b) return null;
  if (!_dxccBand.has(e.main + '|' + b)) return 'band';
  if (_showCall && !_callBand.has(String(call).toUpperCase() + '|' + b)) return 'call';
  return null;
}

const _COLOR = { dxcc: '#a21caf', band: '#1d4ed8', call: '#475569' };
function badgeFor(st, title) {
  if (!st) return '';
  const t = String(title || '').replace(/[&<>"]/g, c => `&#${c.charCodeAt(0)};`);
  return `<span class="new-badge" title="${t}" style="display:inline-block;background:${_COLOR[st]};color:#fff;`
    + 'font-family:var(--mono);font-size:8px;font-weight:700;line-height:12px;padding:0 3px;border-radius:2px;'
    + `margin-right:3px;letter-spacing:0;text-decoration:none;vertical-align:middle;">${I18n.t('new_badge_' + st)}</span>`;
}
function badge(call, band) {
  const st = status(call, band);
  if (!st) return '';
  return badgeFor(st, I18n.t('new_title_' + st).replace('{country}', entity(call).name).replace('{band}', band || ''));
}

// Legend rows (FT8 tab) - filled here so the look stays in one place
function _legend() {
  document.querySelectorAll('[data-new-legend]').forEach(el => { el.innerHTML = badgeFor(el.dataset.newLegend); });
  const cb = document.getElementById('new-show-call');
  if (cb) cb.checked = _showCall;
}
document.addEventListener('DOMContentLoaded', _legend);
window.addEventListener('app:ready', load);   // logged in - then every 60 s from wsjtx.js
// Language switched (i18n.js sets <html lang>): redraw the badge texts
new MutationObserver(() => { _legend(); _refresh(); })
  .observe(document.documentElement, { attributes: true, attributeFilter: ['lang'] });

return { entity, status, badge, load, add, setShowCall };
})();
