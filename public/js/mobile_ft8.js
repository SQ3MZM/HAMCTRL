/**
 * mobile_ft8.js - the fixed "calls to me" window of the phone's FT8/FT4 tab.
 * Shows who is calling, whom the automation is working, what was received and
 * what goes out next. Display only: it reads the messages the server sends
 * anyway (wsjtx_decode, auto_qso_status, auto_seq_status after connecting,
 * ft8_tx_status, qso_logged); the
 * automation itself lives in webapp.py / qso_engine.py.
 */
window.MobileFT8 = (function () {
'use strict';
const $ = id => document.getElementById(id);
const t = k => window.I18n.t(k);
const GRID = /^[A-R]{2}\d{2}$/, CLOSING = /\s(RR73|RRR|73)$/;

let phase = 'idle';          // idle | call (heard, nobody answers yet) | qso | done
let call = '', state = '', auto = false, answered = false;
let rx = null, tx = null;    // {msg, t} / {msg, t, st: wait|on|sent, until}
let cq = false, last = null, seen = 0, clicked = { call: '', at: 0 };
const heard = new Map();     // call -> {snr, grid, rx}

const words = m => (m || '').toUpperCase().trim().split(/\s+/).map(w => w.replace(/^<|>$/g, ''));
const isCall = w => w.length > 2 && /\d/.test(w) && /[A-Z]/.test(w) && !GRID.test(w);
// The automation's messages go to everybody: whose contact is it?
const lock = () => window.AppState?.radio_lock || {};
const foreign = () => !!lock().locked && lock().user_id !== window.CurrentUser?.id;
const mine = () => (window.CurrentUser?.callsign || '').trim().toUpperCase();
const sender = w => w[0] === 'CQ' ? w.slice(1).find(isCall) : (isCall(w[1] || '') ? w[1] : '');
const hms = s => /^\d{6}$/.test(s || '') ? s.replace(/(..)(..)(..)/, '$1:$2:$3') : (s || '');

function begin(c, p) {
  if (c !== call || phase === 'idle' || phase === 'done') {
    call = c; tx = null; answered = false; state = '';
    rx = heard.get(c)?.rx || null;
    // the station called me, and it isn't one I have just tapped myself
    auto = !!rx && words(rx.msg)[0] === mine() && !(clicked.call === c && Date.now() - clicked.at < 5000);
  }
  phase = p; cq = false; seen = Date.now();
}

function onDecode(m) {
  if (m.is_tx) {
    if (words(m.message)[0] !== 'CQ') tx = { msg: m.message, t: m.timeStr, st: 'on' };
    return;
  }
  const w = words(m.message), from = sender(w);
  if (!from) return;
  const h = heard.get(from) || {}, g = w[w.length - 1];
  h.snr = m.snr; h.rx = { msg: m.message, t: m.timeStr };
  if (GRID.test(g) && g !== 'RR73') h.grid = g;
  heard.delete(from); heard.set(from, h);
  if (heard.size > 400) heard.delete(heard.keys().next().value);
  if (from === call && phase !== 'idle' && phase !== 'done') { rx = h.rx; seen = Date.now(); }
  else if (phase !== 'qso' && mine() && w[0] === mine() && !CLOSING.test(w.join(' '))) {
    call = ''; begin(from, 'call'); auto = true;
  }
}

function onMessage(m) {
  switch (m.type) {
    case 'wsjtx_decode': onDecode(m); break;
    case 'auto_qso_status':
      if (m.partner && m.state === 'DONE') { if (phase !== 'done') { begin(m.partner.toUpperCase(), 'done'); } }
      else if (m.partner && m.state !== 'IDLE') { begin(m.partner.toUpperCase(), 'qso'); state = m.state; }
      else { cq = false; if (phase === 'qso') { phase = 'idle'; call = ''; tx = null; } }
      break;
    case 'auto_seq_status':      // what is going on while the page connects
      if (m.partner && m.state && m.state !== 'IDLE' && m.state !== 'DONE') { begin(m.partner.toUpperCase(), 'qso'); state = m.state; }
      else if (m.state === 'IDLE' && phase === 'qso' && state) { phase = 'idle'; call = state = ''; tx = null; }
      if (m.cqCalling !== undefined && phase === 'idle') { cq = m.cqCalling; seen = Date.now(); }
      break;
    case 'ft8_tx_status': {
      const text = m.text || '', w = words(text);
      seen = Date.now();
      if (m.status === 'waiting' || m.status === 'starting') {
        if (w[0] === 'CQ') { cq = true; if (phase !== 'call') { phase = 'idle'; call = ''; } }
        // sent by hand; the last message to the previous station does not hide a new caller
        else if (phase !== 'done' && w[0] !== call && !(phase === 'call' && CLOSING.test(text))) begin(w[0], 'qso');
        tx = m.status === 'waiting' ? { msg: text, st: 'wait', until: Date.now() + (m.waitSeconds || 0) * 1000 }
                                    : { msg: text, st: 'on' };
      } else if (tx) {
        if (tx.st === 'on') { tx.st = 'sent'; if (words(tx.msg)[0] === call) answered = true; } else tx = null;
      }
      break;
    }
    case 'ft8_tx_halted': cq = false; tx = null; break;
    case 'qso_logged':
      if (m.qso && m.qso.user_id === window.CurrentUser?.id)
        last = { call: m.qso.call, s: m.qso.rst_sent, r: m.qso.rst_rcvd, t: m.qso.time_on };
      break;
    default: return;
  }
  render();
}
/** What this phone sends: a tapped station isn't "the automation started". */
function onSend(m) {
  if (m?.type === 'ft8_start_auto_qso') clicked = { call: (m.callDe || '').toUpperCase(), at: Date.now() };
}

// An entry nothing has happened to for a while is no longer news
function expire() {
  const idle = Date.now() - seen;
  if (cq && idle > 45000) { cq = false; tx = null; }
  if (phase !== 'idle' && idle > (phase === 'done' ? 90000 : 180000)) { phase = 'idle'; call = ''; tx = null; }
}

function put(id, s) { const e = $(id); if (e && e.textContent !== s) e.textContent = s; }
function render() {
  const box = $('m-me');
  if (!box) return;
  const rxOn = $('wj-own-rx-btn')?.classList.contains('active');
  const busy = phase !== 'idle', other = foreign() && (phase === 'qso' || phase === 'done' || cq);
  const calling = phase === 'call' || (phase === 'qso' && auto && !answered && !other);
  let title = t('m_me_title'), look = '';
  if (other) title = t('m_me_other').replace('{name}', lock().callsign || lock().username || '');
  else if ($('wj-hound-toggle')?.checked) title = $('wj-autoqso-status').textContent;
  else if (phase === 'call') title = t('m_me_calls_you');
  else if (calling) title = t('m_me_auto_answers');
  else if (phase === 'done') title = t('m_me_done');
  else if (phase === 'qso') title = t('m_me_state_' + (state || 'manual').toLowerCase());
  else if (cq) title = t('m_me_cq');
  else if (!rxOn) title = t('m_me_rx_off');
  if (calling) look = 'hot'; else if (busy || cq) look = 'qso';
  box.className = 'm-me ' + look;
  put('m-me-title', title);
  const h = heard.get(call) || {};
  put('m-me-call', busy ? call : cq ? 'CQ' : '');
  put('m-me-info', !busy ? '' : [window.WSJTX?.countryFor?.(call)?.name, h.grid,
    h.snr === undefined ? '' : (h.snr >= 0 ? '+' : '') + h.snr + ' dB'].filter(Boolean).join(' · '));
  put('m-me-rx', busy && rx ? rx.msg : ''); put('m-me-rx-t', busy && rx ? hms(rx.t) : '');
  const show = tx && (busy || cq);
  put('m-me-tx', show ? tx.msg : '');
  put('m-me-tx-l', t(!show || tx.st === 'wait' ? 'm_me_will_send' : tx.st === 'on' ? 'm_me_sending' : 'm_me_sent'));
  put('m-me-tx-t', !show ? '' : tx.st === 'wait' ? Math.max(0, Math.ceil((tx.until - Date.now()) / 1000)) + ' s'
    : tx.st === 'on' ? 'TX' : hms(tx.t));
  box.classList.toggle('tx', !!show && tx.st === 'on');
  $('m-me-lines').style.display = busy || cq ? '' : 'none';
  $('m-me-empty').style.display = busy || cq ? 'none' : '';
  put('m-me-empty-1', t(rxOn ? 'm_me_nobody' : 'm_me_rx_off_hint'));
  put('m-me-empty-2', rxOn ? t('m_me_hint') : '');
  $('m-me-start').style.display = rxOn ? 'none' : '';
  put('m-me-last', last ? `${t('m_me_logged')} ${last.call}   S ${last.s || '—'}   R ${last.r || '—'}` : '');
  // CQ and "skip" share one place: only one of them makes sense at a time
  $('m-cq-btn').style.display = phase === 'qso' ? 'none' : '';
  $('m-cq-btn').classList.toggle('active', cq);
  $('wj-autoqso-skip').style.display = phase === 'qso' ? '' : 'none';
}

function tick() {
  if (!$('tab-ft8')?.classList.contains('active')) return;
  const p = window.WSJTX?.decodeMode?.() === 'FT4' ? 7.5 : 15;
  $('m-cycle').style.width = ((Date.now() / 1000) % p) / p * 100 + '%';
  put('m-rx-hz', 'RX ' + ($('wj-rx-freq-input')?.value || '--'));
  put('m-tx-hz', 'TX ' + ($('wj-tx-freq-input')?.value || '--'));
  expire(); render();
}

function sheet(id) {
  document.querySelectorAll('.m-sheet').forEach(s => { s.hidden = s.id !== id; });
}
function cqOnly(on) {
  $('wj-cq-only-toggle').checked = on;
  $('m-seg-all').classList.toggle('active', !on); $('m-seg-cq').classList.toggle('active', on);
  window.WSJTX.toggleCqOnly();
}
window.addEventListener('app:ready', () => {
  window.WSJTX?.toggleCountryMode?.();          // country names, a flag alone is unreadable on some phones
  setInterval(tick, 500); render();
});
return { onMessage, onSend, sheet, cqOnly };
})();
