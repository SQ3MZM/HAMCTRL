/**
 * digi.js - the RTTY / PSK / JTTY window (tab "DIGI").
 * The server does the receiving and transmitting (digi.py); here is the
 * picture: waterfall with the tuning marks, received text with clickable
 * callsigns, macros F1-F8, quick log for normal contacts and contests.
 */
window.Digi = (function () {
'use strict';

const _t = (k, v) => Object.entries(v || {}).reduce((s, [a, b]) => s.replace(`{${a}}`, b), I18n.t(k));
const _esc = s => String(s ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const $ = id => document.getElementById(id);
const S = window.AppState;
let _open = false, _built = false;
const LINGER = 5 * 60e3;               // reception goes on this long after leaving the window
let _live = false, _idle = null;
let _st = { mode: 'RTTY', f: 1500, baud: 45.45, shift: 170, afc: true, rev: false, sql: true, lock: false, tx: false, data: true, txf: 1500 };
let _contest = localStorage.getItem('digi_contest') === '1';

const _CALL = /^(?=.{3,12}$)(?:[A-Z0-9]{1,4}\/)?(?:[A-Z]{1,2}\d{1,4}|\d[A-Z]{1,2}\d{1,4})[A-Z]{1,4}(?:\/[A-Z0-9]{1,4})?$/;
const myCall = () => (_contest && window.Contest?.state?.call) || S?.callsign || window.CurrentUser?.callsign || '';

// ── Macros ──────────────────────────────────────────────────────────────────
const _DEF = [
  [['CQ', 'CQ CQ CQ DE {MYCALL} {MYCALL} {MYCALL} PSE K'], ['dg_m_answer', '{CALL} DE {MYCALL} {MYCALL} PSE K'],
   ['dg_m_report', '{CALL} DE {MYCALL} UR RST {RST} {RST} NAME {MYNAME} {MYNAME} QTH {MYQTH} HW? K'], ['dg_m_station', 'RIG {MYRIG}'],
   ['dg_m_over', 'BTU {NAME} {CALL} DE {MYCALL} KN'], ['dg_m_end', 'TNX FER QSO DR {NAME} 73 73 {CALL} DE {MYCALL} SK'], ['dg_m_again', 'PSE RPT RPT K'], ['', '']],
  [['CQ TEST', 'CQ TEST DE {MYCALL} {MYCALL} CQ'], ['dg_m_mycall', '{MYCALL} {MYCALL}'], ['dg_m_exch', '{CALL} {EXCH} {EXCH}'],
   ['TU', '{CALL} TU DE {MYCALL} CQ'], ['NR?', 'NR? NR?'], ['AGN?', 'AGN AGN?'], ['QRZ?', 'QRZ? DE {MYCALL}'], ['', '']],
  // JTTY has error correction and packs a callsign with its phrase, or an
  // exchange, into one frame: no repeating, no DE
  [['CQ', 'CQ {MYCALL} CQ'], ['dg_m_answer', '{CALL} {MYCALL}'],
   ['dg_m_report', '{CALL} UR {RST} NAME {MYNAME} QTH {MYQTH} HW?'], ['dg_m_station', 'RIG {MYRIG}'],
   ['dg_m_over', 'BTU {NAME} {CALL} {MYCALL}'], ['dg_m_end', 'TNX {NAME} 73 {CALL} {MYCALL}'], ['dg_m_again', '{CALL} AGN?'], ['', '']],
  [['CQ TEST', 'CQ {MYCALL} CQ'], ['dg_m_mycall', '{MYCALL}'], ['dg_m_exch', '{CALL} {EXCH}'],
   ['TU', '{CALL} TU CQ {MYCALL} CQ'], ['NR?', 'NR?'], ['AGN?', '{CALL} AGN?'], ['QRZ?', 'QRZ? {MYCALL}'], ['', '']]];
const _set = () => +_contest + (_st.mode === 'JTTY' ? 2 : 0);
let _user = { macros: [[], []], qth: '', rig: '' };
const _macro = i => { const s = _set(), m = _user.macros[s]?.[i], [n, x] = _DEF[s][i]; return Array.isArray(m) ? m : [/^dg_/.test(n) ? _t(n) : n, x]; };
const _val = id => $(id)?.value.trim() || '';

function _fill(text) {
  const c = _contest && window.Contest?.state, rst = _val('dg-rs') || '599';
  const v = { CALL: _val('dg-call'), NAME: _val('dg-name'), RST: rst, NR: c ? Contest.nr(c.next) : '', EXCH: c ? Contest.sentExchange(rst) : rst,
    MYCALL: myCall(), MYNAME: window.CurrentUser?.name || '', MYQTH: _user.qth, MYRIG: _user.rig };
  const s = text.replace(/\{(\w+)\}/g, (m, k) => k in v ? v[k] : m).replace(/ +/g, ' ').trim();
  return _st.mode === 'RTTY' || _st.mode === 'JTTY' ? s.toUpperCase() : s;
}

async function _loadUser() {
  try {
    const t = localStorage.getItem('token') || '';
    const r = await fetch('/api/digi/user', { headers: t ? { 'Authorization': `Bearer ${t}` } : {} });
    if (r.ok) { const d = await r.json(); _user = { macros: [[], []], qth: '', rig: '', ...d.digi }; }
  } catch (e) {}
  _macros();
}
async function _saveUser() {
  const t = localStorage.getItem('token') || '';
  try {
    const r = await fetch('/api/digi/user', { method: 'POST', headers: { 'Content-Type': 'application/json', ...(t ? { 'Authorization': `Bearer ${t}` } : {}) }, body: JSON.stringify({ digi: _user }) });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
  } catch (e) { window.UI?.showToast('✗ ' + e.message, 'error'); }
}

function _macros() {
  const box = $('dg-macros'); if (!box) return;
  box.innerHTML = '';
  for (let i = 0; i < 8; i++) {
    const [name, text] = _macro(i), d = document.createElement('div');
    d.innerHTML = `<button class="dg-m" title="${_esc(text ? _fill(text) : '')}"><i>F${i + 1}</i>${_esc(name || _t('dg_m_own'))}</button><button class="dg-e" title="${_esc(_t('dg_ed_tip'))}">✎</button>`;
    d.firstChild.onclick = () => runMacro(i);
    d.lastChild.onclick = () => _edit(i);
    box.appendChild(d);
  }
}
function runMacro(i) {
  const text = _macro(i)[1];
  if (!text) return _edit(i);
  if (/\{CALL\}/.test(text) && !_val('dg-call')) { $('dg-call').focus(); return window.UI?.showToast(_t('dg_no_call'), 'error'); }
  send(_fill(text));
}
const _VARS = ['CALL', 'NAME', 'RST', 'NR', 'EXCH', 'MYCALL', 'MYNAME', 'MYQTH', 'MYRIG'];
function _edit(i) {
  const [name, text] = _macro(i);
  const o = Contest.box('dg-edit', `${_t('dg_ed_title')} F${i + 1} — ${_t(_contest ? 'dg_contest' : 'dg_normal')}`, `<div class="ct-grid">
    <label class="w">${_t('dg_ed_name')}<input id="de-n" maxlength="16"></label><label class="w">${_t('dg_ed_text')}<textarea id="de-t" maxlength="400"></textarea></label></div>
    <div class="ct-h">${_t('dg_ed_insert')}</div><div class="ct-cs">${_VARS.filter(v => _contest || (v !== 'NR' && v !== 'EXCH')).map(v => `<button data-v="${v}">${_t('dg_v_' + v)}</button>`).join('')}</div>
    <div class="ct-grid" style="margin-top:8px"><label>${_t('dg_v_MYQTH')}<input id="de-q" maxlength="40"></label><label>${_t('dg_v_MYRIG')}<input id="de-r" maxlength="80"></label></div>
    <div class="ct-h">${_t('dg_ed_preview')}</div><div id="de-p" class="dg-prev"></div>
    <div class="ct-row"><button id="de-d">${_t('dg_ed_default')}</button><span style="flex:1"></span><button data-close>${_t('ui_cancel')}</button><button class="go" id="de-s">${_t('settings_save_btn')}</button></div>`, 580);
  const n = $('de-n'), t = $('de-t'), q = $('de-q'), r = $('de-r'), was = [_user.qth, _user.rig];
  n.value = name; t.value = text; q.value = _user.qth; r.value = _user.rig;
  const prev = () => { const keep = [_user.qth, _user.rig]; [_user.qth, _user.rig] = [q.value, r.value]; $('de-p').textContent = _fill(t.value) || '—'; [_user.qth, _user.rig] = keep; };
  t.oninput = q.oninput = r.oninput = prev; prev(); t.focus();
  o.querySelectorAll('[data-v]').forEach(b => b.onclick = () => { t.setRangeText(`{${b.dataset.v}} `, t.selectionStart, t.selectionEnd, 'end'); t.focus(); prev(); });
  $('de-d').onclick = () => { const own = _user.macros[_set()]; _user.macros[_set()] = []; [n.value, t.value] = _macro(i); _user.macros[_set()] = own; prev(); };
  $('de-s').onclick = () => {
    const set = _user.macros[_set()] = [...Array(8)].map((_, k) => _user.macros[_set()]?.[k] || null);
    set[i] = [n.value.trim(), t.value.replace(/\s+/g, ' ').trim()];
    _user.qth = q.value.trim(); _user.rig = r.value.trim();
    o.remove(); _macros(); _saveUser();
  };
}

// ── Sending ─────────────────────────────────────────────────────────────────
function send(text) { if (text) window.WS?.send({ type: 'digi_send', text }); }
function halt() { window.WS?.send({ type: 'digi_halt' }); }
function set(v) { window.WS?.send({ type: 'digi_set', ...v }); }

// ── Received text ───────────────────────────────────────────────────────────
// Kept as lines; only the last one is redrawn when characters arrive.
let _line = '', _lineTx = false, _el = null;
function _html(s) {
  const me = myCall().toUpperCase();
  return s.split(/( +)/).map(w => {
    if (!w.trim()) return w;
    const c = w.replace(/^[^A-Z0-9]+|[^A-Z0-9/]+$/gi, '').toUpperCase();
    const cls = c && c === me ? 'me' : _CALL.test(c) ? 'call' : /^(CQ|QRZ|TEST)$/.test(c) ? 'cq' : 'w';
    return `<span class="${cls}">${_esc(w)}</span>`;
  }).join('');
}
function _newLine() {
  const rx = $('dg-rx');
  _el = document.createElement('div'); _el.className = _lineTx ? 'tx' : ''; _line = '';
  rx.appendChild(_el);
  while (rx.childElementCount > 500) rx.firstChild.remove();
}
function _text(s, tx) {
  const rx = $('dg-rx'); if (!rx) return;
  const down = rx.scrollHeight - rx.scrollTop - rx.clientHeight < 40;
  for (const part of s.replace(/\r/g, '').split(/(\n)/)) {
    if (!part) continue;
    if (part === '\n' || !_el || tx !== _lineTx) {
      if (_line && !_lineTx) _hear(_line + ' ');
      const need = !_el || _line || tx !== _lineTx;
      _lineTx = tx;
      if (need && (_line || !_el)) _newLine(); else if (_el) _el.className = tx ? 'tx' : '';
      if (part === '\n') continue;
    }
    _line += part;
    _el.innerHTML = tx ? _esc(_line) : _html(_line);
    if (!tx) _hear(_line);
  }
  if (down) rx.scrollTop = rx.scrollHeight;
}
function clear() { const rx = $('dg-rx'); if (rx) rx.innerHTML = ''; _el = null; _line = ''; }

const _heard = new Map();
function _hear(line) {
  // a complete call after DE, or repeated twice
  let m = [...line.matchAll(/(?:\bDE |\b([A-Z0-9/]{3,12}) )([A-Z0-9/]{3,12})(?= )/g)].filter(x => (!x[1] || x[1] === x[2]) && _CALL.test(x[2])).pop();
  if (!m && _st.mode === 'JTTY') {           // CQ call CQ, TU call CQ, call call
    m = line.match(/^(CQ|TU|[A-Z0-9/]{3,12}) ([A-Z0-9/]{3,12}) /);
    if (m && !(_CALL.test(m[2]) && (m[1].length < 3 || _CALL.test(m[1])))) m = null;
  }
  if (!m || m[2] === myCall().toUpperCase()) return;
  const was = _heard.get(m[2]); _heard.delete(m[2]);
  _heard.set(m[2], new Date().toISOString().slice(11, 16));
  if (!was) _drawHeard();
}
function _drawHeard() {
  const b = $('dg-heard'); if (!b) return;
  b.innerHTML = [..._heard].reverse().slice(0, 12).map(([c, t]) => `<div data-c="${_esc(c)}"><i>${t}</i> <b>${_esc(c)}</b> ${window.NewOnes?.badge?.(c, Contest.band()) || ''}<i>${_esc(window.NewOnes?.entity?.(c)?.name || '')}</i></div>`).join('');
}

// Click on a word: a callsign, a number of the exchange, a name, a QTH
function _pick(e) {
  const w = e.target.closest('span'); if (!w) return;
  const s = w.textContent.replace(/^[^A-Z0-9]+|[^A-Z0-9/]+$/gi, '').toUpperCase();
  if (!s) return;
  if (w.className === 'call') return setCall(s);
  if (_contest) {
    const f = [...document.querySelectorAll('#dg-ex input')], num = /^[0-9TO]+$/.test(s);
    if (/^[1-5]\d\d$|^5NN$|^599$/.test(s) && !_val('dg-rr')) { $('dg-rr').value = s; return; }
    const to = f.find(i => !i.value && (i.dataset.f === 'text' || i.dataset.f === 'state' || (i.dataset.f === 'loc' ? /^[A-R]{2}\d\d/.test(s) : num))) || f.find(i => i.dataset.f === 'nr' && num);
    if (to) { to.value = s; _check(); }
    return;
  }
  if (/^[1-5][1-9][1-9]$/.test(s)) $('dg-rr').value = s;
  else if (/^[A-R]{2}\d\d([A-X]{2})?$/.test(s)) $('dg-loc').value = s;
  else if (!_val('dg-name')) $('dg-name').value = s;
  else $('dg-qth').value = s;
}
function setCall(c) {
  if (_val('dg-call').toUpperCase() !== c) { _clearLog(); $('dg-call').value = c; }
  _check(); _macros();
}

// ── Quick log ───────────────────────────────────────────────────────────────
function _clearLog() { ['dg-call', 'dg-name', 'dg-qth', 'dg-note', 'dg-loc'].forEach(i => { if ($(i)) $(i).value = ''; }); document.querySelectorAll('#dg-ex input').forEach(i => { i.value = ''; delete i.dataset.auto; i._for = ''; }); if ($('dg-rr')) { $('dg-rr').value = '599'; $('dg-rs').value = '599'; } _info(''); }
function _info(t, color) { const i = $('dg-info'); if (i) { i.textContent = t; i.style.color = color ? `var(--${color})` : 'var(--dim)'; } }
const _exch = () => Object.fromEntries([...document.querySelectorAll('#dg-ex input')].map(i => [i.dataset.f, i.value.trim()]));
let _checkT = 0;
function _check() {
  clearTimeout(_checkT);
  _checkT = setTimeout(async () => {
    const call = _val('dg-call').toUpperCase();
    if (call.length < 3) return _info('');
    const e = window.NewOnes?.entity?.(call);
    if (_contest && Contest.state) {
      try { const r = await Contest.checkFill(call, document.querySelectorAll('#dg-ex input'), { mode: _st.mode }); if (_val('dg-call').toUpperCase() !== call) return; const v = Contest.verdict(r); _info([v.text, e?.name].filter(Boolean).join(' · '), v.level); } catch (x) {}
      return;
    }
    const st = window.NewOnes?.status?.(call, Contest.band());
    let txt = e?.name || '';
    if (st === 'dxcc' || st === 'band') txt = I18n.t('new_title_' + st).replace('{country}', e.name).replace('{band}', Contest.band());
    try {
      const t = localStorage.getItem('token') || '';
      const r = await (await fetch('/api/qsolog/worked_before?' + new URLSearchParams({ call, band: Contest.band(), mode: _st.mode }), { headers: t ? { 'Authorization': `Bearer ${t}` } : {} })).json();
      if (r.worked) txt += ` · ${_t('dg_worked', { n: r.count })}`;
    } catch (x) {}
    if (_val('dg-call').toUpperCase() === call) _info(txt, st === 'dxcc' || st === 'band' ? 'amber' : '');
  }, 250);
}
/** Frequency of the mark tone / of the PSK signal: received (VFO A), or ours
 *  (VFO B; without split the same VFO, TX LOCK may still move the tone). */
function _tone(b) { const a = (_st.mode === 'RTTY' ? _st.mark : _st.f) + (b ? _st.txf - _st.f : 0); return _st.lsb ? -a : a; }
function _rf(b) { return (b ? S?.freqB || S?.freq || 0 : S?.freq || 0) + _tone(b); }
const _fmt = hz => (hz / 1000).toFixed(2).replace(/\B(?=(\d{3})+(?=\.))/, '.');

// ── Band list ───────────────────────────────────────────────────────────────
// Usual dial frequencies (USB, kHz) in IARU Region 1. RTTY is kept clear of the
// FT8/FT4 channels; JTTY = the preliminary list of the WSJT-X team.
const _BANDS = {
  RTTY: { '160m': 1843, '80m': 3590, '40m': 7043, '30m': 10142, '20m': 14083, '17m': 18107, '15m': 21080, '12m': 24925, '10m': 28080, '6m': 50305 },
  PSK: { '160m': 1838, '80m': 3580, '40m': 7040, '30m': 10140, '20m': 14070, '17m': 18100, '15m': 21070, '12m': 24920, '10m': 28120, '6m': 50305, '2m': 144138 },
  JTTY: { '160m': 1838, '80m': 3575, '40m': 7090, '30m': 10140, '20m': 14090, '17m': 18100, '15m': 21090, '12m': 24920, '10m': 28090, '6m': 50160, '2m': 144160 } };
function _bandList() {
  $('dg-band').innerHTML = `<option value="">${_t('wj_band_placeholder')}</option>`
    + Object.entries(_BANDS[_st.mode] || _BANDS.PSK).map(([b, k]) => `<option value="${k * 1000}">${b} (${(k / 1000).toFixed(3)} MHz)</option>`).join('');
}
function _toBand(hz) {
  if (!hz || !_vfoOk()) { $('dg-band').value = ''; return; }
  if (S.split) window.WS?.send({ type: 'digi_split', on: false });      // VFO B stays on the old band
  window.WS?.send({ type: 'ft8_qsy', freq: +hz, mode: 'USB-D' });
  window.UI?.showToast(`${(hz / 1e6).toFixed(3)} MHz (${_st.mode})`);
}

// ── VFO A / B ───────────────────────────────────────────────────────────────
function _freqs() {
  if (!_built) return;
  const sp = !!S?.split, bs = $('dg-band');
  // The band is shown while the radio is on its frequency from the list
  if (document.activeElement !== bs) { bs.value = String(S?.freq || ''); if (bs.selectedIndex < 0) bs.value = ''; }
  $('dg-fa').textContent = _fmt(_rf()); $('dg-fb').textContent = _fmt(_rf(true));
  $('dg-ra').textContent = sp ? 'RX' : 'RX/TX'; $('dg-rb').textContent = sp ? 'TX' : '';
  $('dg-vb').classList.toggle('tx', sp); $('dg-split').classList.toggle('on', sp);
  $('dg-df').textContent = sp ? `${_rf(true) >= _rf() ? '+' : '−'}${(Math.abs(_rf(true) - _rf()) / 1000).toFixed(2)} kHz` : '';
}
function _vfoOk() {
  if (_st.tx) return false;
  if (window.VFO?.canControl && !VFO.canControl()) { window.UI?.radioBlockedToast?.(); return false; }
  return true;
}
let _vfoT = null;
function _setVfo(b, dial) {
  dial = Math.round(Math.max(100000, dial) / 10) * 10;
  if (b) S.freqB = dial; else { S.freq = dial; S._localFreqSetAt = Date.now(); }
  window.UI?.updateFreqDisplay?.(); window.UI?.updateFreqB?.(); window.UI?.updatePTT?.();
  _freqs();
  clearTimeout(_vfoT);
  _vfoT = setTimeout(() => window.WS?.send(b ? { type: 'freqB', freqB: S.freqB } : { type: 'freq', freq: S.freq }), 80);
}
function _wheelVfo(b, e) {
  e.preventDefault();
  if (_vfoOk()) _setVfo(b, (b ? S.freqB || S.freq : S.freq) + (e.deltaY < 0 ? 1 : -1) * (e.shiftKey ? 10 : 100));
}
/** "14084.58", "14.084.58", "14.08458", "14084" -> Hz */
function _parse(s) {
  s = s.trim().replace(/,/g, '.');
  if ((s.match(/\./g) || []).length > 1) s = s.replace('.', '');
  const n = /^\d+(\.\d+)?$/.test(s) ? parseFloat(s) : NaN;
  const hz = n < 1000 ? n * 1e6 : n < 1e6 ? n * 1e3 : n;
  return hz >= 1e5 && hz <= 5e8 ? hz : 0;
}
async function _typeVfo(b) {
  if (!_vfoOk()) return;
  const s = await window.UI?.textPrompt?.(_t(b ? 'dg_type_b' : 'dg_type_a'), (_rf(b) / 1000).toFixed(2));
  if (s == null || !_vfoOk()) return;
  const hz = _parse(s);
  if (!hz) return window.UI?.showToast?.(I18n.t('ui_bad_freq'), 'error');
  _setVfo(b, hz - _tone(b));
}
async function log() {
  const call = _val('dg-call').toUpperCase();
  if (!/\d/.test(call) || call.length < 3) { $('dg-call').focus(); return _info(_t('log_enter_callsign'), 'red'); }
  const freq = (_rf() / 1e6).toFixed(5);      // the station's frequency, in split too
  let r;
  if (_contest) {
    if (!Contest.state) return Contest.openStart(_st.mode === 'RTTY' ? 'RTTY' : 'DIGI');
    if (!Contest.here(_st.mode)) return _info(_t('ct_not_here', { what: Contest.state.name }), 'red');
    await Contest.filled(call, document.querySelectorAll('#dg-ex input'), { mode: _st.mode });
    const v = _exch(), miss = Contest.missing(v);
    if (miss) { document.querySelector(`#dg-ex [data-f="${miss.k}"]`)?.focus(); return _info(_t('ct_fill', { what: Contest.fieldName(miss) }), 'red'); }
    r = await Contest.log({ call, rst_sent: _val('dg-rs'), rst_rcvd: _val('dg-rr'), ...v }, { mode: _st.mode, freq });
  } else {
    const now = new Date().toISOString().replace(/[-:T]/g, ''), t = localStorage.getItem('token') || '';
    const q = { call, qso_date: now.slice(0, 8), time_on: now.slice(8, 14), time_off: now.slice(8, 14), band: Contest.band(), mode: _st.mode, freq,
      rst_sent: _val('dg-rs') || '599', rst_rcvd: _val('dg-rr') || '599', gridsquare: _val('dg-loc').toUpperCase(), name: _val('dg-name'), qth: _val('dg-qth'), comment: _val('dg-note'),
      my_call: myCall(), my_gridsquare: window.CurrentUser?.locator || S?.stationLocator || '', country: window.NewOnes?.entity?.(call)?.name || '' };
    try { r = await (await fetch('/api/qsolog', { method: 'POST', headers: { 'Content-Type': 'application/json', ...(t ? { 'Authorization': `Bearer ${t}` } : {}) }, body: JSON.stringify(q) })).json(); }
    catch (e) { r = { ok: false, error: e.message }; }
  }
  if (!r.ok) return _info('✗ ' + (r.error || ''), 'red');
  window.NewOnes?.add?.(call, Contest.band());
  _clearLog(); r.duplicate ? _info(_t('log_already', { call }), 'red') : _info(`✓ ${call} — ${_t('dg_saved')}`, 'green'); _drawHeard();
}

// ── Waterfall ───────────────────────────────────────────────────────────────
let _pal = null;       // the same colours as FT8
let _lo = 200, _hi = 3000;
function _wf(m) {
  const c = $('dg-wf'); if (!c) return;
  const b = Uint8Array.from(atob(m.row), x => x.charCodeAt(0)), h = c.height;
  _lo = m.lo; _hi = m.hi;
  if (c.width !== b.length) c.width = b.length;
  const x = c.getContext('2d'), im = x.createImageData(b.length, 1), p = _pal ||= window.WSJTXScope?.paletteRGBA?.();
  for (let i = 0; i < b.length; i++) {
    const v = b[i];
    if (p) im.data.set(p.subarray(v * 4, v * 4 + 4), i * 4); else im.data.set([v, v, v, 255], i * 4);
  }
  x.drawImage(c, 0, 0, b.length, h - 1, 0, 1, b.length, h - 1);
  x.putImageData(im, 0, 0);
}
function _marks() {
  const box = $('dg-marks'); if (!box) return;
  const at = f => ((f - _lo) / (_hi - _lo) * 100).toFixed(2) + '%';
  const m = _st.mode === 'RTTY' ? [[_st.mark, 'M'], [_st.space, 'S']] : _st.mode === 'JTTY' ? [[_st.f - 62, 'JTTY'], [_st.f + 62, '']] : [[_st.f, _st.mode.slice(3)]];
  if (_st.lock) m.push([_st.txf, 'TX', 1]);
  box.innerHTML = m.map(([f, n, tx]) => `<div class="${tx ? 'txm' : ''}" style="left:${at(f)}"><span>${n}</span></div>`).join('')
    + [500, 1000, 1500, 2000, 2500].map(f => `<i style="left:${at(f)}">${f}</i>`).join('');
}

// Dragging: the marker follows the mouse here at once, the receiver is moved
// when it is let go. A click on a signal finds its centre, as before.
let _drag = null, _held = null, _late = null, _heldT = null;
const _hzPx = () => (_hi - _lo) / $('dg-wf').getBoundingClientRect().width;
const _hzAt = e => _lo + (e.clientX - $('dg-wf').getBoundingClientRect().left) * _hzPx();
function _onMark(hz) {                     // on a line, or between the two tones
  const half = _st.mode === 'RTTY' ? _st.shift / 2 : _st.mode === 'JTTY' ? 62 : 0;
  return Math.abs(hz - _st.f) <= half + 8 * _hzPx();
}
function _place(f) {
  const d = f - _st.f;
  _st.f = f; _st.mark += d; _st.space += d; if (!_st.lock) _st.txf = f;
  _marks(); _freqs();
}
function _grabMark(e) {
  if (e.button || !_vfoOk()) return;
  e.preventDefault(); e.currentTarget.setPointerCapture?.(e.pointerId);
  const hz = _hzAt(e), on = _onMark(hz);
  _drag = { x: e.clientX, hz, off: on ? _st.f - hz : 0, moved: false };
}
function _moveMark(e) {
  if (!_drag) { e.currentTarget.style.cursor = _onMark(_hzAt(e)) ? 'ew-resize' : ''; return; }
  if (!_drag.moved && Math.abs(e.clientX - _drag.x) < 3) return;
  _drag.moved = true;
  _place(Math.max(300, Math.min(2900, _hzAt(e) + _drag.off)));
}
function _dropMark(e) {
  const d = _drag; _drag = null;
  if (!d) return;
  if (!d.moved) {
    if (e.type !== 'pointerup') return;
    const f = Math.round(Math.max(300, Math.min(2900, d.hz)));
    if (!d.off) _place(f);
    return set({ f, snap: true });
  }
  _place(Math.round(_st.f)); _held = _st.f;
  set({ f: _st.f });
  clearTimeout(_heldT);
  _heldT = setTimeout(() => { _held = null; if (_late) { _st = { ..._st, ..._late }; _late = null; _draw(); } }, 1000);
}
/** A state sent before the server knew the new position must not move the
 *  marker back; if the change was refused, the true one is shown in the end. */
function _notOlder(m) {
  if (!_drag?.moved && (_held === null || Math.abs(m.f - _held) < 1)) { _held = _late = null; return m; }
  const { f, mark, space, txf, ...rest } = m;
  _late = { f, mark, space, txf };
  return rest;
}

// ── State from the server ───────────────────────────────────────────────────
function handleWS(m) {
  if (!_live || !_built) return;
  if (!_open && m.type === 'digi_state' && !m.data) return _stop();
  if (m.type === 'digi_wf') _wf(m);
  else if (m.type === 'digi_text') { if (m.snapshot) { clear(); if (m.text) _text(m.text, false); } else _text(m.text, !!m.tx); }
  else if (m.type === 'digi_info') {
    $('dg-tune').style.left = Math.max(0, Math.min(100, 50 + m.off * 2)) + '%';
    $('dg-tune').style.background = m.open ? 'var(--green)' : 'var(--dim)';
    $('dg-q').style.width = Math.round(Math.max(0, Math.min(1, (m.q - 0.4) / 0.6)) * 100) + '%';
  } else if (m.type === 'digi_state') { _st = { ..._st, ..._notOlder(m) }; _draw(); }
}
let _drawn = '';
function _draw() {
  if (!_built) return;
  const s = $('dg-status'); s.textContent = _t(_st.tx ? 'dg_tx' : 'dg_rx'); s.className = _st.tx ? 'on' : '';
  _freqs();
  const psk = _st.mode.startsWith('PSK');
  $('dg-mode').querySelectorAll('button').forEach(b => b.classList.toggle('active', b.dataset.m === (psk ? 'PSK' : _st.mode)));
  $('dg-psk').style.display = psk ? '' : 'none'; if (psk) $('dg-psk').value = _st.mode;
  $('dg-baud').value = _st.baud; $('dg-shift').value = _st.shift;
  $('dg-rtty').style.display = _st.mode === 'RTTY' ? '' : 'none';
  ['afc', 'rev', 'sql', 'lock'].forEach(k => $('dg-' + k).classList.toggle('on', !!_st[k]));
  $('dg-rev').style.display = _st.mode === 'RTTY' ? '' : 'none'; $('dg-sql').style.display = _st.mode === 'JTTY' ? 'none' : '';
  if (_drawn !== _st.mode) { _drawn = _st.mode; _bandList(); _macros(); _freqs(); }
  $('dg-usbd').style.display = _st.data ? 'none' : '';
  _marks();
}
function _setContest(on) {
  _contest = on; localStorage.setItem('digi_contest', on ? '1' : '0');
  if (!_built) return;
  $('dg-bn').classList.toggle('on', !on); $('dg-bz').classList.toggle('on', on);
  _fields(); _macros(); _check();
  if (on && !Contest.state) Contest.openStart(_st.mode === 'RTTY' ? 'RTTY' : 'DIGI');
}
function _fields() {
  const c = Contest.state, box = $('dg-ex'); if (!box) return;
  $('dg-normal').style.display = _contest ? 'none' : ''; $('dg-cinfo').style.display = _contest ? '' : 'none';
  const keep = _exch(), was = [...box.querySelectorAll('input')];
  box.innerHTML = _contest && c ? Contest.fields().map(f => `<label>${_esc(Contest.fieldName(f))}<input class="up" data-f="${f.k}" maxlength="20" value="${_esc(keep[f.k] || '')}"></label>`).join('')
    + (c.def.serial ? `<label>${_t('ct_nr_sent')}<b class="dg-nr">${Contest.nr(c.next)}</b></label>` : '') : '';
  Contest.keepAuto(was, box.querySelectorAll('input'));
  box.querySelectorAll('input').forEach(i => { i.oninput = _check; });
  if (_contest) $('dg-cinfo').innerHTML = c ? `<b>${_esc(c.name)}</b><span>${c.score.qsos} QSO · ${_t('ct_pts')} ${c.score.points}${c.def.mult.length ? ` × ${c.score.mults}` : ''}${c.score.factor > 1 ? ` × ${c.score.factor}` : ''}${c.score.bonus ? ` + ${c.score.bonus}` : ''} = <b>${c.score.total.toLocaleString()}</b></span><a data-a="x">${_t('ct_panel')}</a>`
    : `<a data-a="x">${_t('ct_choose')}</a>`;
  const a = $('dg-cinfo').querySelector('[data-a]'); if (a) a.onclick = () => Contest.open(_st.mode === 'RTTY' ? 'RTTY' : 'DIGI');
}

// ── Page ────────────────────────────────────────────────────────────────────
function _build() {
  const p = $('page-digi'); if (!p) return;
  p.innerHTML = `<div class="dg-l">
    <div class="dg-bar"><div class="wj-mode-switch" id="dg-mode" title="${_esc(_t('wj_mode_switch_title'))}">${['FT8', 'FT4', 'RTTY', 'PSK', 'JTTY'].map(m => `<button class="wj-mode-btn" data-m="${m}">${m}</button>`).join('')}</div><span id="dg-status"></span>
      <select id="dg-psk">${['PSK31', 'PSK63', 'PSK125'].map(m => `<option>${m}</option>`).join('')}</select>
      <span id="dg-rtty"><select id="dg-baud"><option value="45.45">45.45 Bd</option><option value="50">50 Bd</option><option value="75">75 Bd</option></select><select id="dg-shift"><option value="170">170 Hz</option><option value="200">200 Hz</option><option value="450">450 Hz</option></select></span>
      <button id="dg-usbd" class="warn">${_t('dg_usbd')}</button><span class="sp"></span>
      <button id="dg-bn">${_t('dg_normal')}</button><button id="dg-bz">${_t('dg_contest')}</button><span class="sp"></span>
      <span class="dg-ind" title="${_esc(_t('dg_tune_tip'))}"><i></i><b id="dg-tune"></b></span><span class="dg-ind q" title="${_esc(_t('dg_q_tip'))}"><b id="dg-q"></b></span>
      <button id="dg-afc" title="${_esc(_t('dg_afc_tip'))}">AFC</button><button id="dg-rev" title="${_esc(_t('dg_rev_tip'))}">REV</button><button id="dg-sql" title="${_esc(_t('dg_sql_tip'))}">${_t('dg_sql')}</button><button id="dg-lock" title="${_esc(_t('dg_lock_tip'))}">${_t('dg_lock')}</button></div>
    <div class="dg-bar dg-vfos">
      <select id="dg-band" title="${_esc(_t('wj_band_select_title'))}"></select>
      <div class="dg-vfo" id="dg-va" title="${_esc(_t('dg_vfo_tip'))}">A <b id="dg-fa"></b><i id="dg-ra"></i></div>
      <div class="dg-vfo" id="dg-vb" title="${_esc(_t('dg_vfo_tip'))}">B <b id="dg-fb"></b><i id="dg-rb"></i></div>
      <button id="dg-split" title="${_esc(_t('dg_split_tip'))}">SPLIT</button><button id="dg-swap" title="${_esc(_t('vfoab_title'))}">A↔B</button><button id="dg-a2b" title="${_esc(_t('vfoa2b_title'))}">A→B</button><span id="dg-df"></span></div>
    <div class="dg-wfbox"><canvas id="dg-wf" width="478" height="150"></canvas><div id="dg-marks"></div></div>
    <div id="dg-rx"></div>
    <div class="dg-send"><input id="dg-in" maxlength="600" autocomplete="off" placeholder="${_esc(_t('dg_in_ph'))}"><button class="go" id="dg-go">${_t('dg_send')}</button><button class="halt" id="dg-halt">STOP TX</button><button id="dg-clr">${_t('dg_clear')}</button></div>
    <div id="dg-macros"></div></div>
  <div class="dg-r"><div class="ct-h">${_t('dg_log')}</div><div id="dg-cinfo"></div>
    <div class="ct-grid"><label class="w">${_t('log_filter_call_lbl')}<input id="dg-call" class="up" maxlength="15" autocomplete="off"></label>
      <label>${_t('dg_rst_s')}<input id="dg-rs" value="599" maxlength="3"></label><label>${_t('dg_rst_r')}<input id="dg-rr" value="599" maxlength="3"></label></div>
    <div class="ct-grid" id="dg-ex"></div>
    <div class="ct-grid" id="dg-normal"><label>${_t('profile_name_lbl')}<input id="dg-name" maxlength="30"></label><label>QTH<input id="dg-qth" maxlength="40"></label>
      <label>${_t('log_th_locator')}<input id="dg-loc" class="up" maxlength="8"></label><label>${_t('dg_note')}<input id="dg-note" maxlength="120"></label></div>
    <div id="dg-info"></div><button class="go" id="dg-save">${_t('dg_save')}</button>
    <div class="ct-h">${_t('dg_heard')}</div><div id="dg-heard"></div></div>`;
  _built = true; _drawn = '';
  $('dg-mode').onclick = e => { const m = e.target.dataset.m; if (m) pick(m); };
  $('dg-psk').onchange = e => { localStorage.setItem('digi_psk', e.target.value); set({ mode: e.target.value }); };
  $('dg-band').onchange = e => { _toBand(e.target.value); e.target.blur(); };
  $('dg-baud').onchange = e => set({ baud: +e.target.value });
  $('dg-shift').onchange = e => set({ shift: +e.target.value });
  ['afc', 'rev', 'sql', 'lock'].forEach(k => { $('dg-' + k).onclick = () => set({ [k]: !_st[k] }); });
  [['dg-va', false], ['dg-vb', true]].forEach(([id, b]) => { $(id).onclick = () => _typeVfo(b); $(id).addEventListener('wheel', e => _wheelVfo(b, e), { passive: false }); });
  $('dg-split').onclick = () => { if (_vfoOk()) window.WS?.send({ type: 'digi_split', on: !S.split }); };
  $('dg-swap').onclick = () => { if (_vfoOk()) { UI.vfoSwap(); _freqs(); } };
  $('dg-a2b').onclick = () => { if (_vfoOk()) { UI.vfoCopy(); _freqs(); } };
  $('dg-usbd').onclick = () => window.WS?.send({ type: 'ft8_qsy', freq: S?.freq || 0, mode: 'USB-D' });
  $('dg-bn').onclick = () => _setContest(false); $('dg-bz').onclick = () => _setContest(true);
  const box = $('dg-wf').parentElement;
  box.onpointerdown = _grabMark; box.onpointermove = _moveMark; box.onpointerup = box.onpointercancel = _dropMark;
  const go = () => { const i = $('dg-in'); if (i.value.trim()) { send(_fill(i.value)); i.value = ''; } };
  $('dg-go').onclick = go; $('dg-in').onkeydown = e => { if (e.key === 'Enter') go(); };
  $('dg-halt').onclick = halt; $('dg-clr').onclick = clear; $('dg-rx').onclick = _pick; $('dg-save').onclick = log;
  $('dg-heard').onclick = e => { const d = e.target.closest('[data-c]'); if (d) setCall(d.dataset.c); };
  $('dg-call').oninput = _check;
  p.querySelector('.dg-r').onkeydown = e => { if (e.key === 'Enter' && e.target.tagName === 'INPUT') log(); };
  $('dg-bn').classList.toggle('on', !_contest); $('dg-bz').classList.toggle('on', _contest);
  _el = null; _fields(); _macros(); _draw(); _drawHeard();
}
function open() {
  if (!_built) { _build(); _loadUser(); }
  _open = true;
  Contest.load();
  clearTimeout(_idle);
  if (!_live) { _live = true; window.WS?.send({ type: 'digi_open' }); }
  $('dg-rx').scrollTop = $('dg-rx').scrollHeight;
}
/** The mode buttons at the top of both windows. Somebody without the radio
 *  only changes the window he looks at, never the mode of the operator. */
function pick(m) {
  const mine = window.VFO?.canControl ? VFO.canControl() : true, ft = m === 'FT8' || m === 'FT4';
  if (mine && (S.ptt || _st.tx)) return window.UI?.showToast(_t('dg_busy'), 'error');
  const page = ft ? 'wsjtx' : 'digi';
  if (!$('page-' + page).classList.contains('active')) window.UI?.setPage(page);
  else if (!mine) return window.UI?.radioBlockedToast?.();
  if (!mine) return;
  if (!ft) set({ mode: m === 'PSK' ? localStorage.getItem('digi_psk') || 'PSK31' : m });
  else if (window.WSJTX?.decodeMode?.() !== m) window.WSJTX?.setDecodeMode?.(m);
}
/** A spot from the DX cluster: the reported frequency is that of the mark
 *  tone (RTTY) or of the signal (PSK) - put it in the middle of the window. */
function openSpot(freq, mode, call) {
  const m = { RTTY: 'RTTY', PSK: 'PSK31', PSK31: 'PSK31', PSK63: 'PSK63', PSK125: 'PSK125', JTTY: 'JTTY' }[String(mode || '').toUpperCase()];
  if (!m) return false;
  window.WS?.send({ type: 'ft8_qsy', freq: Math.round(freq - (m === 'RTTY' ? 1500 + (_st.shift || 170) / 2 : 1500)), mode: 'USB-D' });
  window.UI?.setPage('digi');
  set({ mode: m, f: 1500, rev: false });
  if (call) setCall(String(call).toUpperCase());
  return true;
}
function _stop() { clearTimeout(_idle); _live = false; window.WS?.send({ type: 'digi_close' }); }
/** Another page was opened (log, rotator...): the text and the waterfall go on
 *  for LINGER, unless it is FT8/FT4 or the radio leaves the DATA mode. */
function close(page) {
  const left = _open;
  _open = false;
  if (!_live) return;
  if (page === 'wsjtx' || !_st.data) return _stop();
  window.WS?.send({ type: 'subscribe', channels: ['digi'], mode: 'add' });
  if (left) _idle = setTimeout(_stop, LINGER);
}
function reopen() { if (_live) window.WS?.send({ type: 'digi_open' }); }

document.addEventListener('contest:changed', () => { if (_built) { _fields(); _macros(); } });
document.addEventListener('keydown', e => {
  if (!_open || document.querySelector('.ct-overlay')) return;
  const f = e.key?.match(/^F([1-8])$/);
  if (f && !e.repeat && !e.ctrlKey && !e.altKey && !e.metaKey) { e.preventDefault(); e.stopImmediatePropagation(); runMacro(f[1] - 1); }
  else if (e.key === 'Escape' && _st.tx) { e.preventDefault(); halt(); }
}, true);
setInterval(() => { if (_open && _built) _freqs(); }, 500);
// Language switched: build the page again with the new texts
new MutationObserver(() => { if (_built) { const rx = $('dg-rx').innerHTML; _built = false; _build(); $('dg-rx').innerHTML = rx; } })
  .observe(document.documentElement, { attributes: true, attributeFilter: ['lang'] });

return { openSpot, pick, open, close, reopen, handleWS, send, halt, set, setCall };
})();
