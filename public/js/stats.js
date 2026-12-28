/*
 * stats.js — the STATYSTYKI window in LOG QSO. Counts what the log filters
 * currently select (dates, band, mode, callsign, and the user for an admin).
 * Numbers come from /api/qsolog/stats, countries from newones.js.
 */
window.QSOStats = (function () {
'use strict';
const _esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const _t = (k, r = {}) => Object.entries(r).reduce((s, [a, b]) => s.replace(`{${a}}`, b), I18n.t(k));
const _BANDS = ['2190M','630M','160M','80M','60M','40M','30M','20M','17M','15M','12M','10M','6M','4M','2M','70CM','23CM','13CM','3CM'];
const _bandPos = b => { const i = _BANDS.indexOf(b); return i < 0 ? 99 : i; };

function close() {
  document.getElementById('qso-stats')?.remove();
  document.removeEventListener('keydown', _onKey);
}
function _onKey(e) { if (e.key === 'Escape') close(); }

function _tile(label, value, sub) {
  return `<div style="flex:1;min-width:120px;background:var(--panel2);border:1px solid var(--border);border-radius:4px;padding:8px 10px;">
    <div style="font-size:9px;color:var(--dim);letter-spacing:1px;">${label}</div>
    <div style="font-size:18px;color:var(--green);font-weight:700;">${value}</div>
    <div style="font-size:9px;color:var(--dim);min-height:12px;">${sub || ''}</div></div>`;
}
function _bars(title, rows) {       // rows: [label, count]
  const max = Math.max(1, ...rows.map(r => r[1]));
  return `<div style="flex:1;min-width:220px;"><div style="font-size:10px;color:var(--dim);letter-spacing:1px;margin-bottom:4px;">${title}</div>
    ${rows.map(([l, n]) => `<div style="display:flex;align-items:center;gap:6px;height:16px;">
      <span style="width:58px;flex:none;">${_esc(l)}</span>
      <span style="flex:1;"><span style="display:block;height:8px;width:${n ? Math.max(1, n / max * 100) : 0}%;background:var(--green);border-radius:0 2px 2px 0;"></span></span>
      <span style="width:46px;flex:none;text-align:right;">${n}</span></div>`).join('') || '—'}</div>`;
}

function _countryTable(calls) {
  const rows = new Map(), bands = new Set();
  let unknown = 0;
  for (const [call, band, n] of calls) {
    const e = window.NewOnes?.entity(call);
    if (!e) { unknown += n; continue; }
    if (!rows.has(e.main)) rows.set(e.main, { name: e.name, call, total: 0, b: {} });
    const r = rows.get(e.main), b = band || '?';
    r.total += n; r.b[b] = (r.b[b] || 0) + n; bands.add(b);
  }
  const cols = [...bands].sort((a, b) => _bandPos(a) - _bandPos(b) || a.localeCompare(b));
  const list = [...rows.values()].sort((a, b) => a.name.localeCompare(b.name));
  const th = 'position:sticky;top:0;background:var(--panel2);padding:3px 6px;font-size:9px;color:var(--dim);';
  const html = `<div style="max-height:320px;overflow:auto;border:1px solid var(--border);border-radius:3px;">
    <table style="width:100%;border-collapse:collapse;font-size:11px;"><thead><tr>
      <th style="${th}text-align:left;">${_t('stats_country')}</th><th style="${th}text-align:right;">QSO</th>
      ${cols.map(b => `<th style="${th}text-align:right;">${_esc(b.toLowerCase())}</th>`).join('')}</tr></thead><tbody>
      ${list.map(r => `<tr style="border-top:1px solid var(--border);"><td style="padding:2px 6px;white-space:nowrap;">${_esc(r.name)}</td>
        <td style="padding:2px 6px;text-align:right;font-weight:700;">${r.total}</td>
        ${cols.map(b => `<td style="padding:2px 6px;text-align:right;color:${r.b[b] ? 'var(--text)' : 'var(--dim)'};">${r.b[b] || '·'}</td>`).join('')}</tr>`).join('')}
    </tbody></table></div>`;
  return { html, count: list.length, unknown };
}

async function open() {
  close();
  // The page is scaled to the screen (#app-scale) - scale this window the same
  const app = document.getElementById('app-scale');
  const k = (app && new DOMMatrix(getComputedStyle(app).transform).a) || 1;
  const box = document.createElement('div');
  box.id = 'qso-stats';
  box.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.7);z-index:1000;display:flex;align-items:center;justify-content:center;';
  box.innerHTML = `<div style="background:var(--panel);border:1px solid var(--border);border-radius:6px;padding:18px;zoom:${k};
      width:900px;max-width:${94 / k}vw;max-height:${92 / k}vh;overflow-y:auto;box-sizing:border-box;font-family:var(--mono);font-size:11px;color:var(--text);">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
      <span style="font-size:13px;letter-spacing:2px;color:var(--green);">${_t('stats_title')}</span>
      <span id="qso-stats-who" style="color:var(--dim);"></span>
      <button onclick="QSOStats.close()" style="background:none;border:none;color:var(--dim);font-size:18px;cursor:pointer;">✕</button></div>
    <div id="qso-stats-body">${_t('settings_loading')}</div></div>`;
  box.addEventListener('mousedown', e => { if (e.target === box) close(); });
  document.body.appendChild(box);
  document.addEventListener('keydown', _onKey);

  const f = Object.fromEntries(Object.entries(window.QSOLog.getFilters()).filter(([, v]) => v));
  const sel = document.getElementById('log-filter-user');
  const isAdminList = document.getElementById('log-filter-user-wrap')?.style.display !== 'none' && sel;
  const which = document.getElementById('log-filter-log');
  const who = [which?.selectedOptions[0]?.text, isAdminList ? sel.options[sel.selectedIndex]?.text : '', f.from || f.to ? `${f.from || '…'} – ${f.to || '…'}` : '',
               f.call, f.band, f.mode].filter(Boolean).join(' · ');
  const body = box.querySelector('#qso-stats-body');
  box.querySelector('#qso-stats-who').textContent = who;
  try {
    const token = localStorage.getItem('token') || '';
    const r = await fetch('/api/qsolog/stats?' + new URLSearchParams(f), { headers: token ? { 'Authorization': `Bearer ${token}` } : {} });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`);
    if (!d.total) { body.textContent = _t('log_no_qso'); return; }
    const c = _countryTable(d.calls), far = d.farthest;
    body.innerHTML = `
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px;">
        ${_tile('QSO', d.total, `${_esc(d.first)} – ${_esc(d.last)}`)}
        ${_tile(_t('stats_stations'), new Set(d.calls.map(q => q[0])).size)}
        ${_tile(_t('stats_countries'), c.count, c.unknown ? _t('stats_unknown', { n: c.unknown }) : '')}
        ${_tile(_t('stats_farthest'), far ? far.km.toLocaleString() + ' km' : '—', far ? _esc(`${far.call} ${far.grid} ${far.band.toLowerCase()}`) : _t('stats_no_grid'))}</div>
      <div style="display:flex;gap:20px;flex-wrap:wrap;margin-bottom:14px;">
        ${_bars(_t('stats_months'), d.months)}
        ${_bars(_t('stats_bands'), d.bands.sort((a, b) => _bandPos(a[0]) - _bandPos(b[0])).map(([b, n]) => [b.toLowerCase() || '?', n]))}
        ${_bars(_t('stats_modes'), d.modes.map(([m, n]) => [m || '?', n]))}</div>
      <div style="font-size:10px;color:var(--dim);letter-spacing:1px;margin-bottom:4px;">${_t('stats_country_band')}<span style="float:right;letter-spacing:0;">cty.dat ${_esc(String(window.CTY_VERSION || '').replace(/(....)(..)(..)/, '$1-$2-$3'))}</span></div>${c.html}`;
  } catch (e) { body.textContent = _t('log_error_prefix') + e.message; }
}
return { open, close };
})();
