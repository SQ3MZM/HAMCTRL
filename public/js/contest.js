/**
 * contest.js - contests in the browser: choosing and starting one, its state
 * (score, next number), the entry fields, duplicates and saving a contact.
 * Used by the DIGI window (digi.js) and the contest bar. The rules are
 * templates (server: contest.py, contest_templates.py), scoring is done on
 * the server.
 */
window.Contest = (function () {
'use strict';

const _t = (k, v) => Object.entries(v || {}).reduce((s, [a, b]) => s.replace(`{${a}}`, b), I18n.t(k));
const _esc = s => String(s ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const _hdr = () => { const t = localStorage.getItem('token') || ''; return t ? { 'Authorization': `Bearer ${t}` } : {}; };
async function _get(what, params) {
  const r = await fetch('/api/contest' + (what ? '/' + what : '') + '?' + new URLSearchParams(params || {}), { headers: _hdr() });
  const d = await r.json();
  if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`);
  return d;
}
async function _post(body) {
  const r = await fetch('/api/contest', { method: 'POST', headers: { 'Content-Type': 'application/json', ..._hdr() }, body: JSON.stringify(body) });
  const d = await r.json();
  if (!d.ok) throw new Error(d.error || `HTTP ${r.status}`);
  return d;
}
const _toast = (m, l) => window.UI?.showToast?.(m, l);

let _list = null;          // {active, contests, templates, own}
let _state = null;         // state of the open contest

// ── State ───────────────────────────────────────────────────────────────────
function band() { return window.QSOLog?.freqToBand?.(window.AppState?.freq || 0) || ''; }

async function load() {
  try { _list = await _get(''); } catch (e) { return null; }
  if (_list.active) await refresh(); else { _state = null; _changed(); }
  return _list;
}
async function refresh() {
  try { _state = await _get('state', { band: band() }); }
  catch (e) { _state = null; }
  _changed();
  return _state;
}
function _changed() { document.dispatchEvent(new CustomEvent('contest:changed')); }

// ── Entry fields: received exchange without RST ─────────────────────────────
function fieldName(f) { return f.label ? _name(f.label) : _t('ct_f_' + f.k); }
function fields() { return _state ? _state.def.fields.filter(f => f.k !== 'rst') : []; }

/** First required field that is empty in v (some contests need one of two:
 *  a serial number or a state). */
function missing(v) {
  const d = _state?.def, one = d?.one || [];
  return fields().find(f => !v[f.k] && (!f.opt || (f.k === one[0] && !one.some(k => v[k]))));
}

/** Everything needed to save a contact. v = {call, rst_sent, rst_rcvd, nr, loc, ...} */
async function log(v, extra) {
  if (!_state) return { ok: false, error: _t('ct_none') };
  const now = new Date().toISOString().replace(/[-:T]/g, '');
  const f = window.AppState?.freq || 0;
  const q = {
    call: v.call.trim().toUpperCase(), qso_date: now.slice(0, 8), time_on: now.slice(8, 14), time_off: now.slice(8, 14),
    band: band(), mode: window.AppState?.mode || '', freq: f ? (f / 1e6).toFixed(5) : '',
    rst_sent: v.rst_sent || '599', rst_rcvd: v.rst_rcvd || '599',
    srx: (v.nr || '').trim(), gridsquare: (v.loc || '').trim().toUpperCase(),
    contest_id: _state.id, exch: Object.fromEntries(['zone', 'itu', 'state', 'text'].map(k => [k, v[k] || ''])),
    ...(_state.def.serial ? { stx: v.stx || _state.next } : {}), ...extra,
  };
  try {
    const r = await fetch('/api/qsolog', { method: 'POST', headers: { 'Content-Type': 'application/json', ..._hdr() }, body: JSON.stringify(q) });
    const d = await r.json();
    if (d.ok) refresh();
    return d;
  } catch (e) { return { ok: false, error: e.message }; }
}

function check(v) { return _get('check', { band: band(), mode: window.AppState?.mode || '', ...v }); }

// The CQ/ITU zone is filled in from the call (marked data-auto) until the
// operator types their own; an empty or automatic field follows the call.
const _isZone = i => i.dataset.f === 'zone' || i.dataset.f === 'itu';
const _byHand = i => i.value.trim() && !i.dataset.auto;
/** Check a station and fill in its zones. inputs = fields with data-f. */
async function checkFill(call, inputs, extra) {
  inputs = [...inputs];
  const r = await check({ call, ...Object.fromEntries(inputs.map(i => [i.dataset.f, _isZone(i) && !_byHand(i) ? '' : i.value.trim()])), ...extra });
  inputs.filter(_isZone).forEach(i => {
    if (_byHand(i) || !i.isConnected) return;
    i.value = r.fill?.[i.dataset.f] || ''; i._for = call;
    if (i.value) i.dataset.auto = '1'; else delete i.dataset.auto;
  });
  return r;
}
/** Before saving: the zones must belong to this call (typing can be faster than the check). */
async function filled(call, inputs, extra) {
  if ([...inputs].some(i => _isZone(i) && !_byHand(i) && i._for !== call)) { try { await checkFill(call, inputs, extra); } catch (e) {} }
}
document.addEventListener('input', e => { if (e.target.dataset?.auto) delete e.target.dataset.auto; }, true);
/** Copies the fields' state into the fields built anew. */
function keepAuto(from, to) {
  from.forEach(a => { const b = [...to].find(i => i.dataset.f === a.dataset.f); if (b && a.dataset.auto) { b.dataset.auto = '1'; b._for = a._for; } });
}

/** "DUPLICATE" / "new multiplier: ..." for a station just typed in. */
function verdict(r) {
  if (r.dupe) return { level: 'red', text: _t('ct_dupe') };
  const parts = [];
  if (r.new?.length) parts.push(_t('ct_new', { what: r.new.map(k => _t('ct_m_' + k)).join(', ') }));
  if (r.points) parts.push(_t('ct_points', { n: r.points }));
  if (r.km != null) parts.push(`${r.km} km`);
  return { level: r.new?.length ? 'amber' : '', text: parts.join(' · ') };
}

/** Serial numbers are sent with at least three digits. */
function nr(n) { return n ? String(n).padStart(3, '0') : ''; }
function sentExchange(rst) {
  if (!_state) return '';
  const v = { RST: rst || '599', NR: nr(_state.next), LOC: (_state.grid || '').slice(0, 6), ..._state.my };
  return _state.def.sent.replace(/\{(\w+)\}/g, (_, k) => v[k] || '').replace(/\s+/g, ' ').trim();
}

// ── Windows ─────────────────────────────────────────────────────────────────
function _box(id, title, html, width) {
  document.getElementById(id)?.remove();
  const o = document.createElement('div');
  o.id = id; o.className = 'ct-overlay';
  o.innerHTML = `<div class="ct-box" style="width:${width || 560}px"><div class="ct-title"><span>${title}</span>
    <button class="ct-x" data-close>✕</button></div>${html}</div>`;
  o.addEventListener('mousedown', e => { if (e.target === o) o.remove(); });
  o.addEventListener('click', e => { if (e.target.closest('[data-close]')) o.remove(); });
  o.addEventListener('keydown', e => { if (e.key === 'Escape') { e.stopPropagation(); o.remove(); } });
  // The page is scaled to the window width (updateScale) - the box follows
  const z = (document.getElementById('app-scale')?.getBoundingClientRect().width || 1440) / 1440;
  o.firstChild.style.zoom = z; o.firstChild.style.maxHeight = (92 / z) + 'vh'; o.firstChild.style.maxWidth = (94 / z) + 'vw';
  document.body.appendChild(o);
  return o;
}
const $ = (o, s) => o.querySelector(s);

const _GROUPS = ['RTTY', 'DIGI', 'VHF', 'VHF-PL', 'EME', 'HF', 'HF-PL', 'MY'];
// Placeholders of `sent` whose value is typed in once for the whole contest
function _askFor(def) { return [...new Set([...def.sent.matchAll(/\{(\w+)\}/g)].map(m => m[1]))].filter(k => !['RST', 'NR', 'LOC', 'UTC'].includes(k)); }

async function openStart(preferMode) {
  await load();
  if (!_list) return;
  const own = _list.own.map(d => ({ ...d, group: 'MY' })), all = [..._list.templates, ...own];
  const o = _box('ct-start', _t('ct_start_title'), `
    ${_list.contests.length ? `<div class="ct-h">${_t('ct_continue')}</div><div class="ct-list" id="ct-old"></div>` : ''}
    <div class="ct-h">${_t('ct_new_contest')}</div>
    <div class="ct-row"><input id="ct-find" placeholder="${_esc(_t('ct_find'))}" style="flex:1"><select id="ct-group"><option value="">${_t('log_filter_all')}</option>
      ${_GROUPS.filter(g => all.some(d => d.group === g)).map(g => `<option value="${g}">${_t('ct_g_' + g)}</option>`).join('')}</select></div>
    <div class="ct-list" id="ct-tpl" style="height:170px"></div>
    <div id="ct-form"></div>
    <div class="ct-row"><button id="ct-own">${_t('ct_own_btn')}</button><span style="flex:1"></span>
      <button data-close>${_t('ui_cancel')}</button><button class="go" id="ct-go" disabled>${_t('ct_go')}</button></div>`, 620);
  let def = null;
  const list = () => {
    const q = $(o, '#ct-find').value.trim().toLowerCase(), g = $(o, '#ct-group').value;
    const rows = all.filter(d => (!g || d.group === g) && (!q || d.name.toLowerCase().includes(q)));
    $(o, '#ct-tpl').innerHTML = rows.map(d => `<div class="ct-item${d === def ? ' on' : ''}" data-id="${_esc(d.id)}"><span>${_esc(d.name)}</span>
      <i>${d.modes.map(m => ({ PH: 'SSB', RY: 'RTTY', DG: 'DIGI' }[m] || m)).join(' ')}</i>${d.group === 'MY' ? `<button data-edit="${_esc(d.id)}">✎</button>` : ''}</div>`).join('')
      || `<div class="ct-dim">${_t('ct_nothing')}</div>`;
  };
  const u = window.CurrentUser || {};
  const form = () => {
    const ask = _askFor(def);
    $(o, '#ct-form').innerHTML = `<div class="ct-grid">
      <label class="w">${_t('ct_name')}<input id="ct-name" maxlength="60" value="${_esc(def.name)}"></label>
      <label>${_t('ct_mycall')}<input id="ct-call" class="up" maxlength="15" value="${_esc(u.callsign || '')}"></label>
      <label>${_t('ct_mygrid')}<input id="ct-grid" class="up" maxlength="10" value="${_esc(u.locator || '')}"></label>
      ${ask.map(k => `<label>${_esc(_t('ct_my', { what: _name(k) }))}<input class="up" data-my="${_esc(k)}" maxlength="20"></label>`).join('')}</div>
      <div class="ct-dim">${_t('ct_sends')} <b>${_esc(def.sent)}</b>${def.url ? ` · <a href="${_esc(def.url)}" target="_blank" rel="noopener noreferrer">${_t('ct_rules')}</a>` : ''}${
        def.checked ? ` · ${_t('ct_checked', { date: _esc(def.checked) })}` : ''}</div>${
        def.group !== 'MY' && !def.checked ? `<div class="ct-dim" style="color:var(--amber)">${_t('ct_unchecked')}</div>` : ''}${
        def.approx ? `<div class="ct-dim">${_t('ct_approx')}</div>` : ''}`;
    $(o, '#ct-go').disabled = false;
  };
  $(o, '#ct-find').oninput = $(o, '#ct-group').onchange = list;
  $(o, '#ct-tpl').onclick = e => {
    const ed = e.target.closest('[data-edit]'), it = e.target.closest('[data-id]');
    if (ed) { o.remove(); return openTemplate(own.find(d => d.id === ed.dataset.edit)); }
    if (it) { def = all.find(d => d.id === it.dataset.id); list(); form(); }
  };
  $(o, '#ct-own').onclick = () => { o.remove(); openTemplate(def ? { ...def, id: '', name: def.name + ' 2' } : null); };
  if (preferMode && _GROUPS.includes(preferMode) && all.some(d => d.group === preferMode)) $(o, '#ct-group').value = preferMode;
  list();
  if ($(o, '#ct-old')) {
    $(o, '#ct-old').innerHTML = _list.contests.slice(0, 30).map(c => `<div class="ct-item${c.ended ? '' : ' on'}" data-id="${_esc(c.id)}"><span>${_esc(c.name)}</span>
      <i>${day(c)} · ${_esc(c.call)} · ${c.qsos} QSO</i><button data-del="${_esc(c.id)}" title="${_esc(_t('common_delete_btn'))}">✕</button></div>`).join('');
    $(o, '#ct-old').onclick = async e => {
      const del = e.target.closest('[data-del]'), it = e.target.closest('[data-id]');
      try {
        if (del && _list.contests.find(c => c.id === del.dataset.del)?.qsos) { const c = _list.contests.find(x => x.id === del.dataset.del); o.remove(); return remove(c, () => openStart(preferMode)); }
        if (del) { await _post({ action: 'delete', id: del.dataset.del }); o.remove(); return openStart(preferMode); }
        if (it) { await _post({ action: 'set', id: it.dataset.id, open: true }); o.remove(); await load(); _toast(_t('ct_continued', { name: _state?.name || '' })); }
      } catch (err) { _toast('✗ ' + err.message, 'error'); }
    };
  }
  $(o, '#ct-go').onclick = async () => {
    const my = {};
    for (const i of o.querySelectorAll('[data-my]')) {
      if (!i.value.trim()) { i.focus(); return _toast(_t('ct_fill', { what: _name(i.dataset.my) }), 'error'); }
      my[i.dataset.my] = i.value.trim();
    }
    if (def.fields.some(f => f.k === 'loc') && !$(o, '#ct-grid').value.trim()) { $(o, '#ct-grid').focus(); return _toast(_t('ct_fill', { what: _t('ct_mygrid') }), 'error'); }
    try {
      await _post({ action: 'start', def, name: $(o, '#ct-name').value, call: $(o, '#ct-call').value, grid: $(o, '#ct-grid').value, my });
      o.remove(); await load(); _toast(_t('ct_started', { name: _state?.name || '' }));
    } catch (e) { _toast('✗ ' + e.message, 'error'); }
  };
  $(o, '#ct-find').focus();
}
function _name(k) { const t = I18n.t('ct_f_' + k.toLowerCase()); return t.startsWith('ct_f_') ? k : t; }

async function end() {
  if (!_state || !await window.UI?.confirmModal(_t('ct_end_q', { name: _state.name }), { okLabel: _t('ct_end') })) return;
  try { await _post({ action: 'set', id: _state.id, open: false }); await load(); } catch (e) { _toast('✗ ' + e.message, 'error'); }
}

// ── Own template ────────────────────────────────────────────────────────────
const _BANDS = ['160m', '80m', '40m', '20m', '15m', '10m', '6m', '4m', '2m', '70cm', '23cm', '13cm', '9cm', '6cm', '3cm', '1.2cm'];
function openTemplate(d) {
  d = d || { id: '', name: '', cabrillo: '', bands: ['80m', '40m', '20m', '15m', '10m'], modes: ['RY'], fields: [{ k: 'rst' }, { k: 'nr' }], sent: '{RST} {NR}',
    points: [{ if: {}, p: 1 }], mult: [{ by: 'dxcc', per: 'band' }], bonus: [], dupe: 'band', serial: 'all', total: 'all' };
  const chk = (n, v, on, l) => `<label class="ct-c"><input type="checkbox" name="${n}" value="${v}" ${on ? 'checked' : ''}>${l || v}</label>`;
  const opt = (a, v) => a.map(([k, l]) => `<option value="${k}" ${k === v ? 'selected' : ''}>${l}</option>`).join('');
  const per = [['band', _t('ct_per_band')], ['bandmode', _t('ct_per_bandmode')], ['once', _t('ct_per_once')]];
  const by = ['', 'dxcc', 'cont', 'wpx', 'area', 'grid2', 'grid4', 'zone', 'itu', 'state', 'text'].map(k => [k, k ? _t('ct_m_' + k) : '—']);
  // Points: per km, or up to three numbers by country / continent
  const km = d.points.find(r => r.km), pt = c => d.points.find(r => r.p != null && (c ? r.if?.[c] : !Object.keys(r.if || {}).length))?.p;
  const plain = pt() ?? 1, bonus = d.bonus?.[0];
  const simple = d.points.every(r => (!r.km || r.km === 'plus1') && Object.keys(r.if || {}).every(k => k === 'same_dxcc' || k === 'same_cont')) && (d.bonus || []).length < 2 && (d.mult || []).length < 4 && [...(d.mult || []), ...(d.bonus || [])].every(m => Object.keys(m).every(k => ['by', 'per', 'p'].includes(k)));
  const o = _box('ct-tpl-ed', _t('ct_own_title'), `<div class="ct-grid">
    <label class="w">${_t('ct_tpl_name')}<input id="te-name" maxlength="60" value="${_esc(d.name)}"></label>
    <label class="w">${_t('ct_cabrillo')}<input id="te-cab" class="up" maxlength="40" value="${_esc(d.cabrillo || '')}" placeholder="ARRL-RTTY"></label></div>
    <div class="ct-h">${_t('ct_bands')}</div><div class="ct-cs">${_BANDS.map(b => chk('band', b, d.bands.includes(b))).join('')}</div>
    <div class="ct-h">${_t('ct_modes')}</div><div class="ct-cs">${[['CW', 'CW'], ['PH', 'SSB/FM'], ['RY', 'RTTY'], ['DG', 'FT8/PSK/JTTY']].map(([v, l]) => chk('mode', v, d.modes.includes(v), l)).join('')}</div>
    <div class="ct-h">${_t('ct_rcvd')}</div><div class="ct-cs">${['rst', 'nr', 'loc', 'zone', 'itu', 'state', 'text'].map(k => chk('field', k, d.fields.some(f => f.k === k), _t('ct_f_' + k))).join('')}</div>
    <div class="ct-grid" style="margin-top:8px">
    <label class="w">${_t('ct_sent')}<input id="te-sent" class="up" maxlength="60" value="${_esc(d.sent)}"></label>
    <label>${_t('ct_serial')}<select id="te-ser">${opt([['', _t('ct_ser_no')], ['all', _t('ct_ser_all')], ['band', _t('ct_ser_band')]], d.serial)}</select></label>
    <label>${_t('ct_dupes')}<select id="te-dupe">${opt(per, d.dupe)}</select></label></div>
    ${simple ? '' : `<div class="ct-dim" style="color:var(--amber)">${_t('ct_keep_rules')}</div>`}
    <div id="te-score" ${simple ? '' : 'style="display:none"'}><div class="ct-h">${_t('ct_scoring')}</div><div class="ct-grid g4">
    <label>${_t('ct_pt_how')}<select id="te-how">${opt([['p', _t('ct_pt_qso')], ['km', _t('ct_pt_km')]], km ? 'km' : 'p')}</select></label>
    <label>${_t('ct_pt_dxcc')}<input id="te-p1" type="number" min="0" value="${pt('same_dxcc') ?? plain}"></label>
    <label>${_t('ct_pt_cont')}<input id="te-p2" type="number" min="0" value="${pt('same_cont') ?? plain}"></label>
    <label>${_t('ct_pt_dx')}<input id="te-p3" type="number" min="0" value="${plain}"></label></div>
    <div class="ct-grid g4">${[0, 1, 2].map(i => `<label>${_t('ct_mult')} ${i + 1}<select data-by="${i}">${opt(by, d.mult?.[i]?.by || '')}</select><select data-per="${i}">${opt(per, d.mult?.[i]?.per || 'band')}</select></label>`).join('')}
    <label>${_t('ct_bonus')}<select id="te-bby">${opt(by, bonus?.by || '')}</select><input id="te-bp" type="number" min="0" value="${bonus?.p ?? 500}"></label></div></div>
    <div class="ct-row">${d.id ? `<button id="te-del">${_t('common_delete_btn')}</button>` : ''}<span style="flex:1"></span><button data-close>${_t('ui_cancel')}</button><button class="go" id="te-save">${_t('settings_save_btn')}</button></div>`, 640);
  const vals = n => [...o.querySelectorAll(`[name="${n}"]:checked`)].map(x => x.value);
  $(o, '#te-save').onclick = async () => {
    const num = s => parseInt($(o, s).value) || 0;
    const def = { ...d, name: $(o, '#te-name').value.trim(), cabrillo: $(o, '#te-cab').value, bands: vals('band'), modes: vals('mode'),
      fields: vals('field').map(k => d.fields.find(f => f.k === k) || { k }), sent: $(o, '#te-sent').value, serial: $(o, '#te-ser').value, dupe: $(o, '#te-dupe').value };
    if (simple) {
      const [a, b, c] = ['#te-p1', '#te-p2', '#te-p3'].map(num);
      def.points = $(o, '#te-how').value === 'km' ? [{ if: {}, km: 'plus1' }] : [{ if: { same_dxcc: true }, p: a }, { if: { same_cont: true }, p: b }, { if: {}, p: c }];
      def.mult = [0, 1, 2].map(i => ({ by: $(o, `[data-by="${i}"]`).value, per: $(o, `[data-per="${i}"]`).value })).filter(m => m.by);
      def.bonus = $(o, '#te-bby').value ? [{ by: $(o, '#te-bby').value, per: 'band', p: num('#te-bp') }] : [];
    }
    try { await _post({ action: 'tpl_save', def }); o.remove(); openStart('MY'); } catch (e) { _toast('✗ ' + e.message, 'error'); }
  };
  if (d.id) $(o, '#te-del').onclick = async () => { await _post({ action: 'tpl_delete', id: d.id }).catch(() => {}); o.remove(); openStart(); };
}

// ── Contest for the current band and mode ──────────────────────────────────
function modeClass(m) {
  m = String(m || '').toUpperCase();
  return /^CW/.test(m) ? 'CW' : /^(SSB|USB|LSB|AM|FM|WFM|DV)$/.test(m) ? 'PH' : /^RTTY/.test(m) ? 'RY' : 'DG';
}
/** Day a contest was started: tells the same contest of two years apart. */
function day(c) { return String(c.started || '').replace(/^(\d{4})(\d\d)(\d\d).*/, '$3.$2.$1'); }
/** The open contest, if its rules cover this band and mode (WARC bands or an
 *  FT8 contact during an SSB contest go to the normal log). */
function here(mode) {
  const d = _state && !_state.ended && _state.def;
  return d && d.bands.includes(band()) && d.modes.includes(modeClass(mode || window.AppState?.mode)) ? _state : null;
}

// ── Contest part of the LOG QSO bar (RADIO tab) ─────────────────────────────
const _barField = k => k === 'loc' ? document.getElementById('qlog-grid') : document.querySelector(`#qlog-ct [data-f="${k}"]`);
function barValues() { return Object.fromEntries(fields().map(f => [f.k, _barField(f.k)?.value.trim() || ''])); }
function barMissing() { const v = barValues(), f = missing(v); if (f) _barField(f.k)?.focus(); return f ? _t('ct_fill', { what: fieldName(f) }) : ''; }
function barClear() { document.querySelectorAll('#qlog-ct input').forEach(i => { i.value = ''; delete i.dataset.auto; i._for = ''; }); }
let _barKey = '', _barT = 0;
function _bar() {
  const box = document.getElementById('qlog-ct'), btn = document.getElementById('qlog-ct-btn');
  if (!box || !btn) return;
  const c = here(), key = [c?.id, c?.next, c?.score.total, c?.score.qsos, band(), I18n.current()].join('|');
  if (key === _barKey) return;
  if (c && c.def.serial === 'band' && _barKey.split('|')[4] !== band()) setTimeout(refresh, 0);
  _barKey = key;
  const v = c ? barValues() : {}, was = [...box.querySelectorAll('input')];
  box.innerHTML = c ? fields().filter(f => f.k !== 'loc').map(f => `<span>${_esc(fieldName(f))}</span><input data-f="${f.k}" maxlength="20" value="${_esc(v[f.k] || '')}">`).join('')
    + (c.def.serial ? `<b title="${_esc(_t('ct_nr_sent'))}">${nr(c.next)}</b>` : '') : '';
  keepAuto(was, box.querySelectorAll('input'));
  box.querySelectorAll('input').forEach(i => { i.oninput = _barCheck; i.onkeydown = e => { if (e.key === 'Enter') QSOLog.quickLog(); }; });
  btn.textContent = c ? `${c.name}: ${c.score.total.toLocaleString()}` : _t('dg_contest');
  btn.classList.toggle('on', !!c);
}
const _barInputs = () => document.querySelectorAll('#qlog-ct input');
const _barLoc = () => document.getElementById('qlog-grid')?.value.trim() || '';
const barFilled = call => filled(call, _barInputs(), { loc: _barLoc() });
function _barCheck() {
  clearTimeout(_barT);
  if (!here()) return;
  _barT = setTimeout(async () => {
    const call = document.getElementById('qlog-call')?.value.trim().toUpperCase() || '', st = document.getElementById('qlog-status');
    if (call.length < 3 || !st) return;
    try {
      const v = verdict(await checkFill(call, _barInputs(), { loc: _barLoc() }));
      if (document.getElementById('qlog-call')?.value.trim().toUpperCase() !== call) return;
      clearTimeout(st._timer); st.textContent = v.text; st.style.color = v.level ? `var(--${v.level})` : 'var(--dim)';
    } catch (e) {}
  }, 300);
}
document.addEventListener('contest:changed', _bar);
document.addEventListener('input', e => { if (e.target.id === 'qlog-call' || e.target.id === 'qlog-grid') _barCheck(); });
setInterval(_bar, 1000);
let _logT = 0;
function onLogged(q) { if (_state && q?.contest_id === _state.id) { clearTimeout(_logT); _logT = setTimeout(refresh, 300); } }
function open(group) { return _state ? openPanel() : openStart(group); }

// ── Contest window: score, last contacts, station data, files ───────────────
const _STATION = ['operators', 'name', 'location', 'address', 'postcode', 'city', 'country', 'email', 'phone', 'club', 'section', 'rig', 'power', 'antenna', 'ant_height', 'asl', 'remarks'];
const _CATS = { cat_operator: ['SINGLE-OP', 'MULTI-OP', 'CHECKLOG'], cat_assisted: ['', 'NON-ASSISTED', 'ASSISTED'], cat_power: ['', 'QRP', 'LOW', 'HIGH'],
  cat_station: ['', 'FIXED', 'PORTABLE', 'MOBILE', 'EXPEDITION', 'HQ', 'SCHOOL'], cat_time: ['', '6-HOURS', '8-HOURS', '12-HOURS', '24-HOURS'],
  cat_transmitter: ['', 'ONE', 'TWO', 'LIMITED', 'UNLIMITED'], cat_mode: ['', 'SSB', 'CW', 'RTTY', 'DIGI', 'MIXED'], cat_band: [''],
  cat_overlay: ['', 'CLASSIC', 'ROOKIE', 'YOUTH', 'TB-WIRES', 'WIRE-ONLY'] };
const _VHF = ['6m', '4m', '2m', '70cm', '23cm', '13cm', '9cm', '6cm', '3cm', '1.2cm'];
// CATEGORY-BAND: all, one band, and any three where the rules have such a category
const _CAT_BAND = { '1.25m': '222', '70cm': '432', '33cm': '902', '23cm': '1.2G', '13cm': '2.3G', '9cm': '3.4G', '6cm': '5.7G', '3cm': '10G', '1.2cm': '24G', '6mm': '47G', '4mm': '75G', '2.5mm': '122G', '2mm': '134G', '1mm': '241G' };
const _catBands = d => d.bands.map(x => _CAT_BAND[x] || x.toUpperCase());
const _catText = (k, v) => v === 'TB-WIRES' ? 'TB-WIRES (TRIBANDER)' : v || (k === 'cat_band' || k === 'cat_mode' ? _t('ct_auto') : '');
function _stForm(c, need) {
  const st = c.station, three = c.def.tri || c.def.cab2, bands = _catBands(c.def), on = (st.cat_band || '').split(' ');
  const mark = k => need?.includes(k) ? ' class="need"' : '';
  const opts = k => k !== 'cat_band' ? _CATS[k] : ['', 'ALL', ...bands, ...(three ? ['3'] : [])];
  const val = k => k === 'cat_band' && on.length > 1 ? '3' : st[k] || (k === 'cat_operator' ? 'SINGLE-OP' : '');
  return `<div class="ct-grid g4">
      ${Object.keys(_CATS).map(k => `<label>${_t('ct_s_' + k)}<select data-s="${k}"${mark(k)}>${opts(k).map(x => `<option value="${x}" ${x === val(k) ? 'selected' : ''}>${x === '3' ? _t('ct_three') : _catText(k, x)}</option>`).join('')}</select></label>`).join('')}
      <div class="w ct-cs" data-three style="display:none"><span class="ct-dim" style="padding:0">${_t('ct_pick3')}</span>${bands.map(b => `<label class="ct-c" style="flex-direction:row"><input type="checkbox" value="${b}" ${on.length > 1 && on.includes(b) ? 'checked' : ''}>${b}</label>`).join('')}</div>
      <label class="w">${_t('ct_lines')}<textarea data-lines maxlength="380" spellcheck="false" class="up" style="height:auto"></textarea></label>
      ${_STATION.map(k => `<label>${_t('ct_s_' + k)}<input data-s="${k}"${mark(k)} maxlength="${k === 'remarks' ? 200 : 60}" value="${_esc(st[k] || '')}"${k === 'location' ? ' placeholder="DX"' : ''}></label>`).join('')}</div>`;
}
/** Station data as filled in; own = with the category lines typed in by hand. */
function _stRead(o, own) {
  const st = Object.fromEntries([...o.querySelectorAll('[data-s]')].map(i => [i.dataset.s, i.value.trim()]));
  if (st.cat_band === '3') st.cat_band = [...o.querySelectorAll('[data-three] :checked')].map(i => i.value).join(' ');
  const t = $(o, '[data-lines]');
  if (own && t._own) st.cat_lines = t.value.split('\n').map(x => x.trim()).filter(Boolean).join('|');
  return st;
}
/** The category lines follow the lists until the operator corrects them;
 *  choosing something in a list writes them anew. */
function _stBind(o, c) {
  const t = $(o, '[data-lines]'), box = $(o, '[data-three]'), sel = $(o, '[data-s=cat_band]');
  const put = lines => { t.value = lines.join('\n'); t.rows = Math.max(2, lines.length); };
  let n = 0;
  const fill = async () => {
    const my = ++n; t._own = false;
    try { const r = await _post({ action: 'categories', id: c.id, station: _stRead(o) }); if (my === n && !t._own) put(r.lines); } catch (e) {}
  };
  const three = () => {
    box.style.display = sel.value === '3' ? '' : 'none';
    const b = [...box.querySelectorAll('input')], full = b.filter(i => i.checked).length >= 3;
    b.forEach(i => { i.disabled = full && !i.checked; });
  };
  o.querySelectorAll('select[data-s], [data-three] input').forEach(i => i.addEventListener('change', () => { three(); fill(); }));
  t.addEventListener('input', () => { t._own = !!t.value.trim(); });
  three();
  if (c.station.cat_lines) { put(c.station.cat_lines.split('|')); t._own = true; } else fill();
}
async function _stSave(o, id) {
  const station = _stRead(o, true);
  if ($(o, '[data-s=cat_band]').value === '3' && station.cat_band.split(' ').length !== 3) throw new Error(_t('ct_pick3'));
  if (station.cat_lines && station.cat_lines.split('|').some(x => !/^CATEGORY(-[A-Z]+)*\s*:\s*\S/i.test(x))) throw new Error(_t('ct_bad_line'));
  await _post({ action: 'set', id, station });
  if (_state?.id === id) _state.station = station;
  return station;
}
/** What the sponsor of c needs and the station data lack. */
function _needs(c, fmt, st) {
  const empty = k => !st[k];
  if (fmt === 'edi') return ['section', 'power', 'name'].filter(empty);
  if (fmt !== 'cbr' || st.cat_operator === 'CHECKLOG' || st.cat_lines) return [];
  if (c.def.cab2) return /^\d/.test(st.cat_band || '') ? [] : ['cat_power'].filter(empty);
  const us = ['K', 'VE', 'KL', 'KH6'].includes(window.NewOnes?.entity?.(c.call)?.main);
  return ['cat_power', ...(st.cat_operator === 'MULTI-OP' ? ['cat_transmitter', 'operators'] : ['cat_assisted']), ...(us ? ['location'] : [])].filter(empty);
}
/** Station data of contest c; `file` = {fmt, band}: a file waiting for them. */
function openStation(c, file, done) {
  const need = file ? _needs(c, file.fmt, c.station) : [];
  const o = _box('ct-st', `${_t('ct_station')} — ${_esc(c.name)}`, `${need.length ? `<div class="ct-dim" style="color:var(--amber)">${_t('ct_need')}</div>` : ''}${_stForm(c, need)}
    <div class="ct-row"><span style="flex:1"></span><button data-close>${_t('ui_cancel')}</button><button class="go" id="cs-ok">${_t(file ? 'ct_save_get' : 'settings_save_btn')}</button></div>`, 700);
  _stBind(o, c);
  $(o, '#cs-ok').onclick = async () => {
    try { await _stSave(o, c.id); o.remove(); if (file) await _fetchFile(c.id, file.fmt, file.band); else _toast(_t('ct_saved')); done?.(); }
    catch (e) { _toast('✗ ' + e.message, 'error'); }
  };
}
async function _fetchFile(id, fmt, band) {
  const r = await fetch('/api/contest/export?' + new URLSearchParams({ id, format: fmt, band: band || '' }), { headers: _hdr() });
  if (!r.ok) throw new Error((await r.json()).error || `HTTP ${r.status}`);
  const a = document.createElement('a');
  a.href = URL.createObjectURL(await r.blob());
  a.download = (r.headers.get('Content-Disposition') || '').match(/filename="?([^";]+)/)?.[1] || `contest.${fmt}`;
  a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 5000);
}
/** File of contest c; asks for the station data first when something is missing. */
async function download(c, fmt, band) {
  if (_needs(c, fmt, c.station).length) return openStation(c, { fmt, band });
  try { await _fetchFile(c.id, fmt, band); } catch (e) { _toast('✗ ' + e.message, 'error'); }
}
/** Deletes a contest together with its contacts. */
async function remove(c, done) {
  if (!await window.UI?.confirmModal(_t('ct_del_all_q', { name: c.name, n: c.qsos ?? c.score.qsos }), { danger: true, okLabel: _t('log_yes_delete_btn') })) return;
  try { await _post({ action: 'delete', id: c.id, contacts: true }); _toast(_t('ct_deleted', { name: c.name })); await load(); done?.(); }
  catch (e) { _toast('✗ ' + e.message, 'error'); }
}
/** Files this contest is sent in: [{fmt, band}]. EDI is one file per band. */
function files(c) {
  const vhf = c.def.bands.filter(b => _VHF.includes(b) && c.score.bands[b]);
  const edi = !c.def.cabrillo && c.def.fields.some(f => f.k === 'loc') && vhf.length ? vhf.map(band => ({ fmt: 'edi', band })) : [];
  return edi.length ? edi : [{ fmt: 'cbr', band: '' }];
}
/** Whole log of any contest, with the points of every contact. */
function full(id) { return _get('state', { id, all: 1 }); }
async function openPanel() {
  const c = await refresh(); if (!c) return openStart();
  const s = c.score, bands = c.def.bands.filter(b => s.bands[b]), mult = c.def.mult.length, bonus = c.def.bonus.length;
  const odx = bands.some(b => s.bands[b].odx), edi = c.def.bands.filter(b => _VHF.includes(b) && s.bands[b]);
  const o = _box('ct-panel', _esc(c.name), `
    <div class="ct-dim">${_esc(c.call)} ${_esc(c.grid)} · ${_t('ct_sends')} <b>${_esc(sentExchange())}</b></div>
    <table class="ct-table"><tr><th>${_t('log_pasmo_lbl')}</th><th>QSO</th><th>${_t('ct_t_dupes')}</th><th>${_t('ct_pts')}</th>${mult ? `<th>${_t('ct_t_mults')}</th>` : ''}${bonus ? `<th>${_t('ct_t_bonus')}</th>` : ''}${odx ? '<th>ODX</th>' : ''}</tr>
      ${bands.map(b => { const x = s.bands[b]; return `<tr><td>${b}</td><td>${x.qsos}</td><td>${x.dupes}</td><td>${x.points}</td>${mult ? `<td>${x.mults}</td>` : ''}${bonus ? `<td>${x.bonus}</td>` : ''}${odx ? `<td>${x.odx ? `${_esc(x.odx.call)} ${Math.round(x.odx.km)} km` : ''}</td>` : ''}</tr>`; }).join('')}
      <tr class="sum"><td>${_t('ct_t_total')}</td><td>${s.qsos}</td><td>${s.dupes}</td><td>${s.points}</td>${mult ? `<td>${s.mults}</td>` : ''}${bonus ? `<td>${s.bonus}</td>` : ''}${odx ? '<td></td>' : ''}</tr></table>
    <div class="ct-total">${_t('ct_t_score')} ${s.factor > 1 ? `(× ${s.factor})` : ''} <b>${s.total.toLocaleString()}</b></div>
    <div class="ct-h">${_t('ct_last')}</div><div class="ct-list" id="cp-last">${c.last.map(q => `<div class="ct-item" data-q="${_esc(q.id)}"><i>${q.time_on.slice(0, 2)}:${q.time_on.slice(2, 4)} ${q.band}</i>
      <span>${_esc(q.call)}</span><i>${_esc([q.stx && '↑' + nr(q.stx), q.srx && '↓' + q.srx, q.gridsquare, ...Object.values(q.exch || {})].filter(Boolean).join(' '))}</i>
      <i style="color:var(--${q.dupe || q.missing.length ? 'red' : q.new.length ? 'amber' : 'dim'})">${q.dupe ? _t('ct_t_dupe') : q.missing.length ? _t('ct_t_missing') : _t('ct_points', { n: q.points })}</i><button>✎</button></div>`).join('') || `<div class="ct-dim">—</div>`}</div>
    <div class="ct-h ct-fold" id="cp-fold">▸ ${_t('ct_station')}</div><div id="cp-st" style="display:none">${_stForm(c)}
      <div class="ct-row"><span style="flex:1"></span><button class="go" id="cp-save">${_t('settings_save_btn')}</button></div></div>
    <div class="ct-h">${_t('ct_files')}</div><div class="ct-row" style="margin:0;flex-wrap:wrap"><button data-x="cbr">CABRILLO</button>${edi.map(b => `<button data-x="edi" data-b="${b}">EDI ${b}</button>`).join('')}<button data-x="adi">ADIF</button></div>
    <div class="ct-row"><button id="cp-end">${_t('ct_end')}</button><button id="cp-other">${_t('ct_change')}</button><span style="flex:1"></span><button data-close>${_t('ct_close')}</button></div>`, 700);
  $(o, '#cp-fold').onclick = e => { const d = $(o, '#cp-st'), on = d.style.display === 'none'; d.style.display = on ? '' : 'none'; e.target.textContent = (on ? '▾ ' : '▸ ') + _t('ct_station'); };
  _stBind(o, c);
  const station = () => _stSave(o, c.id).then(st => { c.station = st; });
  $(o, '#cp-save').onclick = () => station().then(() => _toast(_t('ct_saved'))).catch(e => _toast('✗ ' + e.message, 'error'));
  o.querySelectorAll('[data-x]').forEach(b => b.onclick = async () => {
    try {
      await station();               // what is typed in goes into the file
      await download(c, b.dataset.x, b.dataset.b);
    } catch (e) { _toast('✗ ' + e.message, 'error'); }
  });
  $(o, '#cp-end').onclick = async () => { o.remove(); await end(); };
  $(o, '#cp-other').onclick = () => { o.remove(); openStart(); };
  $(o, '#cp-last').onclick = e => { const it = e.target.closest('[data-q]'); if (it) { o.remove(); _editQso(it.dataset.q, c, openPanel); } };
}
async function _editQso(id, c, done) {
  const q = await (await fetch('/api/qsolog/' + id, { headers: _hdr() })).json();
  if (!q.call) return;
  if (typeof q.exch === 'string') { try { q.exch = JSON.parse(q.exch || '{}'); } catch (e) { q.exch = {}; } }
  const inp = (l, k, v) => `<label>${_esc(l)}<input class="up" data-e="${k}" maxlength="20" value="${_esc(v || '')}"></label>`;
  const o = _box('ct-qso', _t('ct_edit_qso'), `<div class="ct-grid">${inp(_t('log_filter_call_lbl'), 'call', q.call)}
    <label>${_t('log_pasmo_lbl')}<select data-e="band">${(c.def.bands.includes(q.band) ? c.def.bands : [q.band, ...c.def.bands]).map(b => `<option ${b === q.band ? 'selected' : ''}>${b}</option>`).join('')}</select></label>
    ${inp(_t('dg_rst_s'), 'rst_sent', q.rst_sent)}${inp(_t('dg_rst_r'), 'rst_rcvd', q.rst_rcvd)}${c.def.serial ? inp(_t('ct_nr_sent'), 'stx', q.stx) : ''}
    ${c.def.fields.filter(f => f.k !== 'rst').map(f => inp(fieldName(f), f.k === 'nr' ? 'srx' : f.k === 'loc' ? 'gridsquare' : 'x_' + f.k, f.k === 'nr' ? q.srx : f.k === 'loc' ? q.gridsquare : q.exch?.[f.k])).join('')}</div>
    <div class="ct-row"><button id="cq-del">${_t('common_delete_btn')}</button><span style="flex:1"></span><button data-close>${_t('ui_cancel')}</button><button class="go" id="cq-ok">${_t('settings_save_btn')}</button></div>`, 460);
  const send = async (method, body) => {
    try {
      const d = await (await fetch('/api/qsolog/' + id, { method, headers: { 'Content-Type': 'application/json', ..._hdr() }, body: body && JSON.stringify(body) })).json();
      if (!d.ok) throw new Error(d.error || '');
      o.remove(); if (_state?.id === c.id) refresh(); done();
    } catch (e) { _toast('✗ ' + e.message, 'error'); }
  };
  $(o, '#cq-ok').onclick = () => {
    const n = { ...q, exch: { ...q.exch } };
    o.querySelectorAll('[data-e]').forEach(i => { const v = i.tagName === 'SELECT' ? i.value : i.value.trim().toUpperCase(); if (i.dataset.e.startsWith('x_')) n.exch[i.dataset.e.slice(2)] = v; else n[i.dataset.e] = v; });
    // The old frequency does not belong to a corrected band
    if (n.band !== q.band && window.QSOLog?.freqToBand?.(parseFloat(n.freq) * 1e6) !== n.band) n.freq = '';
    send('PUT', n);
  };
  $(o, '#cq-del').onclick = async () => { if (await window.UI?.confirmModal(_t('ct_del_q', { call: q.call }), { danger: true })) send('DELETE'); };
}

window.addEventListener('app:ready', () => load());
return { remove, checkFill, filled, barFilled, keepAuto, download, files, full, openStation, editQso: _editQso, here, day, open, openPanel, onLogged, barValues, barMissing, barClear, load, refresh, openStart, openTemplate, end, log, check, verdict, fields, missing, fieldName, sentExchange, nr, band, box: _box,
         get state() { return _state; } };
})();
