/**
 * mobile.js — HAMCTRL Mobile.
 *
 * REUSE, DON'T REINVENT: VFO/freq/mode/band/PTT/meters/lock/log below are
 * this page's OWN small implementation (same as v1) — simple enough that
 * duplicating a few lines is cheaper than pulling in ui.js's much larger,
 * desktop-DOM-coupled module for them.
 *
 * FT8/FT4 and CW, by contrast, are NOT reimplemented here at all. Those
 * panels reuse the real public/js/wsjtx.js and public/js/cw.js verbatim —
 * same safety-critical logic (FT8 "operator presence" watchdog, auto-QSO
 * state machine, TX macro templating, CW macro save/edit) as the desktop,
 * not a parallel hand-rolled copy that could silently diverge or drop a
 * safety check. mobile.html gives those panels the SAME element IDs
 * wsjtx.js/cw.js already target (wj-*, cw-*) — mobile.css just restyles
 * those same IDs/classes for touch. See the <script> boot order in
 * mobile.html: window.AppState/window.WS placeholders, then i18n.js (both
 * modules call I18n.t()), then cw.js/wsjtx.js, then this file — which
 * installs the REAL window.WS.send and forwards incoming WS messages to
 * CW.handleWS/WSJTX.handleWS.
 *
 * Deliberately does NOT include ws.js (auto-enables continuous Opus RX
 * audio on every connect regardless of subscribed channels — wrong for
 * mobile data — and derives its channel subscription from desktop-only
 * '.tab-btn.active' DOM).
 */
(function () {
'use strict';

const S = {
  connected: false,
  freq: 0, mode: '', bandwidth: 0,
  freqB: 0, vfo: 'VFOA', split: false,
  sMeter: 0, pwr: null, swr: null, alc: null,
  ptt: false,
  lock: { locked: false, user_id: null, username: '', callsign: '' },
  allBands: {}, enabledBands: [],
  allModes: [], enabledModes: [],
};

let ws = null;
let reconnectTimer = null;
let toastTimer = null;

function myUid() { return window.CurrentUser?.id ?? null; }
function iHaveLock() { return S.lock.locked && S.lock.user_id === myUid(); }

// Mirrors S.lock onto window.AppState.radio_lock too - shared modules
// reused verbatim on mobile (wsjtx.js's tuneToBand(), used by the FT8/FT4
// band-frequency selector) read the lock from window.AppState.radio_lock
// (desktop's ws.js convention), not from this file's own private S.lock.
// Missing this meant tuneToBand() always saw an undefined lock and
// silently refused ("radio busy" toast, zero WS traffic) for every
// non-admin mobile user - looked exactly like the band selector did
// nothing (admins bypass that check entirely, so this never showed up
// testing as admin).
function _syncLockToAppState() {
  window.AppState.radio_lock = { ...S.lock };
}
function canControl() { return iHaveLock(); }

function setLock(m) {
  S.lock = { locked: !!m.locked, user_id: m.user_id, username: m.username, callsign: m.callsign };
  _syncLockToAppState();
  renderLock(); renderLockedControls();
  // Microphone in readiness while this phone holds the TRX.
  window.MobileAudio?.setWarm?.(iHaveLock());
  if (!iHaveLock() && window.MobileAudio?.isMicActive?.()) window.MobileAudio.stopMicTx();
  keepAwake();
}

// Own frequency change. For a second the server may still report the old one.
let _freqSetAt = 0, _askFreqTimer = null;
function sendFreq(hz) {
  _freqSetAt = Date.now();
  wsSend({ type: 'freq', freq: hz });
}
function askFreqLater() {
  clearTimeout(_askFreqTimer);
  const left = 1050 - (Date.now() - _freqSetAt);
  _askFreqTimer = setTimeout(() => left > 0 ? askFreqLater() : wsSend({ type: 'freq_get' }), Math.max(0, left));
}

// Same precision/grouping as desktop's fmtFreq (ui.js) — 5 MHz decimals =
// 10 Hz resolution, matching the drag strip's own send granularity below.
function fmtFreq(hz) {
  if (!hz) return '-.---.--';
  const s = (hz / 1e6).toFixed(5);
  const [i, d] = s.split('.');
  return `${i}.${d.slice(0, 3)}.${d.slice(3)}`;
}

// Queueing fix - same reasoning as ui.js's showToast (desktop), kept in
// sync for mobile parity: a second toast used to silently cut off
// whatever was currently showing instead of waiting its turn.
let _toastQueue = [];
let _toastShowing = false;

function showToast(msg, level) {
  const el = document.getElementById('m-toast');
  if (!el) return;
  _toastQueue.push({ msg, level });
  if (_toastQueue.length > 4) _toastQueue.splice(0, _toastQueue.length - 4);
  if (!_toastShowing) _drainToastQueue();
}

function _drainToastQueue() {
  const el = document.getElementById('m-toast');
  const next = el && _toastQueue.shift();
  if (!next) { _toastShowing = false; return; }
  _toastShowing = true;
  el.textContent = next.msg;
  el.className = 'm-toast' + (next.level === 'error' ? ' error' : '');
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.hidden = true;
    setTimeout(_drainToastQueue, 250);
  }, 3500);
}
// wsjtx.js/cw.js report errors via window.UI?.showToast(...) — without
// this shim those calls silently no-op (optional-chained) and FT8/CW
// errors (e.g. "no CW authorization", radio-busy toasts) would vanish
// on mobile instead of reaching the operator.
window.UI = window.UI || {};
window.UI.showToast = showToast;
// Without the band wsjtx.js can't tell which stations are in the log already.
window.UI.getBandName = hz => findBand(hz) || '';
window.UI.radioBlockedToast = () => {
  const who = S.lock.callsign || S.lock.username;
  showToast(window.CurrentUser?.role === 'viewer' ? I18n.t('radio_blocked_viewer')
    : S.lock.locked && who ? I18n.t('radio_blocked_busy').replace('{holder}', who) : I18n.t('m_need_radio_tune'), 'error');
};
window.VFO = { canControl };      // asked by the FT8 waterfall before a marker is moved

// Same contract as desktop's UI.confirmModal (ui.js): a Promise-based
// yes/no modal, needed so radiolock.js's RadioLock.forceRelease() (reused
// verbatim, see mobile.html "Operatorzy" card) has something to await —
// without this shim window.UI?.confirmModal(...) silently resolves to
// undefined (optional chaining on a missing method), "!await undefined"
// is true, and the function returns before ever confirming — the admin
// "WYMUŚ" button would look clickable but do nothing.
let _confirmModalResolve = null;
function confirmModal(message, { title = I18n.t('common_confirm_title'), okLabel = 'OK', danger = false } = {}) {
  return new Promise((resolve) => {
    const modal = document.getElementById('confirm-modal');
    const msgEl = document.getElementById('confirm-modal-msg');
    const titleEl = document.getElementById('confirm-modal-title');
    const okBtn = document.getElementById('confirm-modal-ok');
    if (!modal || !msgEl) { resolve(false); return; }
    if (titleEl) titleEl.textContent = title;
    msgEl.textContent = message;
    if (okBtn) {
      okBtn.textContent = okLabel;
      okBtn.className = 'm-btn m-btn-sm' + (danger ? ' m-btn-red' : ' m-btn-amber');
    }
    _confirmModalResolve = resolve;
    modal.style.display = 'flex';
  });
}
function _confirmModalClose() {
  const modal = document.getElementById('confirm-modal');
  if (modal) modal.style.display = 'none';
}
function _confirmModalSubmit() {
  _confirmModalClose();
  _confirmModalResolve?.(true);
  _confirmModalResolve = null;
}
function _confirmModalCancel() {
  _confirmModalClose();
  _confirmModalResolve?.(false);
  _confirmModalResolve = null;
}
window.UI.confirmModal = confirmModal;
window.UI._confirmModalSubmit = _confirmModalSubmit;
window.UI._confirmModalCancel = _confirmModalCancel;

// ── WebSocket ────────────────────────────────────────────────────────────────
// A phone changing network keeps a dead link "open" for minutes. The server
// answers a ping at once, so 8 s without an answer means the link is gone.
let _lastMsg = 0, _probeAt = 0, _wasOpen = false;
function checkLink() {
  if (!ws || ws.readyState === WebSocket.CONNECTING) return;
  if (ws.readyState === WebSocket.OPEN) {
    // A page in the background is asked only once a minute, hence the probe.
    const now = Date.now();
    if (_probeAt <= _lastMsg) {
      if (now - _lastMsg > 4000) { _probeAt = now; ws.send('{"type":"ping"}'); }
      return;
    }
    if (now - _probeAt < 8000) return;
  }
  ws.onclose = ws.onmessage = null;
  try { ws.close(); } catch (e) {}
  S.connected = false;
  updateConnUI();
  connect();
}
setInterval(checkLink, 5000);
window.addEventListener('online', checkLink);
document.addEventListener('visibilitychange', () => { if (!document.hidden) { checkLink(); keepAwake(); } });

// The screen stays on while this phone holds the radio.
let _wake = null;
async function keepAwake() {
  if (!iHaveLock()) { _wake?.release().catch(() => {}); _wake = null; return; }
  if (!navigator.wakeLock || document.hidden || (_wake && !_wake.released)) return;
  try { _wake = await navigator.wakeLock.request('screen'); } catch (e) { /* battery saver */ }
}

function connect() {
  if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  const token = localStorage.getItem('token') || sessionStorage.getItem('ham_token') || '';
  const wsUrl = `${proto}://${location.host}/ws` + (token ? `?token=${encodeURIComponent(token)}` : '');
  ws = new WebSocket(wsUrl);

  ws.onopen = () => {
    S.connected = true;
    _lastMsg = Date.now();
    updateConnUI();
    ws.send(JSON.stringify({ type: 'subscribe', channels: ['ft8'] }));
    window.MobileAudio?.onLinkUp?.(_wasOpen);
    if (_wasOpen) loadLog();
    _wasOpen = true;
  };
  ws.onclose = () => {
    S.connected = false;
    updateConnUI();
    reconnectTimer = setTimeout(connect, 3000);
    window.Auth?.recheck?.();
  };
  ws.onerror = () => {};
  ws.onmessage = (e) => {
    _lastMsg = Date.now();
    if (typeof e.data !== 'string') return; // ignore any binary (audio) frames — never enabled, but be defensive
    let msg;
    try { msg = SrvMsg.tr(JSON.parse(e.data)); } catch (err) { return; }
    handleMessage(msg);
    // Reuse desktop's own FT8/CW logic verbatim (see file header) instead
    // of a parallel implementation here.
    try { window.WSJTX?.handleWS?.(msg); } catch (err) { console.warn('[mobile] WSJTX.handleWS error:', err); }
    try { window.MobileFT8?.onMessage?.(msg); } catch (err) { console.warn('[mobile] MobileFT8 error:', err); }
    try { window.CW?.handleWS?.(msg); } catch (err) { console.warn('[mobile] CW.handleWS error:', err); }
    try { window.CwSidetone?.handleWS?.(msg); } catch (err) { console.warn('[mobile] CwSidetone error:', err); }
    try { window.RotW?.handleWS?.(msg); } catch (err) { console.warn('[mobile] RotW.handleWS error:', err); }
    try { forwardToRadioFunctions(msg); } catch (err) { console.warn('[mobile] RadioFunctions forward error:', err); }
    // Relay buttons (relay_ui.js) reused verbatim from desktop - it already
    // refreshes on 'app:ready' + polls every 30s on its own, this just
    // makes toggles from other clients reflect instantly instead of
    // waiting for the next poll.
    try { window.RelayUI?.onWSMessage?.(msg); } catch (err) { console.warn('[mobile] RelayUI.onWSMessage error:', err); }
    try { window.Chat?.handleWS?.(msg); } catch (err) { console.warn('[mobile] Chat.handleWS error:', err); }
  };
}

// RadioFunctions (func-toggle buttons, RFPOWER/AF/.../WPM sliders) is
// reused the same way as WSJTX/CW above, but ws.js's per-type routing
// (the desktop dispatcher) isn't loaded here, so this mirrors just the
// handful of cases ws.js forwards to RadioFunctions.
function forwardToRadioFunctions(msg) {
  const RF = window.RadioFunctions;
  if (!RF) return;
  switch (msg.type) {
    case 'level_value':
    case 'rig_slider_ack':
      // Diagnostic — confirms whether the broadcast is even
      // arriving here, to tell a routing bug apart from the silent
      // set_level-failure case already fixed server-side (webapp.py
      // _handle_rig_slider).
      console.log(`[mobile] ${msg.type} id=${msg.id} value=${msg.value}`);
      RF.handleLevelValue?.(msg); break;
    case 'func_state': RF.handleFuncState?.(msg); break;
    case 'rig_features': RF.handleWsMessage?.(msg); break;
    case 'tuner': RF.handleLegacyFunc?.('tuner', msg); break;
    case 'preamp': RF.handleLegacyFunc?.('preamp', msg); break;
    case 'attenuator': RF.handleLegacyFunc?.('attenuator', msg); break;
    case 'power_state': RF.handlePowerState?.(!!msg.value); break;
  }
}

// While WE hold PTT, tell the server every 2 s that we're still here (see ws.js).
let _pttKeepTimer = null;
function _pttKeep(on) {
  clearInterval(_pttKeepTimer);
  _pttKeepTimer = on ? setInterval(() => wsSend({ type: 'ptt_keep' }), 2000) : null;
}
function wsSend(obj) {
  if (obj && obj.type === 'ptt') _pttKeep(!!obj.ptt);
  window.MobileFT8?.onSend?.(obj);
  if (!ws || ws.readyState !== WebSocket.OPEN) return false;
  ws.send(JSON.stringify(obj));
  return true;
}
// Installs the REAL sender for wsjtx.js/cw.js's bare `WS.send(...)` calls —
// mobile.html pre-declares a no-op placeholder so nothing throws before
// this runs (both modules capture `const S = window.AppState` and call
// `WS.send` at times that predate this script).
window.WS = { send: wsSend, ping: function () {} };

function handleMessage(msg) {
  switch (msg.type) {
    case 'init':
      if (msg.freq) S.freq = msg.freq;
      if (msg.freqB) S.freqB = msg.freqB;
      if (msg.mode) S.mode = msg.mode;
      if (msg.bandwidth) S.bandwidth = msg.bandwidth;
      if (typeof msg.split === 'boolean') S.split = msg.split;
      if (msg.vfo) S.vfo = msg.vfo;
      if (typeof msg.ptt === 'boolean') S.ptt = msg.ptt;
      S.rigDisconnectedSince = msg.rigDisconnectedSince ?? null;
      updateRigDisconnectBadge();
      renderFreq(); updateModeActive(); updateBandActive(); updateVfoActive(); renderSplit(); renderPTT();
      window.RadioFunctions?.syncStates?.({ vfo: S.vfo, split: S.split, preamp: msg.preamp, attenuator: msg.attenuator, tuner: msg.tuner });
      if (msg.filterNum) document.getElementById('bw-select').value = String(msg.filterNum);
      if (typeof msg.rigPowerOn === 'boolean') {
        window.AppState.rigPowerOn = msg.rigPowerOn;
        window.RadioFunctions?.handlePowerState?.(msg.rigPowerOn);
      }
      // init carries the same online/requests/locked fields RadioLock's
      // own handleWS expects (see ws.js on desktop, "Pass the operator
      // state to OpPanel") - without this the "Operatorzy" card stayed
      // empty until the NEXT unrelated online_update/radio_lock_state
      // broadcast happened to arrive.
      window.OpPanel?.handleWS?.(msg);
      // The radio may have changed hands while there was no link. Before the
      // user is known the state comes with the page start (app:ready below).
      if (window.CurrentUser && msg.locked !== undefined) setLock(msg);
      if (!S.ptt) _pttKeep(false);
      break;
    case 'freq':
      // A reading from before this phone's own change: ask again a moment later
      if (Date.now() - _freqSetAt < 1000) { askFreqLater(); break; }
      S.freq = msg.freq; renderFreq(); updateBandActive();
      break;
    case 'freqB':
      S.freqB = msg.freqB; renderFreq();
      break;
    case 'split':
      S.split = !!msg.split; if (msg.freqB != null) S.freqB = msg.freqB;
      renderFreq(); renderSplit();
      window.RadioFunctions?.syncStates?.({ split: S.split });
      break;
    case 'vfo':
      S.vfo = msg.vfo; updateVfoActive();
      window.RadioFunctions?.syncStates?.({ vfo: S.vfo });
      break;
    case 'mode':
      S.mode = msg.mode; if (msg.bandwidth) S.bandwidth = msg.bandwidth;
      updateModeActive(); // also mirrors S.mode into window.AppState
      if (msg.filterNum) {
        const sel = document.getElementById('bw-select');
        if (sel) sel.value = String(msg.filterNum);
      }
      break;
    case 'rig_disconnected':
      S.rigDisconnectedSince = msg.since ?? null;
      updateRigDisconnectBadge();
      break;
    case 'smeter':
      S.sMeter = msg.value ?? 0; renderMeters();
      break;
    case 'txmeter':
      if (msg.meter === 'PWR') S.pwr = msg.value;
      else if (msg.meter === 'SWR') S.swr = msg.value;
      else if (msg.meter === 'ALC') S.alc = msg.value;
      else break;
      renderMeters();
      break;
    case 'ptt':
      S.ptt = !!msg.ptt; renderPTT();
      if (!msg.ptt) _pttKeep(false);
      // See ws.js's 'ptt' case for why - any real TX (manual or automatic
      // FT8/Hound) counts as proof of presence for the FT8 safety timer.
      if (msg.ptt) window.FT8Timer?.reset();
      break;
    case 'radio_lock_state':
      setLock(msg);
      window.OpPanel?.handleWS?.(msg);
      break;
    case 'online_update':
      // The "Operatorzy" card (op-list/op-btn-*,
      // reused from radiolock.js) needs BOTH this (who's online) and
      // radio_lock_state above (who holds the radio) to render correctly;
      // desktop's ws.js handles them with the same single case, mirrored here.
      window.OpPanel?.handleWS?.(msg);
      break;
    case 'radio_request':
    case 'radio_request_received':
      // Shows the non-blocking "ktoś prosi o radio" toast (radiolock.js's
      // own _showRequestToast, works anywhere on the page - no dependency
      // on which tab is open or the Operatorzy card being visible).
      window.OpPanel?.handleRequest?.(msg);
      break;
    case 'radio_lock_idle':
      window.OpPanel?.handleIdle?.(msg);
      break;
    case 'radio_request_rejected':
      window.OpPanel?.handleRejected?.(msg);
      break;
    case 'audio_warning':
      showToast('🔊 ' + (msg.msg || ''), 'error');
      break;
    case 'toast':
      showToast(msg.msg || msg.message || '', msg.level);
      break;
    case 'radio_locked':
      // Generic radio_lock rejection for anything in the backend's
      // _CONTROL_TYPES set (webapp.py ~5150) — webrtc_offer (mic TX) is
      // one of them. Normal PTT already pre-checks canControl() before
      // ever sending, so this mostly matters as a defense-in-depth path.
      showToast(msg.message || I18n.t('m_radio_locked_generic'), 'error');
      break;
    case 'webrtc_answer':
      window.MobileAudio?.onAnswer?.(msg);
      break;
    case 'webrtc_ice':
      window.MobileAudio?.onRemoteIce?.(msg);
      break;
    case 'webrtc_error':
      window.MobileAudio?.onWebrtcError?.(msg);
      break;
    case 'webrtc_rx_offer':
      window.MobileAudio?.onRxOffer?.(msg);
      break;
    case 'webrtc_rx_error':
      window.MobileAudio?.onRxWebrtcError?.(msg);
      break;
    case 'config_update':        // bands or modes changed by the administrator
      loadBandsConfig();
      break;
    case 'qso_logged':
      if (msg.qso && msg.qso.user_id === myUid()) loadLog();   // sent to everybody
      break;
    // auto_qso_status / auto_seq_status / wsjtx_decode /
    // ft8_tx_status / cw_sending / ... are NOT handled here — they're
    // rendered by the real WSJTX.handleWS / CW.handleWS forwarded above.
  }
}

function updateConnUI() {
  const dot = document.getElementById('m-conn-dot');
  const label = document.getElementById('m-conn-label');
  dot.className = 'm-dot' + (S.connected ? ' ok' : '');
  label.textContent = S.connected ? I18n.t('m_conn_connected') : I18n.t('m_conn_connecting');
}

// "Radio disconnected for Xs" badge - mobile equivalent of ui.js's
// updateDisconnectBadge. Distinct from S.connected/updateConnUI above,
// which is only the WS link to the server - the server's own CI-V link to
// the radio can drop while the WS stays up (exactly the case this is for:
// a CI-V read error used to kill radio control silently, with no visible
// sign on either desktop or mobile beyond a server-console log line).
let _mRigDisconnTicker = null;
function updateRigDisconnectBadge() {
  const badge = document.getElementById('m-rig-disconnected-badge');
  if (!badge) return;
  if (!S.rigDisconnectedSince) {
    badge.style.display = 'none';
    if (_mRigDisconnTicker) { clearInterval(_mRigDisconnTicker); _mRigDisconnTicker = null; }
    return;
  }
  const render = () => {
    const elapsed = Math.max(0, Math.floor(Date.now() / 1000 - S.rigDisconnectedSince));
    const h = Math.floor(elapsed / 3600), m = Math.floor((elapsed % 3600) / 60), s = elapsed % 60;
    const pad = n => String(n).padStart(2, '0');
    const dur = h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
    badge.textContent = `⚠ ${I18n.t('rig_disconnected_badge')} ${dur}`;
  };
  render();
  badge.style.display = 'inline';
  if (!_mRigDisconnTicker) _mRigDisconnTicker = setInterval(render, 1000);
}

// ── Tabs ─────────────────────────────────────────────────────────────────────
let _ft8Inited = false;
function initTabs() {
  document.querySelectorAll('.m-tab').forEach(btn => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  });
}
function switchTab(name) {
  document.querySelectorAll('.m-tab').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  document.querySelectorAll('.m-tabpanel').forEach(p => p.classList.toggle('active', p.id === 'tab-' + name));
  if (name === 'ft8') {
    // WSJTX.init() (below) runs once, eagerly, at boot — while this tab is
    // still hidden behind Radio (display:none). The waterfall needs the
    // canvas to have real pixel dimensions to init WebGL, and a
    // display:none canvas has none, so the scope silently gives up after
    // ~2s of retries and never gets another chance -> permanently blank
    // waterfall. Re-trigger just the scope init here, every time this tab
    // is opened, now that the canvas is actually visible and sized —
    // WSJTXScope.init() is cheap/safe to call again (no-op once WebGL is
    // already running).
    window.WSJTXScope?.init?.();
  }
  if (name === 'ft8' && !_ft8Inited) {
    _ft8Inited = true;
    try { window.FT8Timer?.init?.(); } catch (e) {}
    try { window.WSJTX?.init?.(); window.WSJTX?.loadWorkedCalls?.(); } catch (e) { console.warn('[mobile] WSJTX.init error:', e); }
  }
}

// ── Radio lock ───────────────────────────────────────────────────────────────
function renderLock() {
  const statusEl = document.getElementById('m-lock-status');
  const btn = document.getElementById('m-lock-btn');
  if (!S.lock.locked) {
    statusEl.textContent = I18n.t('m_radio_free_short');
    btn.textContent = I18n.t('m_take_radio_btn');
    btn.className = 'm-btn m-btn-amber m-btn-sm';
  } else if (iHaveLock()) {
    statusEl.textContent = I18n.t('m_radio_busy_you');
    btn.textContent = I18n.t('m_release_btn');
    btn.className = 'm-btn m-btn-red m-btn-sm';
  } else {
    statusEl.textContent = I18n.t('m_radio_busy_by').replace('{name}', S.lock.callsign || S.lock.username);
    btn.textContent = I18n.t('m_request_btn');
    btn.className = 'm-btn m-btn-amber m-btn-sm';
  }
}

async function toggleLock() {
  try {
    if (iHaveLock()) {
      await fetch('/api/radio/release', { method: 'POST' });
    } else {
      const r = await fetch('/api/radio/request', { method: 'POST' });
      const d = await r.json().catch(() => ({}));
      if (r.ok && d.granted === false) showToast(d.message || I18n.t('m_request_sent_short'));
      else if (!r.ok) showToast(d.error || I18n.t('status_error_generic'), 'error');
    }
  } catch (e) { showToast(I18n.t('m_network_error'), 'error'); }
}

// Permissions first (auth.js), then: nothing without the radio
function renderLockedControls() {
  if (window.CurrentUser && window.Auth) window.Auth.reapplyPermissions();
  else _lockControls();
}
window.addEventListener('app:permissions', _lockControls);
function _lockControls() {
  const enabled = canControl();
  if (!enabled) document.querySelectorAll('button[data-perm-disable], input[data-perm-disable]').forEach(el => { el.disabled = true; });
  document.querySelectorAll('#m-mode-row .m-chip, #m-band-row .m-chip, #bw-select, #preamp-select, #att-select, #rig-dynamic-sliders input')
    .forEach(c => { c.disabled = !enabled; });
  const strip = document.getElementById('m-freq-strip');
  if (strip) strip.dataset.disabled = enabled ? '0' : '1';
}

// ── Frequency / mode / bands (VFO A only — matches desktop's own
// sendFreq()/tuneToBand(), which always target VFO A too; VFO B is a
// separate, simpler read+swap+equalize control below, not independently
// drag-tunable on mobile). ─────────────────────────────────────────────────
function renderFreq() {
  rememberBand();
  document.getElementById('m-freq').textContent = fmtFreq(S.freq);
  document.getElementById('m-freq-other').textContent = fmtFreq(S.freqB);
  // qsolog.js::quickLog() reads window.AppState.freq for the logged QSO's
  // band/frequency (const S = window.AppState there, a DIFFERENT object
  // than this file's own S) — keep it mirrored.
  window.AppState.freq = S.freq;
  renderLogNow();
}
// Band and mode the contact will be logged with
function renderLogNow() {
  document.getElementById('m-qlog-now').textContent = [findBand(S.freq), S.mode].filter(Boolean).join(' · ');
}

function buildModeChips() {
  const row = document.getElementById('m-mode-row');
  const modes = S.enabledModes.length ? S.enabledModes : ['USB', 'LSB', 'AM', 'FM', 'CW'];
  row.innerHTML = modes.map(m => `<button class="m-chip" data-mode="${m}">${m}</button>`).join('');
  row.querySelectorAll('.m-chip').forEach(btn => {
    btn.addEventListener('click', () => {
      if (!canControl()) { showToast(I18n.t('m_need_radio_mode'), 'error'); return; }
      S.mode = btn.dataset.mode;
      updateModeActive();
      wsSend({ type: 'mode', mode: S.mode });
    });
  });
  updateModeActive();
  renderLockedControls();
}

function updateModeActive() {
  rememberBand();
  window.AppState.mode = S.mode; // see renderFreq() note on window.AppState mirroring
  renderLogNow();
  window.QSOLog?.updateRstDefaults?.(S.mode);
  document.querySelectorAll('#m-mode-row .m-chip').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.mode === S.mode);
  });
}

function buildBandChips() {
  const row = document.getElementById('m-band-row');
  const bands = S.enabledBands.length ? S.enabledBands : Object.keys(S.allBands);
  row.innerHTML = bands.map(b => {
    const r = S.allBands[b];
    if (!r) return '';
    return `<button class="m-chip" data-band="${b}" data-freq="${r.def}">${b}</button>`;
  }).join('');
  row.querySelectorAll('.m-chip').forEach(btn => {
    btn.addEventListener('click', () => {
      if (!canControl()) { showToast(I18n.t('m_need_radio_band'), 'error'); return; }
      const last = bandMemory()[btn.dataset.band];
      S.freq = last?.freq || parseInt(btn.dataset.freq, 10);
      S.mode = last?.mode || S.mode;
      renderFreq(); updateModeActive(); updateBandActive();
      sendFreq(S.freq);
      if (S.mode) wsSend({ type: 'mode', mode: S.mode });
    });
  });
  updateBandActive();
  renderLockedControls();
}

// Last frequency and mode on each band; the same store as the desktop page (ui.js).
function bandMemory() {
  try { return JSON.parse(localStorage.getItem('bandFreq_' + (myUid() || 'default')) || '{}'); } catch (e) { return {}; }
}
let _bandMemTimer = null;
function rememberBand() {
  clearTimeout(_bandMemTimer);
  _bandMemTimer = setTimeout(() => {
    const band = findBand(S.freq);
    if (!band || !S.mode || !iHaveLock()) return;      // not what another operator tunes
    const mem = bandMemory();
    mem[band] = { freq: S.freq, mode: S.mode, ts: Date.now() };
    try { localStorage.setItem('bandFreq_' + (myUid() || 'default'), JSON.stringify(mem)); } catch (e) {}
  }, 2000);
}

function updateBandActive() {
  const cur = findBand(S.freq);
  document.querySelectorAll('#m-band-row .m-chip').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.band === cur);
  });
}

function findBand(hz) {
  for (const [name, r] of Object.entries(S.allBands)) {
    if (hz >= r.min && hz <= r.max) return name;
  }
  return null;
}

async function loadBandsConfig() {
  try {
    const [rb, rm] = await Promise.all([fetch('/api/config/bands'), fetch('/api/config/modes')]);
    const db = await rb.json(), dm = await rm.json();
    S.allBands = db.allBands || {};
    S.enabledBands = db.enabledBands || [];
    S.allModes = dm.allModes || [];
    S.enabledModes = dm.enabledModes || [];
    buildModeChips();
    buildBandChips();
    window.WSJTX?.rerender?.();   // the bands are known now
  } catch (e) { console.warn('[mobile] loadBandsConfig error:', e); }
}

// ── VFO A/B, split — own small implementation (ui.js's vfoSwap/vfoCopy/
// toggleSplit/vfoSelect are each only a few lines; pulling in the whole
// desktop-DOM-coupled ui.js module for them isn't worth it, unlike
// FT8/CW above). Same optimistic-update pattern as freq/mode: 'freqB' is
// broadcast with skip=ws (see webapp.py ~5458), so the sender needs a
// local update before sending, same as mode/band chips in v1.
function updateVfoActive() {
  const [a, b] = document.querySelectorAll('#m-vfo-btn span');
  a.classList.toggle('active', S.vfo !== 'VFOB');
  b.classList.toggle('active', S.vfo === 'VFOB');
}

function renderSplit() {
  document.getElementById('m-split-btn')?.classList.toggle('active', S.split);
}

function vfoToggle() {
  if (!canControl()) { showToast(I18n.t('m_take_radio_btn'), 'error'); return; }
  S.vfo = S.vfo === 'VFOB' ? 'VFOA' : 'VFOB';
  updateVfoActive();
  wsSend({ type: 'vfo', vfo: S.vfo });
}

// swap/equalize use the native CI-V 07 B0/A0 commands (civ.py::vfo_swap/
// vfo_equalize) via {type:'vfo_op'} - the radio does the copy/swap
// atomically, and the server broadcasts back the real post-op freq/freqB.
// Previously these sent {type:'freqB'} (CI-V 25 01, unselected-VFO
// frequency set) fire-and-forget with no ACK check - looked right in the
// UI (optimistic local update below), but per Hamlib's own icom.c this
// command isn't reliably supported/ACKed on every rig (it defaults to
// ASSUMING it fails until a live probe proves otherwise), which matches
// the observed symptom: display updates, but the radio's real
// VFO B still has the old frequency once you actually switch to it or
// engage split.
function vfoSwap() {
  if (!canControl()) { showToast(I18n.t('m_take_radio_btn'), 'error'); return; }
  [S.freq, S.freqB] = [S.freqB, S.freq];
  renderFreq(); updateBandActive();
  wsSend({ type: 'vfo_op', op: 'swap' });
}

function vfoEqualize() {
  if (!canControl()) { showToast(I18n.t('m_take_radio_btn'), 'error'); return; }
  S.freqB = S.freq;
  renderFreq();
  wsSend({ type: 'vfo_op', op: 'equalize' });
}

function toggleSplit() {
  if (!canControl()) { showToast(I18n.t('m_take_radio_btn'), 'error'); return; }
  S.split = !S.split;
  renderSplit();
  wsSend({ type: 'split', split: S.split, freqB: S.freqB });
}

// Tuning buttons
function step(hz) {
  if (!canControl()) { showToast(I18n.t('m_need_radio_tune'), 'error'); return; }
  if (!S.freq) return;
  S.freq = Math.round((S.freq + hz) / 10) * 10;
  renderFreq(); updateBandActive();
  sendFreq(S.freq);
}

// ── Frequency drag strip (VFO A) ─────────────────────────────────────────────
function initFreqStrip() {
  const strip = document.getElementById('m-freq-strip');
  let dragging = false, lastX = 0, lastT = 0, dragBand = null, lastSentAt = 0, pendingFreq = null;

  function clamp(hz) {
    if (dragBand) return Math.min(Math.max(hz, dragBand.min - 5000), dragBand.max + 5000);
    return Math.min(Math.max(hz, 100000), 470000000);
  }

  function sendMaybe(force) {
    if (pendingFreq == null) return;
    const now = performance.now();
    if (!force && now - lastSentAt < 50) return;
    lastSentAt = now;
    sendFreq(Math.round(pendingFreq / 10) * 10);
  }

  strip.addEventListener('pointerdown', (e) => {
    if (strip.dataset.disabled === '1') return;
    if (!canControl()) { showToast(I18n.t('m_need_radio_tune'), 'error'); return; }
    dragging = true;
    strip.classList.add('dragging');
    strip.setPointerCapture(e.pointerId);
    lastX = e.clientX; lastT = performance.now();
    pendingFreq = S.freq;
    const bn = findBand(S.freq);
    dragBand = bn ? S.allBands[bn] : null;
  });

  strip.addEventListener('pointermove', (e) => {
    if (!dragging) return;
    const now = performance.now();
    const dx = e.clientX - lastX;
    const dt = Math.max(1, now - lastT);
    const velocity = Math.abs(dx) / dt; // px/ms
    const hzPerPixel = Math.min(1500, Math.max(15, velocity * 500));
    pendingFreq = clamp(pendingFreq + dx * hzPerPixel);
    S.freq = pendingFreq;
    renderFreq();
    lastX = e.clientX; lastT = now;
    sendMaybe(false);
  });

  function endDrag(e) {
    if (!dragging) return;
    dragging = false;
    strip.classList.remove('dragging');
    try { strip.releasePointerCapture(e.pointerId); } catch (err) {}
    sendMaybe(true);
    S.freq = Math.round(pendingFreq / 10) * 10;
    renderFreq(); updateBandActive();
    pendingFreq = null; dragBand = null;
  }
  strip.addEventListener('pointerup', endDrag);
  strip.addEventListener('pointercancel', endDrag);
  strip.addEventListener('pointerleave', (e) => { if (dragging && e.pointerType === 'mouse') endDrag(e); });
}

// ── Meters ───────────────────────────────────────────────────────────────────
// S-meter: 0..9 = S0..S9, 9..15 = S9+0..+60 dB (same scale as ui.js)
function renderMeters() {
  const put = (id, text, color) => {
    const el = document.getElementById(id);
    el.textContent = text; el.style.color = color || '';
  };
  const v = S.sMeter || 0;
  put('m-smeter', v <= 9 ? `S${Math.round(v)}` : `S9+${Math.round((v - 9) * 10)} dB`, v > 9 ? '#fbbf24' : '');
  const pct = Math.min(100, v <= 9 ? v / 9 * 57 : 57 + (v - 9) / 6 * 43);
  document.getElementById('m-smeter-bar').style.clipPath = `inset(0 ${100 - pct}% 0 0)`;
  put('m-pwr', S.pwr == null ? '--' : Math.round(S.pwr) + '%');
  put('m-swr', S.swr == null ? '--' : S.swr >= 10 ? '>10' : S.swr.toFixed(1), S.swr == null ? '' : S.swr > 3 ? 'var(--red)' : S.swr > 2 ? 'var(--amber)' : '#4ade80');
  put('m-alc', S.alc == null ? '--' : Math.round(S.alc) + '%');
}

// ── PTT (press-and-hold — see plan for why not a toggle) ────────────────────
function initPTT() {
  const btn = document.getElementById('m-ptt-btn');
  // Same as desktop (ui.js setPTT): the mic is attached first and the
  // radio keyed once audio actually flows (no dead carrier), and after
  // release the audio keeps flowing for PTT_TAIL_MS so the end of the last
  // word isn't cut off. Pressing again within the tail just continues.
  const PTT_TAIL_MS = 150;
  let held = false;
  let tailTimer = null;
  function down(e) {
    if (btn.disabled) return;
    if (!canControl()) { showToast(I18n.t('m_need_radio_tx'), 'error'); return; }
    btn.setPointerCapture(e.pointerId);
    held = true;
    if (tailTimer) { clearTimeout(tailTimer); tailTimer = null; return; }
    const ma = window.MobileAudio;
    if (!ma?.startMicTx) { wsSend({ type: 'ptt', ptt: true }); return; }
    ma.startMicTx().then(ok => {
      if (ok && (held || tailTimer)) wsSend({ type: 'ptt', ptt: true });
    });
  }
  function up(e) {
    try { btn.releasePointerCapture(e.pointerId); } catch (err) {}
    held = false;
    if (tailTimer) return;
    tailTimer = setTimeout(() => {
      tailTimer = null;
      if (held) return;
      wsSend({ type: 'ptt', ptt: false });
      window.MobileAudio?.stopMicTx?.();
    }, PTT_TAIL_MS);
  }
  btn.addEventListener('pointerdown', down);
  btn.addEventListener('pointerup', up);
  btn.addEventListener('pointercancel', up);
  btn.addEventListener('pointerleave', (e) => { if (e.pointerType === 'mouse' && S.ptt) up(e); });
}

let _shownPtt = false;
function renderPTT() {
  if (S.ptt && !_shownPtt) { S.pwr = S.swr = S.alc = null; renderMeters(); }   // not the previous transmission
  _shownPtt = S.ptt;
  document.getElementById('m-meterbox').classList.toggle('tx', S.ptt);
  const btn = document.getElementById('m-ptt-btn');
  btn.classList.toggle('active', S.ptt);
  btn.textContent = S.ptt ? I18n.t('m_ptt_on') : 'PTT';
}

// ── CW macro grid — tap = CW.sendMacro(id), long-press = CW.startEdit(id).
// The grid/status/edit-modal DOM all reuse cw.js's own IDs (see
// mobile.html) — cw.js itself owns loading/saving/rendering/sending; this
// is only the touch-gesture glue tap vs. long-press requires (a plain
// onclick can't tell those apart, desktop uses dblclick instead).
function initCwMacroGestures() {
  document.querySelectorAll('#cw-macros-grid .m-macro-card').forEach(card => {
    const id = parseInt(card.dataset.id, 10);
    let pressTimer = null, longPressed = false;
    card.addEventListener('pointerdown', () => {
      longPressed = false;
      pressTimer = setTimeout(() => { longPressed = true; window.CW?.startEdit?.(id); }, 550);
    });
    const cancelTimer = () => clearTimeout(pressTimer);
    card.addEventListener('pointerup', () => {
      cancelTimer();
      if (!longPressed) {
        if (!canControl()) { showToast(I18n.t('m_need_radio_cw'), 'error'); return; }
        window.CW?.sendMacro?.(id);
      }
    });
    card.addEventListener('pointerleave', cancelTimer);
    card.addEventListener('pointercancel', cancelTimer);
  });
}

// ── Manual frequency entry (tap on #m-freq / #m-freq-other) ──────────────
let _freqEditVfo = null; // 'A' | 'B' — which display was tapped

function openFreqEdit(vfo) {
  if (!canControl()) { showToast(I18n.t('m_need_radio_freq'), 'error'); return; }
  _freqEditVfo = vfo;
  const title = document.getElementById('m-freq-edit-title');
  if (title) title.textContent = I18n.t('m_freq_vfo_title').replace('{vfo}', vfo);
  const input = document.getElementById('m-freq-edit-input');
  if (input) {
    const hz = vfo === 'B' ? S.freqB : S.freq;
    input.value = hz ? String((hz / 1e6).toFixed(6)).replace(/0+$/, '').replace(/\.$/, '') : '';
  }
  const modal = document.getElementById('m-freq-edit-modal');
  if (modal) modal.style.display = 'flex';
  input?.focus();
}

function closeFreqEdit() {
  const modal = document.getElementById('m-freq-edit-modal');
  if (modal) modal.style.display = 'none';
  _freqEditVfo = null;
}

function saveFreqEdit() {
  const input = document.getElementById('m-freq-edit-input');
  // "14.074.55" (as displayed), "14,074", MHz, kHz (14074) or Hz
  const [mhz, ...rest] = (input?.value || '').replace(/\s/g, '').replace(/,/g, '.').split('.');
  const raw = mhz + (rest.length ? '.' + rest.join('') : ''), v = /^\d+(\.\d*)?$/.test(raw) ? parseFloat(raw) : 0;
  const hz = Math.round(v < 1000 ? v * 1e6 : v < 1e6 ? v * 1e3 : v);
  if (hz < 100000 || hz > 11e9) { showToast(I18n.t('m_invalid_freq'), 'error'); return; }
  if (_freqEditVfo === 'B') {
    S.freqB = hz;
    renderFreq();
    wsSend({ type: 'freqB', freqB: hz });
  } else {
    S.freq = hz;
    renderFreq();
    sendFreq(hz);
  }
  closeFreqEdit();
}

// ── QSO log ──────────────────────────────────────────────────────────────────
let _log = [], _logTotal = 0, _logAsk = 0, _logBusy = false, _editQso = null;

const logDay = d => String(d || '').replace(/\D/g, '').replace(/(....)(..)(..)/, '$3.$2.$1');
const logTime = t => String(t || '').replace(/\D/g, '').slice(0, 4).replace(/(..)(..)/, '$1:$2');

function logDayTitle(d) {
  const utc = off => new Date(Date.now() - off * 864e5).toISOString().slice(0, 10).replace(/-/g, '');
  const name = d === utc(0) ? 'm_log_today' : d === utc(1) ? 'm_log_yesterday' : '';
  return (name ? I18n.t(name) + ', ' : '') + logDay(d);
}

// Everything here was typed by an operator or came from an imported file: esc()
function renderLog() {
  const list = document.getElementById('m-log-list');
  if (!_log.length) {
    list.innerHTML = `<div class="m-log-empty">${I18n.t(logSearch() ? 'm_log_nothing' : 'm_log_empty')}</div>`;
    return;
  }
  let day = null;
  list.innerHTML = _log.map((q, i) => {
    const d = String(q.qso_date || '').replace(/\D/g, '');
    const head = d === day ? '' : `<div class="m-log-day">${logDayTitle(d)}</div>`;
    day = d;
    const where = [window.WSJTX?.countryFor?.(q.call)?.name || q.country, q.gridsquare].filter(Boolean).join(' · ');
    return head + `<button class="m-log-item" onclick="Mobile.openQso(${i})">
      <span><b>${esc(q.call)}</b><small>${esc(where) || '&nbsp;'}</small></span>
      <span>${esc(q.band)} ${esc(q.mode)}<i>S ${esc(q.rst_sent) || '-'} R ${esc(q.rst_rcvd) || '-'}</i><small>${logTime(q.time_on)} UTC</small></span>
    </button>`;
  }).join('');
}

const logSearch = () => document.getElementById('m-log-search').value.trim().toUpperCase();

// Own contacts only (without user_id an admin gets everybody's). `more` = the next page.
async function loadLog(more) {
  if (more && (_logBusy || _log.length >= _logTotal)) return;
  const ask = ++_logAsk, per = more ? 50 : Math.min(200, Math.max(50, Math.ceil(_log.length / 50) * 50));
  _logBusy = true;
  try {
    const p = new URLSearchParams({ per, page: more ? Math.floor(_log.length / 50) + 1 : 1, user_id: myUid(), call: logSearch() });
    const r = await fetch('/api/qsolog?' + p);
    if (!r.ok) throw new Error(r.status);
    const d = await r.json();
    if (ask !== _logAsk) return;                   // a newer question is on its way
    const have = new Set(more ? _log.map(q => q.id) : []);
    _log = (more ? _log : []).concat((d.qsos || []).filter(q => !have.has(q.id)));
    _logTotal = d.total || 0;
    renderLog();
  } catch (e) {
    if (ask === _logAsk && !_log.length) document.getElementById('m-log-list').innerHTML = `<div class="m-log-empty">${I18n.t('m_load_error')}</div>`;
  } finally { if (ask === _logAsk) _logBusy = false; }
}

let _searchTimer = null;
function searchLog() {
  clearTimeout(_searchTimer);
  _searchTimer = setTimeout(() => { _log = []; loadLog(); }, 300);
}

const QE = ['call', 'gridsquare', 'band', 'mode', 'rst_sent', 'rst_rcvd', 'comment'];
const qe = k => document.getElementById('m-qe-' + k);
async function openQso(i) {
  try {
    // The whole contact, fresh: the server overwrites every field on saving,
    // so the ones not shown here have to go back unchanged.
    const r = await fetch('/api/qsolog/' + encodeURIComponent(_log[i].id));
    const q = await r.json();
    if (!r.ok) { showToast(q.error || I18n.t('m_load_error'), 'error'); return; }
    _editQso = q;
    const bands = Object.keys(S.allBands);
    if (!bands.includes(q.band)) bands.unshift(q.band || '');
    qe('band').innerHTML = bands.map(b => `<option>${esc(b)}</option>`).join('');
    QE.forEach(k => { qe(k).value = q[k] || ''; });
    document.getElementById('m-qe-title').textContent = q.call;
    document.getElementById('m-qe-time').textContent = `${logDay(q.qso_date)}, ${logTime(q.time_on)} UTC`;
    window.MobileFT8.sheet('m-sheet-qso');
  } catch (e) { showToast(I18n.t('m_network_error'), 'error'); }
}

async function changeQso(options, done) {
  try {
    const r = await fetch('/api/qsolog/' + encodeURIComponent(_editQso.id), options);
    const d = await r.json();
    if (!r.ok || !d.ok) { showToast('✗ ' + (d.error || I18n.t('status_error_generic')), 'error'); return; }
    window.MobileFT8.sheet();
    showToast(I18n.t(done));
    loadLog();
    window.WSJTX?.loadWorkedCalls?.();
  } catch (e) { showToast(I18n.t('m_network_error'), 'error'); }
}

function saveQso() {
  const q = { ..._editQso };
  QE.forEach(k => { q[k] = qe(k).value.trim(); });
  for (const k of ['call', 'gridsquare', 'mode']) q[k] = q[k].toUpperCase();
  if (!q.call) { showToast(I18n.t('log_missing_callsign'), 'error'); return; }
  // What belonged to the old band / the old call would now be wrong
  if (q.band !== (_editQso.band || '')) q.freq = '';
  if (q.call !== _editQso.call) for (const k of ['name', 'qth', 'dxcc', 'country', 'cont', 'cqz', 'ituz', 'state', 'iota']) q[k] = '';
  return changeQso({ method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(q) }, 'log_qso_updated');
}

async function deleteQso() {
  if (!await confirmModal(`${_editQso.call}\n${I18n.t('log_confirm_delete_one')}`, { danger: true, okLabel: I18n.t('common_delete_btn') })) return;
  return changeQso({ method: 'DELETE' }, 'log_qso_deleted');
}

// ── Settings ("⋮") — audio toggle + mic device picker ───────────────────────
function esc(s) { return String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }

function toggleRxAudio(forceOn) {
  if (forceOn === undefined && window.MobileAudio?.isSilent?.()) { window.MobileAudio.play(); return; }
  const wantOn = forceOn !== undefined ? !!forceOn : !window.MobileAudio?.isRxEnabled?.();
  window.MobileAudio?.enableRx?.(wantOn);
  localStorage.setItem('m_rx_on', wantOn ? '1' : '');
  renderAudio();
}
function renderAudio() {
  const MA = window.MobileAudio, on = !!MA?.isRxEnabled?.() && !MA.isSilent();
  const btn = document.getElementById('m-audio-btn');
  if (btn) { btn.textContent = on ? '🔊' : '🔇'; btn.classList.toggle('active', on); }
  const chk = document.getElementById('m-settings-audio-toggle');
  if (chk) chk.checked = on;
}

// The question about the microphone comes when the page opens, not in the
// middle of taking the radio. It is closed again at once; it opens by itself
// with the radio and sends only while PTT is held.
async function askForMic() {
  const u = window.CurrentUser || {};
  if (!navigator.mediaDevices?.getUserMedia || u.role === 'viewer' || (u.role !== 'admin' && u.permissions?.ptt === false)) return;
  try {
    const p = await navigator.permissions.query({ name: 'microphone' });
    if (p.state !== 'prompt') return;
    (await navigator.mediaDevices.getUserMedia({ audio: true })).getTracks().forEach(t => t.stop());
  } catch (e) { /* refused, or the browser can't tell: PTT will ask */ }
}

async function loadMicList() {
  const sel = document.getElementById('m-mic-select');
  if (!sel) return;
  try {
    // Unlock real device labels — same throwaway-getUserMedia trick as
    // profile_audio.js (without it, enumerateDevices() returns blank labels).
    // Only when the microphone is already allowed: this window also holds the
    // language and "log out", which must not bring up a permission question.
    const p = await navigator.permissions.query({ name: 'microphone' });
    if (p.state === 'granted') {
      const tmp = await navigator.mediaDevices.getUserMedia({ audio: true });
      tmp.getTracks().forEach(t => t.stop());
    }
  } catch (e) { /* permission denied — list still shows, just with generic labels */ }
  try {
    const devs = await navigator.mediaDevices.enumerateDevices();
    const inputs = devs.filter(d => d.kind === 'audioinput');
    const saved = localStorage.getItem('ham_audio_micId') || '';
    sel.innerHTML = `<option value="">${I18n.t('m_mic_default_opt')}</option>` +
      inputs.map(d => `<option value="${esc(d.deviceId)}"${d.deviceId === saved ? ' selected' : ''}>${esc(d.label || I18n.t('profile_mic_fallback'))}</option>`).join('');
  } catch (e) { showToast(I18n.t('m_mic_list_error'), 'error'); }
}

function setMicDevice(id) {
  localStorage.setItem('ham_audio_micId', id || '');
}

// What the page wrote itself is not translated by I18n.apply()
function switchLang() {
  I18n.toggle();
  updateConnUI(); renderLock(); renderPTT(); renderAudio(); renderLog();
  updateRigDisconnectBadge();
  window.OpPanel?.handleWS?.({});
  window.WSJTX?.rerender?.();
}

function openSettings() {
  const modal = document.getElementById('m-settings-modal');
  if (!modal) return;
  const chk = document.getElementById('m-settings-audio-toggle');
  if (chk) chk.checked = !!window.MobileAudio?.isRxEnabled?.();
  modal.style.display = 'flex';
  loadMicList();
}

function closeSettings() {
  const modal = document.getElementById('m-settings-modal');
  if (modal) modal.style.display = 'none';
}

function openChat() {
  const modal = document.getElementById('m-chat-modal');
  if (!modal) return;
  modal.style.display = 'flex';
  window.Chat?.markRead?.();
  // Scroll straight to the newest message (top - see chat.js) and focus
  // the input so typing works immediately without an extra tap.
  const box = document.getElementById('chat-messages');
  if (box) box.scrollTop = 0;
  document.getElementById('chat-input')?.focus();
}

function closeChat() {
  const modal = document.getElementById('m-chat-modal');
  if (modal) modal.style.display = 'none';
}

// ── Boot ─────────────────────────────────────────────────────────────────────
window.addEventListener('app:ready', () => {
  // cw.js's sendText() fills {MYCALL} from window.AppState.callsign —
  // wsjtx.js falls back to window.CurrentUser?.callsign on its own, but
  // cw.js does not, so this needs setting explicitly.
  window.AppState.callsign = window.CurrentUser?.callsign || window.CurrentUser?.username || '';
  window.AppState.stationLocator = window.CurrentUser?.locator || '';

  loadBandsConfig();
  loadLog();
  document.getElementById('m-log-list').addEventListener('scroll', (e) => {
    const l = e.target;
    if (l.scrollTop + l.clientHeight > l.scrollHeight - 300) loadLog(true);
  });
  initCwMacroGestures();
  fetch('/api/radio/state').then(r => r.json()).then(d => {
    setLock(d);        // also when the page is reloaded while holding the radio
  }).catch(() => {}).then(askForMic);
  if (localStorage.getItem('m_rx_on')) toggleRxAudio(true);
  // No rotor (rotormini.js hides its card): no tab either
  const rot = document.getElementById('rot-side-panel'), rotTab = document.querySelector('.m-tab[data-tab="rotor"]');
  const showRot = () => {
    rotTab.hidden = rot.style.display !== 'flex';
    if (rotTab.hidden && rotTab.classList.contains('active')) switchTab('radio');
  };
  new MutationObserver(showRot).observe(rot, { attributes: true, attributeFilter: ['style'] });
  showRot();
  // CW.loadMacros() runs on its own (cw.js has its own 'app:ready' listener).
  // FT8 (FT8Timer.init/WSJTX.init) boots eagerly here too rather than
  // lazily on first tab-open like desktop — mobile has far fewer tabs and
  // everything WSJTX.init() touches is already guarded for missing DOM.
  try { window.FT8Timer?.init?.(); } catch (e) {}
  try { window.WSJTX?.init?.(); window.WSJTX?.loadWorkedCalls?.(); } catch (e) { console.warn('[mobile] WSJTX.init error:', e); }
  _ft8Inited = true;
});

initTabs();
initFreqStrip();
initPTT();
renderLock();
renderMeters();
renderPTT();
updateVfoActive();
renderSplit();
connect();

window.Mobile = {
  toggleLock, step, vfoToggle, vfoSwap, vfoEqualize, toggleSplit,
  toggleRxAudio, renderAudio, openSettings, closeSettings, setMicDevice, switchLang,
  openChat, closeChat,
  openFreqEdit, closeFreqEdit, saveFreqEdit,
  searchLog, openQso, saveQso, deleteQso,
  showToast, // mobile_audio.js reuses this for its own error toasts
};

})();

