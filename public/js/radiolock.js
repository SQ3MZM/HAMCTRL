// ── RadioLock — blokada radia (jeden operator naraz) ──────────────────────────
// Wydzielone z index.html (2026-08-24) do osobnego pliku, żeby telefon mógł
// reużyć DOKŁADNIE tę samą logikę (lista operatorów online, blokada TRX,
// prośby o radio) zamiast duplikować ją — ten sam wzorzec co wsjtx.js/cw.js/
// radiofunctions.js/qsolog.js/rotormini.js gdzie indziej w tym projekcie.
// Treść bez zmian względem oryginału inline w index.html — czysta ekstrakcja.
window.RadioLock = (function() {
'use strict';

let _state = { locked: false, user_id: null, username: null, callsign: null,
               timeout_min: 20, requests: [], online: [] };
const S = window.AppState;

// Callsign/username/uid come from other users' profiles (or WS messages they
// trigger) and land here via innerHTML - escape before interpolating, same
// fix already applied once in qsolog.js for the same reason.
function _esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// ── Pobierz/przetwórz stan z WS lub API ──────────────────────────────────────
function handleWS(msg) {
  if (msg.locked !== undefined)  _state.locked      = msg.locked;
  if (msg.user_id !== undefined) _state.user_id     = msg.user_id;
  if (msg.username !== undefined) _state.username   = msg.username;
  if (msg.callsign !== undefined) _state.callsign   = msg.callsign;
  if (msg.timeout_min !== undefined) _state.timeout_min = msg.timeout_min;
  if (msg.idle_left_s !== undefined) _setIdle(msg.idle_left_s);
  if (msg.requests)  _state.requests  = msg.requests || [];
  if (msg.online)    _state.online    = msg.online   || [];
  _render();
}

// ── Powiadomienie o prośbie o radio ──────────────────────────────────────────
// Countdown to the idle auto-release (2026-11-14). The server sends the
// seconds left with every lock state and refreshes them every 30 s
// (radio_lock_idle); in between this ticks down locally once a second.
let _idleLeft = null, _idleAt = 0, _idleTimer = null;
function _setIdle(sec) {
  _idleLeft = (sec == null) ? null : Number(sec);
  _idleAt = Date.now();
  if (_idleLeft != null && !_idleTimer) _idleTimer = setInterval(_renderIdle, 1000);
  if (_idleLeft == null && _idleTimer) { clearInterval(_idleTimer); _idleTimer = null; }
  _renderIdle();
}
function handleIdle(msg) { _setIdle(msg.idle_left_s); }
function _renderIdle() {
  const el = document.getElementById('op-idle-left');
  if (!el) return;
  if (!_state.locked || _idleLeft == null) { el.textContent = ''; return; }
  const left = Math.max(0, Math.round(_idleLeft - (Date.now() - _idleAt) / 1000));
  const t = left >= 120 ? `${Math.ceil(left / 60)} min`
          : `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`;
  el.textContent = I18n.t('trx_auto_release_in').replace('{t}', t);
  el.style.color = left < 120 ? 'var(--amber)' : 'var(--dim)';
}

function handleRequest(msg) {
  const myUid    = window.AppState?.my_uid || window.CurrentUser?.id;
  const isHolder = _state.locked && _state.user_id === myUid;
  if (!isHolder) return;

  const callsign = msg.from_cs || msg.from_uid || '?';

  // Pokaż nieblokowalny toast z przyciskami zamiast confirm()
  _showRequestToast(callsign, msg.from_uid);
}

function _showRequestToast(callsign, fromUid) {
  // Usuń poprzednie powiadomienie jeśli istnieje
  document.getElementById('radio-request-toast')?.remove();

  const toast = document.createElement('div');
  toast.id = 'radio-request-toast';
  toast.style.cssText = `
    position:fixed; top:70px; right:20px; z-index:9999;
    background:var(--panel); border:1px solid var(--amber);
    border-radius:6px; padding:16px 20px; min-width:280px;
    font-family:var(--mono); box-shadow:0 4px 20px rgba(0,0,0,0.5);
  `;
  toast.innerHTML = `
    <div style="color:var(--amber);font-size:12px;margin-bottom:8px;letter-spacing:1px;">
      ${I18n.t('rl_req_title')}
    </div>
    <div style="color:var(--text);font-size:13px;margin-bottom:14px;">
      <b>${_esc(callsign)}</b> ${I18n.t('rl_req_text')}
    </div>
    <div style="display:flex;gap:8px;">
      <button onclick="window.OpPanel.releaseRadio();document.getElementById('radio-request-toast')?.remove();"
        style="flex:1;padding:8px;background:rgba(var(--green-rgb),0.15);border:1px solid var(--green2);
        border-radius:4px;color:var(--green);font-family:var(--mono);font-size:11px;cursor:pointer;">
        ${I18n.t('rl_req_yes')}
      </button>
      <button onclick="window.OpPanel.rejectRequest('${_esc(fromUid)}');document.getElementById('radio-request-toast')?.remove();"
        style="flex:1;padding:8px;background:rgba(var(--red-rgb),0.1);border:1px solid rgba(var(--red-rgb),0.3);
        border-radius:4px;color:var(--red);font-family:var(--mono);font-size:11px;cursor:pointer;">
        ${I18n.t('rl_req_no')}
      </button>
    </div>
  `;
  document.body.appendChild(toast);

  // Auto-zamknij po 30s
  setTimeout(() => toast.remove(), 30000);
}

// ── Akcje ─────────────────────────────────────────────────────────────────────
async function lockRadio() {
  try {
    const r = await _api('/api/radio/lock', 'POST', {});
    if (!r.ok) { window.UI?.showToast('✗ ' + r.error, 'error'); }
  } catch(e) { window.UI?.showToast(I18n.t('rl_err_lock'), 'error'); }
}

async function releaseRadio() {
  try {
    const r = await _api('/api/radio/release', 'POST', {});
    if (!r.ok) { window.UI?.showToast('✗ ' + r.error, 'error'); }
  } catch(e) { window.UI?.showToast(I18n.t('toast_release_error'), 'error'); }
}

async function requestRadio() {
  const btn = document.getElementById('op-btn-request');
  if (btn) { btn.disabled = true; btn.textContent = I18n.t('request_sending'); }
  try {
    const r = await _api('/api/radio/request', 'POST', {});
    if (r.granted) {
      window.UI?.showToast(I18n.t('toast_trx_granted'));
    } else {
      window.UI?.showToast(I18n.t('toast_request_sent'));
      // Po 10s odblokuj przycisk — user może wysłać ponownie jeśli odrzucono
      setTimeout(() => {
        if (btn) { btn.disabled = false; btn.textContent = I18n.t('request_trx_again_btn'); }
      }, 10000);
    }
  } catch(e) {
    window.UI?.showToast(I18n.t('toast_request_error'), 'error');
    if (btn) { btn.disabled = false; btn.textContent = I18n.t('request_trx_btn'); }
  }
}

async function rejectRequest(fromUid) {
  try {
    const r = await _api('/api/radio/reject-request', 'POST', { uid: fromUid });
    if (!r.ok) window.UI?.showToast('✗ ' + (r.error || I18n.t('profile_error_fallback')), 'error');
  } catch(e) { window.UI?.showToast(I18n.t('toast_reject_error'), 'error'); }
}

// Powiadomienie DLA PROSZĄCEGO gdy jego prośba zostanie odrzucona — bez tego
// przycisk "POPROŚ O TRX" milczy i user nie wie czy ktoś w ogóle odpowiedział.
function handleRejected(msg) {
  const myUid = window.AppState?.my_uid || window.CurrentUser?.id;
  if (String(msg.to_uid) !== String(myUid)) return;
  window.UI?.showToast(I18n.t('toast_request_rejected').replace('{by}', msg.by || '?'), 'error');
  const btn = document.getElementById('op-btn-request');
  if (btn) { btn.disabled = false; btn.textContent = I18n.t('request_trx_again_btn'); }
}

async function forceRelease() {
  if (!await window.UI?.confirmModal(I18n.t('rl_force_q'), { danger: true, okLabel: I18n.t('rl_force_ok') })) return;
  await _api('/api/radio/force-release', 'POST', {});
}

async function setTimeout_(minutes) {
  await _api('/api/radio/timeout', 'POST', { minutes });
}

// ── Render UI ─────────────────────────────────────────────────────────────────
function _render() {
  _renderOpPanel();
}

function _renderOpPanel() {
  const myUid   = window.AppState?.my_uid || window.CurrentUser?.id;
  const isAdmin  = window.CurrentUser?.role === 'admin';
  const isHolder = _state.locked && _state.user_id === myUid;
  const isFree   = !_state.locked;
  const hasReq   = _state.requests?.some(r => r.user_id === myUid);

  // Lista operatorów online
  const list = document.getElementById('op-list');
  const count = document.getElementById('op-online-count');
  if (list) {
    list.innerHTML = _state.online.map(u => {
      const isMe     = u.user_id === myUid;
      const isActive = u.user_id === _state.user_id;
      return `<div style="display:flex;align-items:center;gap:5px;padding:3px 4px;
        border-radius:3px;background:${isActive ? 'rgba(var(--green-rgb),0.08)' : 'transparent'};
        border:1px solid ${isActive ? 'var(--border2)' : 'transparent'};">
        <span style="font-size:14px;">${isActive ? '🎙' : '👤'}</span>
        <span style="font-family:var(--mono);font-size:10px;color:${isMe ? 'var(--green)' : 'var(--text)'};flex:1;">
          ${_esc(u.callsign || u.username)}${isMe ? ' ◀' : ''}
        </span>
        ${isActive ? `<span style="font-family:var(--mono);font-size:8px;color:var(--green);letter-spacing:1px;">TRX</span>` : ''}
      </div>`;
    }).join('') || `<div style="font-family:var(--mono);font-size:9px;color:var(--dim);padding:8px;text-align:center;">${I18n.t('no_connections')}</div>`;
  }
  if (count) count.textContent = _state.online.length;

  // Status lock
  const status = document.getElementById('op-lock-status');
  if (status) {
    if (isFree) {
      status.innerHTML = `<span style="color:var(--green)">${I18n.t('radio_free')}</span>`;
    } else if (isHolder) {
      status.innerHTML = `<span style="color:var(--green)">${I18n.t('you_have_trx')}</span>`;
    } else {
      status.innerHTML = `<span style="color:var(--amber)">🔒 ${_esc(_state.callsign || _state.username || '?')}</span>`;
    }
    if (!isFree) status.innerHTML += `<div id="op-idle-left" style="font-size:9px;margin-top:2px;"></div>`;
    _renderIdle();
  }

  // Przyciski — pokaż właściwy zestaw
  const btnTake    = document.getElementById('op-btn-take');
  const btnRelease = document.getElementById('op-btn-release');
  const btnRequest = document.getElementById('op-btn-request');
  const btnForce   = document.getElementById('op-btn-force');

  if (btnTake)    btnTake.style.display    = isFree ? '' : 'none';
  if (btnRelease) btnRelease.style.display = isHolder ? '' : 'none';
  if (btnRequest) {
    btnRequest.removeAttribute('data-i18n');  // patrz uwaga przy rot-status-badge (rotormini.js)
    btnRequest.style.display = (!isFree && !isHolder) ? '' : 'none';
    btnRequest.textContent   = hasReq ? I18n.t('request_sent_short') : I18n.t('request_trx_btn');
    btnRequest.disabled      = hasReq;
  }
  if (btnForce)   btnForce.style.display   = (isAdmin && _state.locked && !isHolder) ? '' : 'none';

  // Blokada UI gdy ktos inny ma radio zalatwia WYLACZNIE applyRadioLockUI()
  // (ui.js) przez klase .radio-readonly (CSS pointer-events — dziala
  // niezaleznie od atrybutu disabled). Byla tu KIEDYS druga, rownolegla
  // sciezka (_setUILocked wlasnym querySelectorAll ustawiajaca .disabled) —
  // usunieta w audycie zakladki RADIO 2026-08-15: mialo nieaktualna liste
  // selektorow (np. ".go-btn" nie pasowal do zadnego elementu — prawdziwe
  // przyciski rotora to .rot-go-btn/.rot-stop-btn) i dublowalo stan bez
  // realnej korzysci, bo klikniecia i tak byly juz zablokowane przez CSS.
}

// ── HTTP helper ───────────────────────────────────────────────────────────────
async function _api(path, method, body) {
  const token = localStorage.getItem('token') || sessionStorage.getItem('ham_token');
  const r = await fetch(path, {
    method,
    headers: { 'Content-Type': 'application/json',
               ...(token ? {'Authorization': `Bearer ${token}`} : {}) },
    body: JSON.stringify(body),
  });
  return r.json();
}

window.OpPanel = { handleWS, handleIdle, handleRequest, handleRejected, lockRadio, releaseRadio, requestRadio, rejectRequest, forceRelease };
return window.OpPanel;
})();
