
#!/usr/bin/env python3
"""
webapp.py — WebSocket Hub + application (HTTP/WS routing, API).
"""
import re, time, json, asyncio, struct, secrets
import numpy as np
import aiohttp
import aiohttp.web as web

# ══════════════════════════════════════════════════════════════════════════════
# PERFORMANCE OPTIMIZATIONS (async sending, fast JSON)
# ══════════════════════════════════════════════════════════════════════════════
# orjson - if installed, 5-10x faster JSON than stdlib. Falls back to stdlib.
# Can be installed with: py -m pip install orjson
try:
    import orjson
    def _fast_json_bytes(msg):
        """Encode a message to UTF-8 bytes. Much faster than json.dumps."""
        return orjson.dumps(msg, option=orjson.OPT_SERIALIZE_NUMPY)
    _JSON_BACKEND = "orjson"
except ImportError:
    def _fast_json_bytes(msg):
        return json.dumps(msg, ensure_ascii=False).encode('utf-8')
    _JSON_BACKEND = "stdlib"

# winloop/uvloop - a faster event loop than plain asyncio.
# Windows: winloop, Linux/Mac: uvloop. Install with:
#   py -m pip install winloop  (Windows)
#   pip install uvloop         (Linux/Mac)
def _install_fast_loop():
    import sys
    try:
        if sys.platform == 'win32':
            import winloop
            winloop.install()
            return "winloop"
        else:
            import uvloop
            uvloop.install()
            return "uvloop"
    except ImportError:
        return "asyncio-stdlib"

_LOOP_BACKEND = _install_fast_loop()
print(f"[perf] JSON={_JSON_BACKEND}, event_loop={_LOOP_BACKEND}")

# ══════════════════════════════════════════════════════════════════════════════
# Static file cache — keeps JS/CSS/HTML files in RAM (pre-compressed).
# Every GET for a static file gets bytes directly from the Map, no disk read.
#
# Files are cached lazily (on first request) and **unchanged** for the
# server's lifetime - restarting Python purges the cache. Fine for dev-time
# use: you restarted the server so they get the new build.
#
# Compression: gzip on-the-fly on first cache, bytes stored once.
# Brotli would be better but needs installing; gzip is in stdlib.
# ══════════════════════════════════════════════════════════════════════════════
import gzip
# Map[str_path] -> (mtime, bytes_raw, bytes_gz | None, mime, etag)
_STATIC_CACHE: dict = {}
_STATIC_CACHE_LOCK = None  # asyncio.Lock created when the loop starts

# MIME types worth gzipping (text-based). Binary ones (png, opus) are
# already compressed so gzip gains nothing but adds overhead.
_GZIP_MIMES = {
    "text/html", "text/css", "text/plain", "text/javascript",
    "application/javascript", "application/json", "application/xml",
    "image/svg+xml",
}

def _cache_static_file(fpath, mime: str) -> tuple:
    """Read a file from disk, pre-compress if text-based, return a cache entry."""
    import hashlib
    raw = fpath.read_bytes()
    mtime = fpath.stat().st_mtime
    # ETag = content hash (strong) - the client can send If-None-Match
    etag = '"' + hashlib.md5(raw).hexdigest()[:16] + '"'
    # gzip if text-based and > 1KB (smaller files aren't worth the overhead)
    gz = None
    if mime.split(";")[0].strip() in _GZIP_MIMES and len(raw) > 1024:
        try:
            gz = gzip.compress(raw, compresslevel=6)  # 6 = speed/ratio balance
            # Only keep the gzip version if it's actually smaller (already-compressed files have ~0.95 ratio)
            if len(gz) >= len(raw) * 0.95:
                gz = None
        except Exception:
            gz = None
    return (mtime, raw, gz, mime, etag)

# Semantic version (MAJOR.MINOR.PATCH) - the public-facing version users see
# in the installer and in the GitHub release tag (vX.Y.Z), and what the
# update-check below compares against releases/latest. NOT the same thing as
# the "[build] webapp.py wersja BUILD-YYYY-MM-DD-..." line printed at
# startup, which is an internal per-commit diagnostic marker used to confirm
# a rebuilt EXE actually picked up the latest source - that one changes on
# nearly every commit, this one only on an actual release. Keep this in sync
# with VERSION (repo root) and #define AppVersion in HAMCTRL-installer.iss -
# all three are bumped together at release time, not per-commit.
SERVER_VERSION = "2.0.22"

# Internal per-commit diagnostic marker (see the comment above). Defined
# once here and printed both at server startup (server.py::amain, so it's
# visible without needing to transmit anything first) and at first FT8/FT4
# TX encode below - the two used to be out of sync (only the TX-time print
# existed despite the comment above claiming "printed at startup").
BUILD_MARKER = "BUILD-2026-12-30-V2.0.22-CW-1"

# ── Update check ──────────────────────────────────────────────────────────────
# HAMCTRL checks GitHub Releases for a newer version and shows the admin a
# notice (it never downloads or installs anything — the admin fetches the new
# installer manually). Set this to your repo once it exists, e.g.
# "YOURCALL/hamctrl". While empty, the update check is simply skipped.
GITHUB_REPO = "SQ3MZM/HAMCTRL"

from config import (CALLSIGN, LOCATOR, PORT, HAMLIB_MODELS, SCOPE_MODELS,
                    CIV_NATIVE_MODELS,
                    MIME, PUBLIC, CFG_F, USR_F, ADMIN_PW, FIRST_RUN, VERBOSE, DATA,
                    WEBRTC_UDP_PORTS, WEBRTC_UPNP)
from auth import (jwt_sign, jwt_verify, hash_pw, hash_pw_secure,
                  verify_pw, needs_rehash,
                  totp_new_secret, totp_verify, totp_uri, new_recovery_codes,
                  recovery_hashes, use_recovery_code)
from data import get_cfg, get_users, load_json, save_json, DEFAULT_MACROS
from crypto_secrets import encrypt_secret, decrypt_secret
import qso_db
import callbook
from audio import enumerate_audio_devices, auto_detect_radio_audio
from audio_stream import AudioStream
try:
    from webrtc_audio import WebRTCAudioReceiver, install_udp_port_range
    from webrtc_rx_audio import WebRTCAudioSender
    _WEBRTC = True
    _udp_range = install_udp_port_range(WEBRTC_UDP_PORTS)
    if _udp_range:
        print(f"[webrtc] audio UDP ports {_udp_range[0]}-{_udp_range[1]}"
              + (" - otwieram na routerze przez UPnP" if WEBRTC_UPNP
                 else " - przekieruj ten zakres UDP na routerze na ten komputer"), flush=True)
except Exception as e:
    print(f"[webrtc] unavailable: {e}")
    _WEBRTC = False
from wsjtx_udp import WsjtxUdpServer
from ft8_all_log import Ft8AllLog
from psk_reporter import PskReporter
from audit_log import AuditLog
from auto_backup import AutoBackup, BackupError
from cty_update import CtyList
import cty_update
import contest
from digi import Digi, LevelFinder
from contest_templates import TEMPLATES as _TEMPLATES
CONTEST_TEMPLATES = [contest.check_def(d) for d in _TEMPLATES]
from tunnel_manager import TunnelManager
from rotator import Rotator
from rigcat import RigCAT
from civ import CivRig
from com_bridge_ws import ComBridgeWs
import ft8_encoder
import ft4_encoder
try:
    from dxcluster import ClusterManager
    _DXCLUSTER_OK = True
except Exception as e:
    print(f"[dxcluster] module unavailable: {e}")
    _DXCLUSTER_OK = False
try:
    from relay_controller import RelayController, list_serial_ports, MAX_PULSE_S, RELAY_COUNT
    _RELAY_OK = True
except Exception as e:
    print(f"[relay] module unavailable: {e}")
    _RELAY_OK = False
import ft8_rx_decoder
try:
    from deepcw_engine import deepcw_engine
except Exception as _e:
    deepcw_engine = None
    print(f"[deepcw] engine unavailable: {_e}", flush=True)
import ft4_rx_decoder
import waterfall
import qso_engine
from rigs.features import (FEATURES, effective_features, features_for_admin,
                            default_enabled_features, effective_dynamic,
                            dynamic_for_admin)


# Phone (not tablet) User-Agent heuristic for the / auto-routing to
# mobile.html — the same "Mobi" token approach used by most server-side
# mobile redirects (deliberately excludes iPad/Android tablets, which
# have enough screen for the desktop UI's scale-to-fit).
_MOBILE_UA_RE = re.compile(r'Mobi|iPhone|iPod|Android.*Mobile|Windows Phone|BlackBerry|Opera Mini|IEMobile')

# Operator chat (session-only, see App._chat_history) - ring buffer size
# and the per-message length cap (matches the input's maxlength in the HTML).
_CHAT_HISTORY_MAX = 150
_CHAT_MSG_MAX_LEN = 500

# PTT timing log - do szukania zrodla zwloki miedzy PTT a dzwiekiem. Istniejacy pomiar czasu wymiany CI-V przy
# PTT byl juz w kodzie, ale TYLKO za flaga VERBOSE i tylko do print() - w
# spakowanym EXE (bez okna konsoli) nikt tego nie widzi. Osobny maly plik
# tekstowy, zawsze wlaczony (nie tylko VERBOSE), ten sam wzorzec co
# dxcluster.log - zeby po fakcie bylo co wkleic zamiast zgadywac czy to
# siec, CI-V, czy potok audio.
_PTT_LOG_FILE = DATA / "ptt_timing.log"
_PTT_LOG_MAX_BYTES = 500_000


def _ptt_log_line(msg: str):
    try:
        ts = time.strftime('%Y-%m-%d %H:%M:%S')
        line = f"[{ts}] {msg}\n"
        if _PTT_LOG_FILE.exists() and _PTT_LOG_FILE.stat().st_size > _PTT_LOG_MAX_BYTES:
            try:
                data = _PTT_LOG_FILE.read_text(encoding='utf-8', errors='ignore')
                _PTT_LOG_FILE.write_text(data[len(data) // 2:], encoding='utf-8')
            except Exception:
                pass
        with open(_PTT_LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line)
    except Exception:
        pass  # logging must never break PTT

# DIAGNOSTIC. Intermittent, not reproduced from static code review
# alone (the save->self.cfg->GET->S.modes path reads correctly on paper) -
# same reasoning as ptt_timing.log/dxcluster.log above: log every GET
# /api/config/modes response instead of guessing, so the NEXT occurrence
# can be compared against what KONFIGURACJA actually has checked at that
# moment.
_MODES_LOG_FILE = DATA / "modes_config.log"
_MODES_LOG_MAX_BYTES = 200_000


def _modes_log_line(msg: str):
    try:
        ts = time.strftime('%Y-%m-%d %H:%M:%S')
        line = f"[{ts}] {msg}\n"
        if _MODES_LOG_FILE.exists() and _MODES_LOG_FILE.stat().st_size > _MODES_LOG_MAX_BYTES:
            try:
                data = _MODES_LOG_FILE.read_text(encoding='utf-8', errors='ignore')
                _MODES_LOG_FILE.write_text(data[len(data) // 2:], encoding='utf-8')
            except Exception:
                pass
        with open(_MODES_LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line)
    except Exception:
        pass

# ══════════════════════════════════════════════════════════════════════════════
# WEBSOCKET HUB (aiohttp)
# ══════════════════════════════════════════════════════════════════════════════
# Message type -> channel mapping. Anything not listed here goes to
# 'control' (the default). This allows transparent routing without
# modifying hundreds of existing hub.broadcast() calls — just set the
# channels per the table below and broadcast fills in the channel itself.
_MSG_TYPE_TO_CHANNEL = {
    # CI-V waterfall (Radio panel) - high volume, only for the Radio tab
    'scope_frame':       'scope',
    'scope_reset':       'scope',

    # FT8/FT4/WSJT-X - high volume of decodes and waterfall, only for the FT8 tab
    'ft8_waterfall':     'ft8',
    # DIGI window
    'digi_wf':           'digi',
    'digi_text':         'digi',
    'digi_info':         'digi',
    'digi_state':        'digi',
    'wsjtx_decode':      'ft8',
    'wsjtx_clear':       'ft8',
    'wsjtx_status':      'ft8',
    'wsjtx_call_activity': 'ft8',
    'wsjtx_qso_logged':  'ft8',
    'wsjtx_tx_start':    'ft8',
    'wsjtx_tx_stop':     'ft8',
    'ft8_tx_freq':       'ft8',
    'ft8_tx_status':     'ft8',
    'ft8_tx_error':      'ft8',
    'ft8_tx_halted':     'ft8',
    'ft8_tx_period':     'ft8',
    'ft8_tx_started':    'ft8',
    'ft8_period_set':    'ft8',
    'ft8_rx_status':     'ft8',
    'ft8_rx_freq':       'ft8',
    'ft8_split_status':  'ft8',
    'ft8_decode_mode':   'ft8',
    'auto_seq_status':   'ft8',
    'auto_qso_status':   'ft8',
    'auto_qso_error':    'ft8',
    'auto_qso_complete': 'ft8',
    'tune_status':       'ft8',
    'hound_status':      'ft8',
    'hound_step':        'ft8',
    # The CW decoder works independently of the FT8 tab — the window can
    # be opened from the keyer panel while operating CW. On the 'ft8'
    # channel the text only reached clients subscribed to FT8: the backend
    # logged decodes, but the CW window stayed silent because the
    # recipient list was empty. Every client has 'control', and this is
    # only a few characters per second — zero cost.
    'deepcw_text':       'control',

    # DX Cluster - only for the DXCluster tab
    'dx_spot':           'dxcluster',
    'dx_status':         'dxcluster',
}

def _channel_for_msg(msg: dict) -> str:
    """Pick a channel based on the message type. Default = 'control'."""
    return _MSG_TYPE_TO_CHANNEL.get(msg.get('type', ''), 'control')


class WSHub:
    """Broadcast hub with channel subscriptions.

    Clients subscribe only to the channels they care about (e.g. the Log
    tab doesn't need scope_frame or ft8_waterfall). Broadcast filters
    recipients by the channel parameter — an unsubscribed client doesn't
    get the message.

    Channels:
      - 'control':  default - everything about radio and system state
                    (freq, mode, ptt, radio_lock, chat, presence, toasts)
      - 'scope':    scope_frame from CI-V (Radio panel waterfall)
      - 'ft8':      ft8_waterfall, wsjtx_decode, auto_seq_status, tune_status etc.
      - 'dxcluster': dx_spot, dx_status
    The 'audio' channel is NOT here - audio goes through a separate
    WebSocket path (audio_stream.py) with its own subscriber mechanism.
    """

    def __init__(self):
        self._clients: set = set()
        # dict: ws -> set of channels the client subscribed to
        # Default on add() is {'control'} - everyone gets radio control.
        self._subs: dict = {}
        self._lock = asyncio.Lock()
        self._loop = None
        self._last_ft8_diag = 0.0

    def set_loop(self, loop):
        self._loop = loop

    async def add(self, ws):
        async with self._lock:
            self._clients.add(ws)
            # Default: ALL channels - the client will drop the ones it
            # doesn't want via subscribe {mode:'set'}. This resolves a
            # race condition: a new client gets wsjtx_decode EVEN IF it
            # hasn't yet sent subscribe {channels:['ft8']} before the
            # first broadcast. Channel filtering still wins the same way
            # — a client on the Log tab sends subscribe
            # {channels:['control']} a moment later and stops getting
            # scope_frame/ft8_waterfall.
            self._subs[ws] = {'control', 'scope', 'ft8', 'dxcluster'}

    async def remove(self, ws):
        async with self._lock:
            self._clients.discard(ws)
            self._subs.pop(ws, None)

    async def subscribe(self, ws, channels):
        """Client adds channels to its subscription (doesn't replace it)."""
        async with self._lock:
            if ws not in self._subs:
                self._subs[ws] = set()
            self._subs[ws].update(channels)

    async def unsubscribe(self, ws, channels):
        """Client removes channels from its subscription. 'control' always stays."""
        async with self._lock:
            if ws not in self._subs:
                return
            self._subs[ws].difference_update(channels)
            self._subs[ws].add('control')  # can never be dropped

    async def set_channels(self, ws, channels):
        """Set the full channel set (used when switching tabs)."""
        async with self._lock:
            self._subs[ws] = set(channels) | {'control'}

    async def broadcast(self, msg: dict, skip=None, channel: str = None):
        """Parallel broadcast to a channel's subscribers.

        If channel=None, the channel is auto-picked based on msg['type']
        via _channel_for_msg() — so existing code calling hub.broadcast(msg)
        doesn't need to be modified.

        OPTIMIZATIONS:
        1. orjson instead of json.dumps (5-10x faster for large objects)
        2. Encode once to a string (not N times for N clients)
        3. asyncio.gather instead of sequential await (parallel send)
        4. Subscription filtering - a client only gets the channels it wants
        5. Removed prints from the hot path

        NOTE: we use send_str (not send_bytes) because the frontend
        distinguishes:
          - Binary (ArrayBuffer)  -> Opus audio frame
          - Text                  -> JSON control message
        """
        if not self._clients:
            return
        # Auto-route the channel if not given explicitly
        if channel is None:
            channel = _channel_for_msg(msg)
        # Snapshot clients without the lock + filter by channel
        clients = [
            ws for ws in self._clients
            if ws is not skip and channel in self._subs.get(ws, set())
        ]
        if channel == "ft8" and msg.get("type") in ("wsjtx_decode", "ft8_waterfall"):
            # Diagnostic for the "mobile FT8 tab gets no decodes/waterfall"
            # report - confirms whether these messages actually have any
            # 'ft8'-subscribed recipient at all. Throttled (once/5s) since
            # ft8_waterfall streams several times a second during decoding.
            _now = time.time()
            if _now - self._last_ft8_diag > 5.0:
                self._last_ft8_diag = _now
                print(f"[ws] broadcast type={msg.get('type')} channel=ft8 "
                      f"recipients={len(clients)}/{len(self._clients)}", flush=True)
        if not clients:
            return
        try:
            if _JSON_BACKEND == "orjson":
                data = _fast_json_bytes(msg).decode('utf-8')
            else:
                data = json.dumps(msg, ensure_ascii=False)
        except Exception:
            data = json.dumps(msg, ensure_ascii=False, default=str)

        # EPHEMERAL channels (scope, audio, ft8_waterfall) — data arrives
        # many times per second, so a single dropped frame doesn't matter.
        # When a client reads slowly, a TLS send blocks the loop waiting
        # for the buffer to drain (backpressure — found via looplag:
        # sslproto _do_write). We give it a short timeout: not keeping up
        # = skip it for THIS frame, instead of freezing everyone. Important
        # channels (control, chat) are sent normally.
        _ephemeral = channel in ("scope", "audio", "ft8_waterfall") or msg.get("type") == "digi_wf"

        async def _send_one(ws):
            if _ephemeral:
                # Slow client: data piles up in the TLS buffer, the next
                # write blocks the loop (backpressure). Short timeout — not
                # keeping up within 0.25s = skip this ephemeral frame for
                # it (scope/audio, the next one will come). The buffer is
                # capped by writer_limit when the WS is created (see
                # ws_handler), so send_str quickly signals congestion
                # instead of growing without bound.
                try:
                    await asyncio.wait_for(ws.send_str(data), timeout=0.25)
                except asyncio.TimeoutError:
                    return None
            else:
                await ws.send_str(data)

        results = await asyncio.gather(
            *[_send_one(ws) for ws in clients],
            return_exceptions=True
        )
        dead = [ws for ws, res in zip(clients, results) if isinstance(res, Exception)]
        if dead:
            async with self._lock:
                for ws in dead:
                    self._clients.discard(ws)
                    self._subs.pop(ws, None)

    def broadcast_sync(self, msg: dict, channel: str = None):
        """Broadcast from a non-async thread (thread-safe).
        The channel is auto-routed based on msg['type'] if not given."""
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self.broadcast(msg, channel=channel), self._loop
            )


# ══════════════════════════════════════════════════════════════════════════════
# APPLICATION
# ══════════════════════════════════════════════════════════════════════════════


def _adif_field(name: str, value) -> str:
    """Build an ADIF field: <name:length>value. Empty -> skipped."""
    if value is None:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    return f"<{name}:{len(s)}>{s}"


def qso_to_adif(qso: dict) -> str:
    """
    Convert a QSO (a dict from our database) into the ADIF string required
    by Cloudlog/WaveLog.

    The Cloudlog API /index.php/api/qso expects:
      {"key":..., "station_profile_id":..., "type":"adif", "string":"<call:5>...<eor>"}

    It does NOT accept JSON fields (call, band, mode...) — that was a bug:
    QSOs weren't reaching Cloudlog despite an HTTP 200 response.

    Frequency: ADIF requires MHz (e.g. 14.074). Our database holds Hz or
    MHz depending on the source (WSJT-X vs manual entry) - we normalize it.
    """
    freq_mhz = qso_db.adif_freq(qso.get("freq"), qso.get("band"))

    parts = [
        _adif_field("call",             qso.get("call", "")),
        _adif_field("qso_date",         qso.get("qso_date", "")),
        _adif_field("time_on",          qso.get("time_on", "")),
        _adif_field("time_off",         qso.get("time_off", "")),
        _adif_field("band",             qso.get("band", "")),
        _adif_field("mode",             qso_db.adif_mode(qso.get("mode", ""))[0]),
        _adif_field("submode",          qso_db.adif_mode(qso.get("mode", ""))[1]),
        _adif_field("freq",             freq_mhz),
        _adif_field("rst_sent",         qso.get("rst_sent", "")),
        _adif_field("rst_rcvd",         qso.get("rst_rcvd", "")),
        _adif_field("gridsquare",       qso.get("gridsquare", "")),
        _adif_field("station_callsign", qso.get("my_call", "")),
        _adif_field("operator",         qso.get("my_call", "")),
        _adif_field("my_gridsquare",    qso.get("my_gridsquare", "")),
        _adif_field("tx_pwr",           qso.get("power", "")),
        _adif_field("comment",          qso.get("comment", "")),
        _adif_field("prop_mode",        qso.get("prop_mode", "")),
        _adif_field("sat_name",         qso.get("sat_name", "")),
        _adif_field("sat_mode",         qso.get("sat_mode", "")),
        _adif_field("freq_rx",          qso_db.adif_freq(qso.get("freq_rx"), qso.get("band_rx"))),
        _adif_field("band_rx",          qso.get("band_rx", "")),
        _adif_field("name",             qso.get("name", "")),
        _adif_field("qth",              qso.get("qth", "")),
        _adif_field("dxcc",             qso.get("dxcc", "")),
        _adif_field("country",          qso.get("country", "")),
        _adif_field("cont",             qso.get("cont", "")),
        _adif_field("cqz",              qso.get("cqz", "")),
        _adif_field("ituz",             qso.get("ituz", "")),
        _adif_field("state",            qso.get("state", "")),
        _adif_field("iota",             qso.get("iota", "")),
        _adif_field("qsl_sent",         qso.get("qsl_sent", "")),
        _adif_field("qsl_rcvd",         qso.get("qsl_rcvd", "")),
        _adif_field("lotw_qsl_sent",    qso.get("lotw_qsl_sent", "")),
        _adif_field("lotw_qsl_rcvd",    qso.get("lotw_qsl_rcvd", "")),
        _adif_field("lotw_qslsdate",    qso.get("lotw_qslsdate", "")),
        _adif_field("lotw_qslrdate",    qso.get("lotw_qslrdate", "")),
        _adif_field("eqsl_qsl_sent",    qso.get("eqsl_qsl_sent", "")),
        _adif_field("eqsl_qsl_rcvd",    qso.get("eqsl_qsl_rcvd", "")),
        _adif_field("pota_ref",         qso.get("pota_ref", "")),
        _adif_field("sota_ref",         qso.get("sota_ref", "")),
        _adif_field("wwff_ref",         qso.get("wwff_ref", "")),
        *(_adif_field(t.lower(), v) for t, v in qso_db.contest_adif(qso)),
    ]
    return "".join(p for p in parts if p) + "<eor>"


class App:
    def __init__(self):
        self.hub      = WSHub()
        self.cfg      = get_cfg()
        # Pick the backend right away based on the saved model in
        # config.json, so we don't needlessly create a RigCAT (rigctld) at
        # startup for a model that's going to go through CivRig
        # (CIV_NATIVE_MODELS) anyway — avoids a serial-port conflict between
        # the two backends.
        _rigs = self.cfg.get("rigs") or [{}]
        _saved_model = str(_rigs[0].get("model", ""))
        if _saved_model in CIV_NATIVE_MODELS:
            self.rig = CivRig(self.cfg, self._rig_bcast, log=print)
            print(f"[rig] start backend -> direct CI-V (saved model {_saved_model})")
        else:
            self.rig = RigCAT()
        self.rotators: list[Rotator] = []
        self.users    = get_users()
        self._migrate_plaintext_secrets()
        self.audio    = AudioStream()
        self.audio.bulk_level = self._digi_level
        self.audio.cfg = self.cfg.get("audio", {})

        # Radio audio card auto-detection — if the config has NO RX/TX
        # devices set (or user_audio_auto=True), detect the card
        # automatically by name. Recognizes IC-7300, IC-705, FT-991, etc.
        self._audio_auto = self.cfg.setdefault("audio_auto_detect", True)
        if self._audio_auto:
            try:
                detection = auto_detect_radio_audio()
                if detection["detected"]:
                    if "audio" not in self.cfg: self.cfg["audio"] = {}
                    # Only overwrite if the user hasn't set it manually
                    if not self.cfg["audio"].get("rxDevice") and detection["rx"]:
                        self.cfg["audio"]["rxDevice"] = detection["rx"]
                    if not self.cfg["audio"].get("txDevice") and detection["tx"]:
                        self.cfg["audio"]["txDevice"] = detection["tx"]
                    self.audio.cfg = self.cfg["audio"]
                    print(f"[audio] auto-detect: {detection['pattern']} -> RX={detection['rx']!r}, TX={detection['tx']!r}")
                    self._audio_detection = detection
                else:
                    print("[audio] auto-detect: radio card not detected, use manual configuration")
                    self._audio_detection = detection
            except Exception as e:
                print(f"[audio] auto-detect error: {e}")
                self._audio_detection = {"detected": False, "rx": None, "tx": None,
                                          "pattern": None, "all_rx": [], "all_tx": []}
        else:
            self._audio_detection = {"detected": False, "rx": None, "tx": None,
                                      "pattern": None, "all_rx": [], "all_tx": []}

        self.rust_audio = None  # set by server.py when ham_audio.exe is available
        self._rig_power_on = True  # radio power state — updated by power_toggle
        self._ft8_tx_abort = False
        # Operator chat - session-only by design (no persistence layer),
        # a simple in-memory ring buffer capped at _CHAT_HISTORY_MAX
        # messages, see "chat_send" below. Cleared on every server restart.
        self._chat_history: list[dict] = []
        self._ft8_rx_enabled = False
        # Who started WSJT-X (uid) — needed for auto-stop on disconnect or
        # when the radio is released. Doesn't matter for multiple users
        # since only one can decode at a time (the backend is global), but
        # we need to know WHO in order to know when to stop.
        self._ft8_rx_owner_uid: str | None = None
        self._autoqso_uid: str | None = None  # the operator who started the current CQ/auto-QSO
        # Candidates collected from the CURRENT
        # decode batch when several stations reply to our CQ at once, plus
        # the pending decision task that picks among them after a short
        # collection window (see _decide_best_caller / qso_engine.pick_best_caller).
        self._cq_candidates: dict = {}
        self._cq_decision_task = None
        self._final_tx_seq = None   # number of the message closing a contact (RR73/73), until it has been sent
        self._last_auto_tx_action = None  # dict of the last sent auto-QSO message, for retransmission
        self._pre_pcm_cache = None  # (call_to, call_de, report, pcm_bytes, duration)  # auto-TX dedup: (call_to, report_or_grid)
        self._tx_watchdog_task = None  # asyncio Task for auto-off PTT
        self._tune_stop = False  # aborts the Tune tone
        self._tune_active = False
        self._level_try = None   # LevelFinder at work (automatic digital TX level)
        self._tune_ws = None           # connection that started TUNE
        self._tune_ws_gone = None
        self._ptt_owner = None         # who keyed voice PTT - see _tx_guard_tick
        self._mic_ws = None            # page whose microphone is connected - see _mic_mine
        self._cw_uid, self._cw_until = None, 0.0   # who is sending CW and until when
        self._cw_done_task = None                  # announces the end of the text being sent
        self._cw_tx_busy = False
        self._ptt_off_tries, self._ptt_off_next, self._ptt_alarm_t = 0, 0, 0
        self._ptt_alarms = 0

        # COM Bridge WS - for Windows EXE clients that create a virtual COM.
        # Clients connect over WSS to /ws/com-bridge, get a service->COM
        # mapping, and forward bytes in both directions. Used by CW Skimmer,
        # Logger32, HRD for remote access to the CI-V IC-7300 (and Yaesu/
        # Kenwood in the future).
        # Note: self.rig may be RigCAT() when CI-V is disabled - then the
        # bridge has nothing to offer and clients see service_status civ=false.
        civ_for_bridge = self.rig if isinstance(self.rig, CivRig) else None
        # can_write: a user may WRITE to the radio through the COM Bridge
        # only when they hold radio_lock or are an admin. Without this a
        # user without the lock could tune the frequency via CW Skimmer/HRD,
        # bypassing the UI locks.
        def _com_can_write(uid: str) -> bool:
            """
            May this user WRITE to the radio through the COM Bridge
            (change freq/mode/PTT from CW Skimmer/HRD)?

            Note: a viewer is already REJECTED at the WS connection stage
            (com_bridge_ws_handler), so only admin and operators are
            handled here.

            Write access is granted to:
              - admin (always)
              - an operator HOLDING radio_lock
            Not granted to:
              - an operator WITHOUT the lock (view only)
              - anyone without an account
            """
            if not uid:
                return False
            u = next((x for x in self.users if x.get('id') == uid), None)
            if not u:
                return False
            if u.get('role') == 'admin':
                return True
            # Operator - only when holding radio_lock
            # (a viewer won't reach here - rejected at connection)
            return self.radio_lock.get('user_id') == uid
        self.com_bridge_ws = ComBridgeWs(civ_rig=civ_for_bridge, hub=self.hub,
                                          log=print, can_write=_com_can_write)

        # ── DX Cluster manager (per-user telnet connections) ──────────────────
        self.dxcluster = None
        self._server_start_time = time.time()  # for computing uptime in /api/status
        if _DXCLUSTER_OK:
            async def _dx_broadcast(user_id: str, msg: dict):
                # dx_spot: broadcast to EVERYONE online, not just the user
                # whose cluster login received it (decided 2026-10-18) - this
                # is one shared radio/waterfall, so the admin's always-on
                # connection (see the idle watchdog's admin exemption) is
                # meant to feed spot flags to every operator, not just admin.
                # dx_status stays private to the connecting user - it's
                # feedback about THEIR OWN connect attempt (e.g. "login
                # failed"), broadcasting that to everyone would just be noise
                # about a connection they have nothing to do with.
                is_spot = msg.get("type") == "dx_spot"
                for ws, info in list(self.online_users.items()):
                    if is_spot or info.get("user_id") == user_id:
                        try:
                            await ws.send_json(msg)
                        except Exception:
                            pass
            self.dxcluster = ClusterManager(on_broadcast=_dx_broadcast)

        # ── Relay controller (Arduino SP5IOU SDR220 emulator) ─────────────────
        self.relay: RelayController | None = None
        self._relay_lock = asyncio.Lock()
        if _RELAY_OK:
            rcfg = self.cfg.get("relay", {})
            if rcfg.get("enabled") and rcfg.get("port"):
                try:
                    self.relay = RelayController(
                        port=rcfg["port"],
                        baudrate=int(rcfg.get("baudrate", 9600)),
                    )
                    asyncio.ensure_future(self._relay_connect_task())
                except Exception as e:
                    print(f"[relay] init error: {e}")

        # ── Scope/waterfall state and TX marker ──────────────────────────────────
        self._ft8_tx_freq_hz = 1000.0   # current target transmit frequency
        # NOTE: NOT 1500Hz — that's a documented "sweet spot"/reference
        # point of the IC-7300's internal digital processing in USB-D mode,
        # which produces a fixed notch (~185Hz wide) at exactly that
        # frequency in the RX audio path, independent of NB/NR/Notch/AGC/
        # PTT. Confirmed on two independent recordings (Audacity, no code
        # of ours involved) — present in USB-D, absent in plain USB. 1000Hz
        # is a safe distance from that point.
        self._ft8_tx_locked = False     # OLD mechanism — to be removed, kept
        # temporarily for future use in a "TX Hound" feature (planned
        # layer, separate session). NO LONGER used by the current code.
        self._ft8_tx_frozen = False     # NEW mechanism: TX frozen in place,
        # while RX automatically jumps to the frequency of every received
        # message addressed to US (call_to == CALLSIGN) — lets the operator
        # "freeze" TX and track the station currently transmitting to them,
        # without manually moving the RX marker.
        self._ft8_split_enabled = False # split mode: TX only above _ft8_split_min_hz
        self._ft8_split_min_hz = 1200.0
        self._ft8_rx_freq_hz = 1000.0   # independent RX marker (Rx Frequency panel) —
        # starts at the same value as TX, but can be moved completely
        # independently (e.g. listening on a different frequency than the current TX)

        # ── Fake Split (Rig Split) ───────────────────────────────────────────
        # Moves the VFO BEFORE transmitting so the TX audio lands near the
        # center of the SSB filter (~1500Hz), instead of near its edge —
        # at the edges the filter attenuates the signal (power drops,
        # ALC/splatter). The VFO is restored after transmitting. The logic
        # (the invariant on-air-freq = dial+audio) is in
        # _compute_fake_split. The enabled state is remembered in the config.
        self._fake_split_enabled = bool(self.cfg.get("ft8", {}).get("fakeSplit", False))
        self._fake_split_state = None  # dict {dial_hz, audio_hz} to restore after TX, or None

        # ── QSO automation (full FT8 automation) ────────────────────────────
        self._qso_engine = qso_engine.QsoEngine(my_call=CALLSIGN, my_grid=LOCATOR)
        self._auto_seq_enabled = True    # ALWAYS active (there's no longer a
                                          # UI toggle); clicking a macro is a manual override
        # FT8 safety timer (WSJT-X's "Tx Watchdog") - False means the
        # operator has NOT recently confirmed presence (click/TX macro),
        # and the automation MUST stop reacting to callers (see
        # _process_auto_qso) until an "ft8_timer_confirm" arrives from the
        # frontend (FT8Timer.confirm() in wsjtx.js).
        self._ft8_operator_present = True
        self._auto_cq_text = None        # the CQ text we're currently
        # "transmitting" (used to recognize that a received reply concerns
        # OUR CQ, not some unrelated message addressed to us outside a QSO context)
        # Message scheduled to be sent in the NEXT available 15s window,
        # generated by the automation (on_decode) — a single "slot", since
        # at any moment there can be only one pending automatic transmission.
        self._auto_pending_tx = None  # dict {call_to, call_de, report_or_grid, r_flag} or None
        # ── Periodic CQ calling ────────────────────────────────
        # When the user calls CQ, we don't transmit just once - we repeat
        # every full period (2 windows) until someone answers or the
        # user/timer stops it. Without this, CQ only went out once.
        self._cq_calling = False          # whether we're actively calling CQ in a loop
        self._cq_call_de = None           # our call (for the repeating CQ)
        self._cq_report = None            # our grid (CQ CALL GRID)
        self._cq_task = None              # the CQ-repeat loop task
        # Mutex protecting against PARALLEL execution of _ft8_tx_sequence —
        # without this, if the decoder returns multiple messages in one
        # window and more than one triggers an automatic reply (or the
        # automation coincides in time with a manual TX), two parallel
        # PTT/audio-feed calls would collide with each other. EVERY call to
        # _ft8_tx_sequence (manual and automatic) must go through this lock.
        self._ft8_tx_lock = asyncio.Lock()
        self._ft8_tx_period = 1  # 1 = xx:00/xx:30 windows (default), 2 = xx:15/xx:45
        self._qso_period_locked = False  # True once a period is locked in for the current QSO
        # Counter for "which automatic TX action is CURRENTLY the most
        # recently scheduled one" — see the comment where it's used in
        # _send_auto_tx/_ft8_tx_sequence_inner (stale-TX-guard).
        self._autoqso_tx_seq = 0
        self._ft8_on_air = None          # (call_to, report, r_flag) being transmitted now
        self._call_last_heard = {}       # call -> when its last transmission was decoded
        self._auto_band = None           # (band,) the CQ / automatic contact was started on
        self._auto_skip = set()          # stations given up by hand (STOP TX): answered only when chosen again
        self._ft8_early_open = False     # early decodes came, the full window not yet
        self._ft8_decode_mode = "FT8"  # "FT8" or "FT4" — which encoder/timing to use

        self.webrtc   = WebRTCAudioReceiver(
            on_pcm_frame=self.audio.feed_tx_pcm,
            on_track_started=self._webrtc_tx_start,
            on_track_ended=self._webrtc_tx_stop,
        ) if _WEBRTC else None
        # RX audio over WebRTC - one sender per connected client, keyed by
        # their ws (see webrtc_rx_audio.py). The RX audio path (2026-08-24
        # onward), replacing the ham_audio.exe WS/Opus path client-side.
        # Unlike self.webrtc (TX, exclusive - one transmitter at a time),
        # RX listening isn't exclusive, so this is a dict, not a single
        # shared instance.
        self._webrtc_rx_senders = {}
        self._rtc_jobs = {}     # ws -> its audio negotiation steps still running (_aside)
        self.wsjtx    = WsjtxUdpServer(self.hub.broadcast)
        self.tunnel   = TunnelManager(self.hub)
        self._caps_cache = {}

        # ── Radio Lock — one operator at a time ────────────────────────────────
        # Who currently "holds" the radio (can tune, key PTT, change mode).
        # Other users see the UI in read-only mode.
        # timeout_min: minutes of inactivity after which the radio is auto-released.
        # last_activity: time of the active operator's last action (for auto-release).
        self.radio_lock: dict = {
            "user_id":       None,
            "username":      None,
            "callsign":      None,
            "locked_at":     None,
            "last_activity": None,
            "timeout_min":   self.cfg.get("radio_lock_timeout", 20),
        }
        # Pending requests: {user_id: {"username", "callsign", "requested_at"}}
        self.radio_requests: dict = {}
        # Online users: {ws: {"user_id", "username", "callsign", "role", "joined_at"}}
        self.online_users: dict = {}
        # Login rate limiting (brute-force protection) - see the _login_* methods
        self._login_fails_ip: dict = {}    # {ip: {fails: [ts], blocked_until: ts}}
        self._login_fails_user: dict = {}  # {username: {...}}
        # Background loops under SUPERVISION - if they crash, the supervisor
        # restarts them (with growing backoff). Without this, one
        # unexpected error kills the feature until the server is manually restarted.
        self._supervise(lambda: self._radio_lock_watchdog(), "radio_lock_watchdog")
        # Device watchdog: checks the radio/rotators/relays every 1h and
        # reconnects stuck COM ports (only when the radio isn't
        # transmitting and no one holds the lock - so as not to interrupt a QSO).
        self._supervise(lambda: self._device_watchdog(), "device_watchdog")
        # Event-loop lag detector — DIAGNOSTICS for latency spikes.
        # Measures whether asyncio is freezing up. When the loop stalls
        # longer than a threshold (something synchronous is blocking it),
        # it prints this to the log along with the block duration. Points
        # at the culprit behind RTT/audio spikes at low CPU usage.
        self._supervise(lambda: self._loop_lag_monitor(), "loop_lag_monitor")
        # Scope pump — sends the freshest waterfall frame at a steady
        # 15fps FROM THE ASYNCIO LOOP (not from the reader thread). The
        # reader only writes _latest_scope; this pump reads and broadcasts
        # it. This way the radio's scope stream does NOT synchronize with
        # the loop on every frame — which used to block asyncio for 100-500ms.
        self._supervise(lambda: self._scope_pump(), "scope_pump")
        # Telemetry pump — same decoupling as the scope pump above, applied
        # to freq/mode/freqB/split/smeter/txmeter (2026-08-25). These used
        # to call civ.bcast() -> broadcast_sync -> run_coroutine_threadsafe
        # directly from _reader_loop/_poller_loop (real OS threads) on every
        # single change - up to a few dozen cross-thread loop wakeups/sec
        # during PTT (4 TX meters every poll cycle), competing with
        # WebRTC's own RTP send timing on the same loop. civ.py now only
        # writes the freshest message per metric into rig._telemetry_pending;
        # this pump drains and broadcasts them at a steady rate instead.
        self._supervise(lambda: self._telemetry_pump(), "telemetry_pump")
        self._supervise(lambda: self._audio_scope_loop(), "audio_scope")
        self._supervise(lambda: self._tx_guard_loop(), "tx_guard")
        # Update check: once at startup, in the background, admin-only notice.
        # Never blocks startup and stays silent on any network error.
        self._supervise(lambda: self._update_check_loop(), "update_check")
        # DX Cluster idle watchdog - a cluster connection lives on the
        # backend regardless of open browser tabs (by design, so spots
        # keep flowing in the background - see ClusterManager.get_history).
        # Without a limit that connection lives FOREVER once started - repeated disconnects were traced to exactly this: a second HAMCTRL install (closed browser, backend
        # connection never torn down) fighting a fresh login with the SAME
        # cluster callsign for the one session DXSpider allows per call.
        self._supervise(lambda: self._dxcluster_idle_watchdog(), "dxcluster_idle_watchdog")
        asyncio.ensure_future(self._dxcluster_autostart_admins())
        # Dziennik ALL.TXT (jak w WSJT-X): wszystko odebrane i nadane w
        # FT8/FT4, osobno dla kazdego operatora - patrz ft8_all_log.py.
        self._all_log = Ft8AllLog(DATA)
        self._audit = AuditLog(DATA)   # station log for the admin
        # Automatic copies of the log/accounts/settings (auto_backup.py). The
        # copy at the first start of a new version is made here, before use.
        self._backup = AutoBackup(DATA)
        self._backup.on_start(BUILD_MARKER)
        self._supervise(lambda: self._backup_loop(), "backup")
        # DXCC country list, refreshed weekly (cty_update.py)
        self._cty = CtyList(PUBLIC / "js" / "cty_data.js", DATA)
        self._supervise(lambda: self._cty_loop(), "cty_update")
        self._digi = Digi(self)        # DIGI window
        self._upload_lock = asyncio.Lock()
        self._supervise(lambda: self._upload_loop(), "qso_upload")
        self._supervise(lambda: self._stop_request_loop(), "stop_request")
        self._alert_last = {}          # alert kind -> last e-mail time (rate limit)
        # PSK Reporter upload (2026-11-14) - off unless the admin enables it.
        self._psk = PskReporter(self._psk_cfg)
        self._clublog_last = {}   # user_id -> last ClubLog upload result
        self._tfa_email_codes = {}   # user_id -> pending e-mail login code (hash, exp, tries)
        # Porty UDP audio WebRTC otwierane na routerze przez UPnP i odnawiane
        # (upnp_ports.py) - bez recznego przekierowania na routerze.
        if _WEBRTC and _udp_range and WEBRTC_UPNP:
            from upnp_ports import UpnpPortMapper
            self._upnp = UpnpPortMapper(*_udp_range)
            self._supervise(lambda: self._upnp.refresh_loop(), "upnp")

    async def _dxcluster_autostart_admins(self):
        """FIX: auto_connect used to fire ONLY when the user logged in
        (the WS connect handler), so after every server restart (new EXE
        install, reboot) the admin's cluster stayed down until an admin
        opened the page. The admin connection is the one meant to run 24/7
        (see _dxcluster_idle_watchdog's admin exemption), so start it at
        server startup too. Non-admins stay login-triggered on purpose -
        their connections get idle-disconnected after 1h anyway."""
        if not self.dxcluster:
            return
        await asyncio.sleep(5)   # let the rest of startup settle first
        for u in list(self.users):
            if u.get("role") != "admin":
                continue
            dx_cfg = u.get("dxcluster", {}) or {}
            if not (dx_cfg.get("auto_connect") and dx_cfg.get("host") and dx_cfg.get("login")):
                continue
            uid = u.get("id")
            existing = self.dxcluster.get_client(uid)
            if existing and existing.is_connected():
                continue
            try:
                print(f"[dxcluster] startup auto-connect for admin {u.get('username')!r} "
                      f"-> {dx_cfg['host']}:{dx_cfg.get('port', 7300)}", flush=True)
                await self.dxcluster.connect_user(
                    uid, dx_cfg["host"], int(dx_cfg.get("port", 7300)),
                    dx_cfg["login"], decrypt_secret(dx_cfg.get("password", "")), auto=True)
            except Exception as e:
                print(f"[dxcluster] startup auto-connect failed for "
                      f"{u.get('username')!r}: {e}", flush=True)

    async def _dxcluster_idle_watchdog(self):
        """
        Every CHECK_INTERVAL_S, disconnect any non-admin user's DX Cluster
        connection if none of their WS clients has had the DX Cluster or
        Radio/WSJT-X tab open (subscribed to the 'dxcluster' or 'scope'
        channel - see WSHub) for IDLE_TIMEOUT_S. "Open" is checked fresh
        each tick - idle_since only starts counting once a check finds
        them not engaged, so this is a full IDLE_TIMEOUT_S of continuous
        idleness, not just one bad sample.

        Admin is exempt on purpose: their cluster connection is the one
        meant to keep collecting spots for the shared Radio-tab waterfall
        flags even when nobody has a tab open at all.
        """
        if not self.dxcluster:
            return
        CHECK_INTERVAL_S = 300.0   # 5 min
        IDLE_TIMEOUT_S = 3600.0    # 1h
        idle_since: dict[str, float] = {}

        while True:
            try:
                await asyncio.sleep(CHECK_INTERVAL_S)
                now = time.time()
                connected = self.dxcluster.connected_user_ids()

                for user_id in connected:
                    u = self.find_user_by_id(user_id)
                    if u and u.get("role") == "admin":
                        idle_since.pop(user_id, None)
                        continue

                    engaged = False
                    for ws, info in list(self.online_users.items()):
                        if info.get("user_id") != user_id:
                            continue
                        subs = self.hub._subs.get(ws, set())
                        if 'dxcluster' in subs or 'scope' in subs:
                            engaged = True
                            break

                    if engaged:
                        idle_since.pop(user_id, None)
                        continue

                    since = idle_since.setdefault(user_id, now)
                    idle_s = now - since
                    if idle_s >= IDLE_TIMEOUT_S:
                        print(f"[dx-watchdog] user {user_id} idle {int(idle_s)}s "
                              f"(no DX Cluster/Radio tab open) - disconnecting cluster", flush=True)
                        await self.dxcluster.disconnect_user(user_id)
                        idle_since.pop(user_id, None)

                # Forget idle timers for users no longer connected at all
                for uid in list(idle_since.keys()):
                    if uid not in connected:
                        idle_since.pop(uid, None)

            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[dx-watchdog] error: {e}", flush=True)

    async def _telemetry_pump(self):
        """Reads the freshest freq/mode/freqB/split/smeter/txmeter messages
        coalesced by civ.py and sends them at a steady ~20Hz. Decouples
        that telemetry (reader/poller threads) from the event loop, same
        reasoning as _scope_pump."""
        while True:
            await asyncio.sleep(0.05)
            rig = self.rig
            if not rig:
                continue
            lock = getattr(rig, "_telemetry_lock", None)
            if lock is None:
                continue
            with lock:
                pending = rig._telemetry_pending
                if not pending:
                    continue
                rig._telemetry_pending = {}
            for msg in pending.values():
                try:
                    await self.hub.broadcast(msg)
                except Exception:
                    pass

    async def _scope_pump(self):
        """Reads the freshest scope frame from the radio and sends it every
        ~66ms (15fps). Decouples the scope stream (reader thread) from the event loop."""
        while True:
            await asyncio.sleep(0.066)
            rig = self.rig
            if not rig:
                continue
            frame = getattr(rig, "_latest_scope", None)
            if frame is not None:
                rig._latest_scope = None       # skonsumowane
                try:
                    await self.hub.broadcast(frame, channel="scope")
                except Exception:
                    pass

    async def _loop_lag_monitor(self):
        """Uruchamia WATEK-obserwator, ktory wykrywa blokade petli i zrzuca stos
        glownego watku W TRAKCIE blokady (nie po). Petla asyncio aktualizuje co
        chwile znacznik czasu; watek sprawdza go niezaleznie (ma wlasny rdzen /
        wywlaszczenie systemowe) i gdy znacznik sie nie odswieza = petla stoi.

        DIAGNOSTIC — off by default. Developer tool; a released club install
        should not print [looplag]. Enable only when chasing an event-loop stall
        by setting HAM_LOOPLAG=1. We skip the whole watchdog unless turned on."""
        import os as _os
        if _os.environ.get("HAM_LOOPLAG", "") not in ("1", "true", "TRUE", "yes"):
            # Diagnostic disabled. Don't return — the supervisor treats a return
            # as a crash and would restart us every few seconds. Just idle here.
            while True:
                await asyncio.sleep(3600)

        import time as _t
        import sys as _sys
        import traceback as _tb
        import threading as _threading

        self._loop_heartbeat = _t.monotonic()
        _main_id = _threading.main_thread().ident
        _state = {"dumped_at": 0.0}
        # Startup grace: first seconds bring one-off init blocks (scipy import
        # from bundle, launching ham_audio.exe, hamlib, RSA) — harmless, would
        # only spam the log. Only steady-state stalls matter.
        _start_ts = _t.monotonic()
        _grace_s = 15.0

        # Innermost frames that mean the loop is IDLE (sleeping in the OS
        # selector waiting for events), NOT blocked by our code. A "lag" whose
        # deepest frame is one of these is a false alarm — the loop simply had
        # nothing to do — so we skip it. Real blocks have our code or a slow
        # library (ssl, psutil, subprocess, numpy...) at the bottom of the stack.
        _IDLE_MARKERS = ("_poll", "select", "run_forever", "_run_once",
                         "_loop_self_reading")

        def _watchdog():
            while True:
                _t.sleep(0.02)
                if _t.monotonic() - _start_ts < _grace_s:
                    continue   # startup grace — ignore one-off init blocks
                _hb = getattr(self, "_loop_heartbeat", 0.0)
                _behind = (_t.monotonic() - _hb) * 1000.0
                # loop hasn't refreshed heartbeat for >120ms = stalled right now
                if _behind > 120 and (_hb - _state["dumped_at"]) > 0.001:
                    _state["dumped_at"] = _hb
                    try:
                        _f = _sys._current_frames().get(_main_id)
                        if _f is None:
                            continue
                        _stack = _tb.format_stack(_f)
                        # Look at the deepest frame; if it's idle polling, skip.
                        _deepest = _stack[-1] if _stack else ""
                        if any(_m in _deepest for _m in _IDLE_MARKERS):
                            continue   # healthy idle wait, not a block
                        print(f"[looplag] Loop BLOCKED ~{_behind:.0f}ms "
                              f"(a real block, not idleness):", flush=True)
                        for _line in _stack[-5:]:
                            print("  " + _line.strip().replace("\n", " | "),
                                  flush=True)
                    except Exception as _e:
                        print(f"  (dump failed: {_e})", flush=True)

        _th = _threading.Thread(target=_watchdog, daemon=True, name="loop-watchdog")
        _th.start()

        # Petla odswieza heartbeat tak czesto jak moze — gdy stoi, watek to widzi
        while True:
            self._loop_heartbeat = _t.monotonic()
            await asyncio.sleep(0.02)

    async def _update_check_loop(self):
        """Supervised wrapper: the update check at startup and then once a day
        (the server runs for months without a restart)."""
        try:
            await self._do_update_check()
        except Exception:
            pass   # never let the check crash the supervised task
        while True:
            await asyncio.sleep(86400)
            try:
                await self._run_update_check()
            except Exception as e:
                print(f"[update] check error: {e}", flush=True)

    async def _do_update_check(self):
        """Startup path: let the server finish coming up before touching the
        network, then run the actual check (_run_update_check). Separate from
        _run_update_check so the admin's manual "check now" button
        (/api/update/check) can run the check immediately, without waiting
        through this same 8s delay every time."""
        self._update_info = None   # {latest, current, url} once a newer one is found
        await asyncio.sleep(8.0)
        await self._run_update_check()

    async def _run_update_check(self):
        """Check GitHub Releases once for a newer HAMCTRL version and store a
        notice for the admin. Never downloads or installs anything — the admin
        fetches the new installer manually. Fully optional and silent:

          - Skipped if GITHUB_REPO is unset, or the admin turned off update
            checks (cfg 'updateCheck' = False).
          - Any network/parse error is swallowed; it must never disrupt startup
            or spam the log. This is the product 'phoning home', so it is a
            single best-effort request, off the hot path, that fails quietly.
        """
        if not GITHUB_REPO:
            return   # no repo configured yet — nothing to check against
        if self.cfg.get("updateCheck", True) is False:
            return   # admin disabled update checks

        api_url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"

        def _fetch_latest():
            # Runs in a thread — urllib is blocking. Short timeout so a slow or
            # unreachable GitHub never holds anything up.
            import urllib.request, json as _json
            req = urllib.request.Request(api_url, headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"HAMCTRL/{SERVER_VERSION}",
            })
            with urllib.request.urlopen(req, timeout=8) as r:
                data = _json.loads(r.read().decode("utf-8"))
            tag = (data.get("tag_name") or "").lstrip("vV")
            html = data.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases"
            return tag, html

        try:
            latest, url = await asyncio.to_thread(_fetch_latest)
        except Exception:
            return   # offline, rate-limited, no release yet — stay silent

        if latest and self._version_is_newer(latest, SERVER_VERSION):
            self._update_info = {"latest": latest, "current": SERVER_VERSION,
                                 "url": url}
            print(f"[update] Newer version available: {latest} "
                  f"(you have {SERVER_VERSION}) — {url}", flush=True)
            # Email the admin — but only ONCE per version. The check runs on
            # every startup, so without this guard a restart would re-send the
            # same notice. We remember the last version we emailed about in cfg;
            # a new version resets it. Opt-in: only if updateEmail is enabled and
            # SMTP is configured.
            already = self.cfg.get("updateEmailedVersion", "")
            # FIX. self._update_email_diag now records exactly what
            # happened on the LAST attempt (or non-attempt), surfaced via
            # /api/update/config -> AdminUpdate._render, instead of only a
            # server-console print nobody watching the UI ever sees.
            if not self.cfg.get("updateEmail", False):
                self._update_email_diag = ("Powiadomienie mailem jest wylaczone "
                                            "(wlacz przelacznik powyzej).")
            elif already == latest:
                self._update_email_diag = f"Mail o wersji {latest} zostal juz wyslany wczesniej."
            else:
                sent, diag = await self._email_admins_update(latest, url)
                self._update_email_diag = diag
                if sent:
                    self.cfg["updateEmailedVersion"] = latest
                    save_json(CFG_F, self.cfg)

    async def _email_admins_update(self, latest: str, url: str) -> tuple:
        """Email every admin who has an address about a new version.
        Returns (any_sent: bool, diagnostic: str) — the diagnostic explains
        exactly what happened (no admin has an email set, SMTP error(s), or
        who it was actually sent to), so the admin panel can show WHY an
        expected email never arrived instead of silence. Best-effort:
        exceptions are caught and folded into the diagnostic, never raised."""
        # Language: the server-wide install-time language (self.cfg["lang"],
        # seeded from the installer's language choice - see data.py's
        # get_cfg and /api/config/lang), NOT a per-admin preference (there
        # is no such stored setting - language in this app is a per-browser
        # localStorage choice, invisible to the server). A PL-installed HAMCTRL should email in Polish, an
        # EN-installed one in English.
        if self.cfg.get("lang", "pl") == "en":
            subject = f"HAMCTRL — new version {latest} available"
            body = (
                f"A new version of HAMCTRL is available: {latest}\n"
                f"Your current version: {SERVER_VERSION}\n\n"
                f"Download the new installer from the release page:\n  {url}\n\n"
                f"The installer will update your existing installation, keeping "
                f"your data (accounts, configuration, QSO log).\n\n"
                f"You can turn this notification off in the admin settings.\n\n"
                f"73 de HAMCTRL\n"
            )
        else:
            subject = f"HAMCTRL — dostepna nowa wersja {latest}"
            body = (
                f"Dostepna jest nowa wersja HAMCTRL: {latest}\n"
                f"Twoja obecna wersja: {SERVER_VERSION}\n\n"
                f"Pobierz nowy instalator ze strony wydania:\n  {url}\n\n"
                f"Instalator zaktualizuje istniejaca instalacje, zachowujac dane "
                f"(konta, konfiguracje, dziennik QSO).\n\n"
                f"To powiadomienie mozna wylaczyc w ustawieniach administratora.\n\n"
                f"73 de HAMCTRL\n"
            )
        any_sent = False
        admins_with_email = []
        sent_to = []
        errors = []
        for u in self.users:
            if u.get("role") != "admin":
                continue
            email_addr = u.get("email", "")
            if not email_addr:
                continue
            admins_with_email.append(email_addr)
            try:
                ok, err = await self._send_email(email_addr, subject, body)
                if ok:
                    any_sent = True
                    sent_to.append(email_addr)
                else:
                    errors.append(f"{email_addr}: {err}")
            except Exception as e:
                errors.append(f"{email_addr}: {e}")
        if not admins_with_email:
            diag = ("Zaden administrator nie ma ustawionego adresu e-mail "
                     "(PROFIL -> E-MAIL -> ZAPISZ PROFIL).")
        elif sent_to and not errors:
            diag = f"Wyslano do: {', '.join(sent_to)}."
        elif sent_to and errors:
            diag = f"Wyslano do: {', '.join(sent_to)}. Bledy: {'; '.join(errors)}."
        else:
            diag = f"Nie wyslano do nikogo. Bledy: {'; '.join(errors)}."
        return any_sent, diag

    @staticmethod
    def _version_is_newer(a: str, b: str) -> bool:
        """True if version string `a` is newer than `b`. Compares dotted numeric
        parts (1.10 > 1.9); a non-numeric suffix like '-dev' sorts as older so a
        clean release always beats a dev build of the same number."""
        def _parts(v):
            v = v.strip().lstrip("vV")
            dev = 1
            if "-" in v:
                v, _suf = v.split("-", 1)
                dev = 0   # '1.0-dev' < '1.0'
            nums = []
            for p in v.split("."):
                try:
                    nums.append(int(p))
                except ValueError:
                    nums.append(0)
            return nums, dev
        pa, da = _parts(a)
        pb, db = _parts(b)
        # pad to equal length
        n = max(len(pa), len(pb))
        pa += [0] * (n - len(pa))
        pb += [0] * (n - len(pb))
        if pa != pb:
            return pa > pb
        return da > db

    def find_user(self, username: str) -> dict | None:
        return next((u for u in self.users if u["username"].lower() == username.lower()), None)

    def find_user_by_id(self, uid: str) -> dict | None:
        return next((u for u in self.users if u["id"] == uid), None)

    def _migrate_plaintext_secrets(self):
        """One-time startup pass: encrypt any CloudLog/QRZ/HamQTH/SMTP
        credentials still stored as plaintext from before encryption at
        rest was added (see crypto_secrets.py). Idempotent - encrypt_secret()
        is a no-op on values already carrying the enc1: prefix, so this is
        safe to run on every startup.

        SMTP was found live 2026-08-26 (while diagnosing a silent
        update-notification email failure) to have been missed entirely by
        this pass since it was written - the password lives in self.cfg
        (config.json), not per-user in self.users like the others, so it
        needs its own separate encrypt-and-save step."""
        smtp_pw = self.cfg.get("smtp", {}).get("password", "")
        if smtp_pw:
            enc = encrypt_secret(smtp_pw)
            if enc != smtp_pw:
                self.cfg["smtp"]["password"] = enc
                save_json(CFG_F, self.cfg)
                print("[secrets] encrypted SMTP password in config.json", flush=True)
        changed = False
        for u in self.users:
            cl = u.get("cloudlog")
            if cl:
                for key in ("apiKeyQso", "apiKeyRadio"):
                    val = cl.get(key, "")
                    if val:
                        enc = encrypt_secret(val)
                        if enc != val:
                            cl[key] = enc
                            changed = True
            cb = u.get("callbook")
            if cb:
                for key in ("qrzPassword", "hamqthPassword"):
                    val = cb.get(key, "")
                    if val:
                        enc = encrypt_secret(val)
                        if enc != val:
                            cb[key] = enc
                            changed = True
            dx = u.get("dxcluster")
            if dx:
                val = dx.get("password", "")
                if val:
                    enc = encrypt_secret(val)
                    if enc != val:
                        dx["password"] = enc
                        changed = True
        if changed:
            save_json(USR_F, self.users)
            print("[secrets] encrypted CloudLog/QRZ/HamQTH/DX-Cluster credentials in users.json", flush=True)

    # Mirrors admin.js's DEFAULT_PERMS (the set a NEW user gets, and what
    # the admin-panel checkboxes fall back to for a user object that has
    # no "permissions" dict at all) - used below ONLY for a key that is
    # entirely ABSENT from a user's stored permissions, never for a key
    # explicitly set to false.
    _DEFAULT_PERMS = {
        "ptt": True, "rfPower": True, "rfGain": True, "mode": True,
        "band": True, "freq": True, "cw": True,
        "rotator": True, "log": True, "settings": False, "admin": False,
    }

    def _has_perm(self, uid: str, role: str, key: str) -> bool:
        """Admin always has access. Otherwise check the granular permission
        (permissions[key] in users.json, set from the user-edit form).
        NOTE: the JWT only carries id/role/username/pw_ver (see jwt_sign in
        /api/auth/login) - it does NOT carry permissions, so the full,
        current user record must be re-read from self.users instead of
        relying on the decoded token (which could be stale after an admin
        changes permissions without the user logging in again).

        FIX (2026-09-03): a key that
        is entirely ABSENT from a user's stored permissions dict used to
        be treated identically to one explicitly set to False - denied.
        That's correct for a key that was ALREADY being enforced (an
        admin who wanted it denied would have unchecked it, which DOES
        save an explicit False), but wrong for a key like "split" that was not enforced at first: it had no real effect before (the SPLIT button was gated by
        "freq" instead), so most existing accounts never got an explicit
        permissions.split value saved at all - "never set" here means
        "nobody ever made a decision about this", not "denied". Now: a
        key present in the dict (True OR False) is trusted as-is: an
        absent key falls back to _DEFAULT_PERMS, the same default a
        brand-new user gets (matches admin.js's own `u?.permissions ||
        DEFAULT_PERMS` fallback intent, just applied per-key instead of
        only when the whole dict is missing)."""
        if role == "admin":
            return True
        u = self.find_user_by_id(uid)
        perms = (u or {}).get("permissions", {})
        if key in perms:
            return bool(perms[key])
        # Fallback only covers the keys DEFAULT_PERMS actually defines
        # (the ones with this migration concern) - an unlisted key (e.g.
        # relay_N, which correctly defaults to False/not-granted unless
        # explicitly given - see /api/relay/action's own check) stays
        # denied by default, not silently opened.
        return self._DEFAULT_PERMS.get(key, False)

    def find_user_by_email(self, email: str) -> dict | None:
        return next((u for u in self.users
                     if (u.get("email") or "").lower() == email.lower()), None)

    # ── Radio Lock helpers ────────────────────────────────────────────────────
    def _radio_lock_state(self) -> dict:
        """Serializable radio-lock state (for WS broadcast and the API)."""
        return {
            "type":          "radio_lock_state",
            "locked":        self.radio_lock["user_id"] is not None,
            "user_id":       self.radio_lock["user_id"],
            "username":      self.radio_lock["username"],
            "callsign":      self.radio_lock["callsign"],
            "locked_at":     self.radio_lock["locked_at"],
            "timeout_min":   self.radio_lock["timeout_min"],
            # Seconds until the idle auto-release (2026-11-14) - shown to
            # everyone in the Operators panel as a countdown.
            "idle_left_s":   self._radio_idle_left_s(),
            "requests":      [
                {"user_id":    uid,
                 "username":   r["username"],
                 "callsign":   r["callsign"],
                 "requested_at": r["requested_at"]}
                for uid, r in self.radio_requests.items()
            ],
        }

    def _online_users_state(self) -> list:
        """List of currently connected users."""
        return [
            {"user_id":  v["user_id"],
             "username": v["username"],
             "callsign": v["callsign"],
             "role":     v["role"],
             "has_lock": v["user_id"] == self.radio_lock["user_id"]}
            for v in self.online_users.values()
        ]

    def _user_has_lock(self, user_id: str) -> bool:
        return self.radio_lock["user_id"] == user_id

    def _can_operate_tx(self, user_id: str, role: str) -> bool:
        """FT8/TX stop & automation actions: the TRX holder or an admin.
        When nobody holds the radio, any non-viewer may stop a leftover
        transmission (safety) - see _HOLDER_ONLY_TYPES in _ws_msg."""
        if role == "admin" or self._user_has_lock(user_id):
            return True
        return self.radio_lock.get("user_id") is None and role != "viewer"

    def _may_unkey(self, uid, role: str) -> bool:
        """PTT off: also from whoever keyed it, when the TRX has been lost since."""
        o = self._ptt_owner
        return bool(o and o["uid"] == uid) or self._can_operate_tx(uid, role)

    def _mic_mine(self, ws, uid) -> bool:
        """Is the connected microphone this page's (or the TRX holder's) to stop?"""
        o = self._mic_ws
        return o is None or o is ws or o not in self.online_users or self._user_has_lock(uid)

    def _lock_radio(self, user: dict):
        """Take over the radio for a user."""
        self._audit.add("trx_take", user.get("callsign") or user.get("username") or "")
        self.radio_lock.update({
            "user_id":       user["id"],
            "username":      user["username"],
            "callsign":      user.get("callsign", user["username"]),
            "locked_at":     time.time(),
            "last_activity": time.time(),
        })
        # Remove this user's request from the queue (if there was one)
        self.radio_requests.pop(user["id"], None)

    def _release_radio(self, reason: str = ""):
        """Release the radio."""
        if self.radio_lock.get("user_id"):
            self._audit.add("trx_release",
                            self.radio_lock.get("callsign") or self.radio_lock.get("username") or "",
                            "", reason)
        # Whoever is releasing/losing the radio - also stop WSJT-X if they
        # owned it. Called WITHOUT await because _release_radio is sync
        # (also used from the watchdog). The actual stop happens asynchronously.
        prev_owner = self.radio_lock.get("user_id")
        if prev_owner and prev_owner == self._ft8_rx_owner_uid and self._ft8_rx_enabled:
            asyncio.ensure_future(self._stop_wsjtx_auto("oddanie radia"))
        # ...and anything they left transmitting (CQ used to call forever).
        if prev_owner:
            self._stop_tx_task = asyncio.ensure_future(self._stop_unattended_tx(prev_owner))
        self.radio_lock.update({
            "user_id": None, "username": None,
            "callsign": None, "locked_at": None, "last_activity": None,
        })

    async def _stop_wsjtx_auto(self, reason: str):
        """Automatically stop WSJT-X for the given reason.

        Called when:
        - The WSJT-X owner disconnected (WS close)
        - The owner released the radio (manually or via the idle watchdog)
        - The owner lost the radio via an admin FORCE
        - The owner logged out

        Ensures decoding doesn't keep running "in the background" when no
        one is controlling the radio, and doesn't block the audio TX
        pipeline for other users."""
        if not self._ft8_rx_enabled:
            return
        print(f"[ft8rx] AUTO-STOP: {reason} (owner={self._ft8_rx_owner_uid})", flush=True)
        self._ft8_rx_enabled = False
        self._ft8_rx_owner_uid = None
        if self.rust_audio:
            try:
                await self.rust_audio.ft8_enable_rx(False, self._ft8_decode_mode)
            except Exception as e:
                print(f"[ft8rx] auto-stop rust_audio error: {e}")
        # Broadcast so every UI knows WSJT-X has been stopped
        await self.hub.broadcast({"type": "ft8_rx_status", "enabled": False})
        await self.hub.broadcast({"type": "wsjtx_status", "running": False,
                                   "decoding": False, "transmit": False})
        # Informational toast (does it go on the 'ft8' channel
        # automatically? No - this is control-level info for everyone)
        await self.hub.broadcast({"type": "toast",
                                   "msg": f"🛑 WSJT-X zatrzymany automatycznie ({reason})",
                                   "level": "warn"})

    def touch_activity(self, user_id: str):
        """Update the active operator's last-activity timestamp."""
        # DIAGNOSTIC - logs
        # every call so we can see whether this ever gets called at all for
        # that click (a frontend path that never sends a WS message would
        # mean nothing reaches here), and if it does, whether
        # _user_has_lock actually matched (a stale/mismatched user_id would
        # silently no-op here without this).
        _held_by = self.radio_lock.get("user_id")
        if self._user_has_lock(user_id):
            self.radio_lock["last_activity"] = time.time()
            print(f"[radio_lock] touch_activity: OK for uid={user_id!r} "
                  f"(held_by={_held_by!r})")
        else:
            print(f"[radio_lock] touch_activity: NO-OP for uid={user_id!r} "
                  f"- lock held by {_held_by!r} instead")

    # NOTE: _start_tx_watchdog used to be DEFINED TWICE in this same class
    # (Python takes the second one - see the definition near
    # _feature_allowed below) - the first one, the only one that
    # broadcast tx_watchdog_start/countdown/cancel, was therefore
    # COMPLETELY dead, unreachable code. The frontend never listened for
    # these message types anyway (the #wj-tx-watchdog element in
    # index.html was equally dead), so it was removed with no loss of
    # functionality - the real PTT watchdog is the second definition,
    # works independently, and is left unchanged.

    def _digi_level(self) -> float:
        """Level of digital transmissions: the one being tried, the one found
        for this band, or the slider in the configuration."""
        a = self.cfg.get("audio", {})
        if self._level_try:
            return self._level_try.level
        band = self._get_band_for_freq(int(getattr(self.rig, "freq", 0) or 0))
        return float((a.get("txVolumeBand") or {}).get(band) or a.get("txVolume", 4.0))

    async def _find_level(self, ws):
        """Digital TX level for this band, set by the radio's ALC. The tone
        starts quiet, SWR protection stays on, STOP TX and STOP end it."""
        async def say(msg, level="error"):
            await self.hub.broadcast({"type": "toast", "level": level, "msg": msg})
        band = self._get_band_for_freq(int(getattr(self.rig, "freq", 0) or 0))
        if not self._digi.data_ok():
            return await say("Przełącz radio w tryb DATA (USB-D)")
        if self._qso_engine.is_active() or self._cq_task:
            return await say("Automat FT8 jest włączony — najpierw go zatrzymaj")
        if not band or self._level_try:
            return
        lv = LevelFinder(self._digi_level())
        await self._start_tune(30.0, 1500.0, ws, lv)
        if lv.done:
            v = round(lv.level, 2)
            self.cfg.setdefault("audio", {}).setdefault("txVolumeBand", {})[band] = v
            save_json(CFG_F, self.cfg)
            print(f"[level] {band}: {v}x", flush=True)
            await say(f"✓ Poziom nadawania digi dla {band}: {v}x — zapamiętany", "success")
        elif lv.error == "low":
            await say("⛔ ALC nie drgnęło nawet przy najwyższym poziomie — zwiększ w radiu poziom modulacji USB")
        elif lv.error == "high":
            await say("⛔ ALC za wysokie nawet przy najniższym poziomie — zmniejsz w radiu poziom modulacji USB")
        elif lv.error == "none":
            await say("⛔ Radio nie podaje wskazań ALC — ustaw poziom suwakiem w konfiguracji")
        else:
            await say("Dobieranie poziomu przerwane — nic nie zmieniono", "info")

    async def _start_tune(self, duration_s: float, tone_hz: float = 1500.0, ws=None, lv=None):
        """Transmit a steady tone for duration_s seconds, for ATU tuning.

        Same path and same drive level as FT8/FT4: 48 kHz int16 mono, base
        amplitude 0.12, multiplied by txVolume in _webrtc_playback_loop
        (bulk_tx). Holds _ft8_tx_lock so an FT8 transmission can't start on
        top of the tone. Ends on time, on _tune_stop, or when PTT drops.
        With lv (LevelFinder) the level follows the ALC readings.
        """
        if (self._tune_active or self._ft8_tx_lock.locked() or self.rig.ptt
                or getattr(self, "_vk_playing", None)):
            await self.hub.broadcast({"type": "toast", "level": "error",
                "msg": "⛔ TUNE: trwa nadawanie — najpierw je zatrzymaj"})
            return
        async with self._ft8_tx_lock:
            started_audio = False
            self._tune_stop = False
            self._tune_active = True   # SWR protection stays out of the way
            self._level_try = lv       # ... but not while looking for the level
            self._tune_ws = ws
            self._tune_ws_gone = None
            try:
                if not self.audio.tx_active:
                    dev = self.cfg.get("audio", {}).get("txDevice")
                    if not self.audio.start_tx(device=dev):
                        await self.hub.broadcast({"type": "toast", "level": "error",
                            "msg": "⛔ TUNE: nie udało się otworzyć karty dźwiękowej TX"})
                        return
                    started_audio = True
                self.audio.bulk_tx = True
                rate, frame = 48000, 960          # 20 ms frames
                total = int(duration_s * rate / frame)

                def tone(i):
                    n = np.arange(i * frame, (i + 1) * frame)
                    s = np.sin(2 * np.pi * tone_hz * n / rate)
                    if i == 0:                    # 5 ms fade-in, no key click
                        s[:240] *= np.linspace(0.0, 1.0, 240)
                    return (s * 32767 * 0.12).astype(np.int16).tobytes()

                print(f"[tune] START {tone_hz}Hz for {duration_s}s", flush=True)
                await self.rig.set_ptt(True)
                if not self.rig.ptt:
                    await self.hub.broadcast({"type": "toast", "level": "error",
                        "msg": "⛔ TUNE: radio nie potwierdziło nadawania"})
                    return
                await self.hub.broadcast({"type": "tune_status", "active": True,
                                          "duration": duration_s, "tone": tone_hz, "level": bool(lv)})
                await self.hub.broadcast({"type": "ptt", "ptt": True})
                # Paced against a fixed clock, ~100 ms ahead of the sound card,
                # so STOP takes effect at once.
                t0 = since = time.monotonic()
                freq, seen = getattr(self.rig, "freq", 0), getattr(self.rig, "alc_n", 0)
                for i in range(total):
                    if self._tune_stop or not self.rig.ptt:
                        break
                    if lv:
                        # Two fresh readings, the first may still be from before the change
                        now, n = time.monotonic(), getattr(self.rig, "alc_n", 0)
                        if self.rig.freq != freq:
                            break
                        if n >= seen + 2 and now - since > 0.5:
                            lv.reading(float(self.rig.alc))
                            since, seen = now, n
                        elif now - since > 4:
                            lv.error = "none"
                        if lv.done or lv.error:
                            break
                    self.audio.feed_tx_pcm(tone(i))
                    delay = t0 + (i - 5) * 0.02 - time.monotonic()
                    if delay > 0:
                        await asyncio.sleep(delay)
                else:
                    await asyncio.sleep(0.14)     # let the last frames play out
            except Exception as e:
                print(f"[tune] error: {e}", flush=True)
            finally:
                try:
                    while True:
                        self.audio._webrtc_pcm_queue.get_nowait()
                except Exception:
                    pass
                try: await self.rig.set_ptt(False)
                except Exception as e: print(f"[tune] set_ptt(False) error: {e}", flush=True)
                self.rig.ptt = False
                self.audio.bulk_tx = False  # back to the SSB-mic path
                if started_audio and self.audio.tx_active:
                    self.audio.stop_tx()
                self._tune_active = False
                self._level_try = None
                self._tune_ws = None
                await self.hub.broadcast({"type": "ptt", "ptt": False})
                await self.hub.broadcast({"type": "tune_status", "active": False})
                print(f"[tune] STOP (stop_flag={self._tune_stop})", flush=True)

    # ── TX guard: nobody at the controls / radio didn't confirm RX ─────
    _PTT_GONE_S = 6.0     # keying connection closed (the page reconnects after 3 s)
    _PTT_KEEP_S = 10.0    # page went silent without closing (it reports every 2 s)

    async def _tx_guard_loop(self):
        while True:
            await asyncio.sleep(0.5)
            await self._tx_guard_tick()
            await self._auto_band_tick()

    def _ptt_keep(self, uid, ws) -> bool:
        """The page that keyed PTT is still there (also after a reconnect).
        Never keys the radio by itself - False means "you're not transmitting"."""
        o = self._ptt_owner
        if not o or o["uid"] != uid or not self.rig.ptt:
            return False
        o.update(ws=ws, keep=time.monotonic(), gone=None)
        return True

    async def _auto_band_tick(self):
        """CQ and an automatic contact end when the VFO goes to another band,
        also when it is turned on the radio itself."""
        hz = int(getattr(self.rig, "freq", 0) or 0)
        if (not hz or not self._auto_band or self._fake_split_state
                or not (self._cq_calling or self._qso_engine.is_active())
                or self._get_band_for_freq(hz) == self._auto_band[0]):
            return
        print(f"[ft8] band changed from {self._auto_band[0]}: automation stopped", flush=True)
        self._stop_cq_calling()             # also sets _ft8_tx_abort
        self._autoqso_tx_seq += 1
        self._qso_engine.abort_qso()
        self._qso_period_locked = False
        await self.hub.broadcast({"type": "auto_qso_status", "state": "IDLE", "partner": None})
        await self.hub.broadcast({"type": "toast", "level": "warn",
                                  "msg": "Pasmo zmienione — automat FT8/FT4 zatrzymany"})

    async def _auto_start_here(self):
        """The operator starts something in FT8/FT4: remember the band."""
        await self._auto_band_tick()        # what was running on another band ends first
        self._auto_band = (self._get_band_for_freq(int(self.rig.freq or 0)),)

    def _skip_partner(self):
        """STOP TX / skip: the automation does not go back to this station by itself."""
        call = None
        if self._qso_engine.is_active():
            call = self._qso_engine.partner_call
        elif self._ft8_on_air:
            call = self._ft8_on_air[0]
        elif self._final_tx_seq is not None and self._last_auto_tx_action:
            call = self._last_auto_tx_action["call_to"]     # the closing message was still waiting
        if call and call != "CQ":
            self._auto_skip.add(qso_engine.base_call(call))

    async def _tx_guard_tick(self):
        now = time.monotonic()
        o = self._ptt_owner
        if o and not self.rig.ptt:
            self._ptt_owner = o = None
        if o:
            if o["ws"] in self.online_users:
                o["gone"] = None
            elif o["gone"] is None:
                o["gone"] = now
            if ((o["gone"] is not None and now - o["gone"] > self._PTT_GONE_S)
                    or (o["keep"] is not None and now - o["keep"] > self._PTT_KEEP_S)):
                await self._drop_ptt("utracono połączenie z operatorem")
        if self._tune_active and self._tune_ws is not None:
            if self._tune_ws in self.online_users:
                self._tune_ws_gone = None
            elif self._tune_ws_gone is None:
                self._tune_ws_gone = now
            elif now - self._tune_ws_gone > self._PTT_GONE_S:
                self._tune_stop = True
        await self._ptt_off_retry(now)

    async def _cw_stop(self):
        """Stop the CW text being sent; its "done" must not come later, during
        the next text or somebody else's transmission."""
        self._cw_until = 0.0
        if self._cw_done_task:
            self._cw_done_task.cancel()
            self._cw_done_task = None
        try:
            if not self.rig.sim:
                await self.rig.stop_cw_dtr_rts()
        finally:
            await self.hub.broadcast({"type": "ptt", "ptt": False})
            await self.hub.broadcast({"type": "cw_stopped"})

    async def _drop_ptt(self, reason: str):
        """Unkey a transmission whose operator is gone."""
        self._ptt_owner = None
        print(f"[ptt] dropped: {reason}", flush=True)
        _ptt_log_line(f"PTT dropped: {reason}")
        self.rig.ptt = False
        try: await self.rig.set_ptt(False)
        except Exception as e: print(f"[ptt] drop error: {e}", flush=True)
        if self._tx_watchdog_task:
            self._tx_watchdog_task.cancel()
            self._tx_watchdog_task = None
        await self.hub.broadcast({"type": "ptt", "ptt": False})
        await self.hub.broadcast({"type": "toast", "level": "error",
                                  "msg": f"⛔ PTT wyłączone — {reason}"})

    async def _ptt_off_retry(self, now: float):
        """The radio didn't confirm PTT OFF: keep asking until it does."""
        r = self.rig
        if not getattr(r, "ptt_off_pending", False):
            if self._ptt_alarm_t:
                self._ptt_alarm_t = 0
                await self.hub.broadcast({"type": "toast", "msg": "✓ Radio potwierdziło koniec nadawania"})
            self._ptt_off_tries, self._ptt_off_next, self._ptt_alarms = 0, 0, 0
            return
        if r.ptt or now < self._ptt_off_next:
            return
        self._ptt_off_tries += 1
        self._ptt_off_next = now + (1.0 if self._ptt_off_tries < 10 else 5.0)
        try: await r.set_ptt(False)
        except Exception: pass
        if not r.ptt_off_pending:
            return
        if not getattr(r, "ptt_keyed", False):
            # PTT ON was never confirmed either (radio off?) - no alarm
            if self._ptt_off_tries >= 10:
                r.ptt_off_pending = False
            return
        if (self._ptt_off_tries >= 2 and self._ptt_alarms < 4
                and (not self._ptt_alarm_t or now - self._ptt_alarm_t > 30)):
            first = not self._ptt_alarm_t
            self._ptt_alarms += 1
            self._ptt_alarm_t = now
            await self.hub.broadcast({"type": "toast", "level": "error",
                "msg": "⚠ UWAGA: radio nie potwierdza wyłączenia PTT — może nadal nadawać! Sprawdź radio."})
            if first:
                print("[ptt] ALARM: radio does not confirm PTT OFF - retrying", flush=True)
                _ptt_log_line("ALARM: radio does not confirm PTT OFF - retrying")
                self._alert_task = asyncio.ensure_future(self._admin_alert(
                    "ptt", "Radio nie potwierdza wyłączenia PTT - może nadal nadawać",
                    "The radio does not confirm PTT off - it may still be transmitting"))

    async def _stop_unattended_tx(self, uid):
        """Everything this operator left transmitting: CQ loop, auto-QSO,
        FT8 in progress, TUNE, voice keyer, voice PTT."""
        if self._autoqso_uid == uid:
            self._auto_skip.clear()
        if self._autoqso_uid == uid and (self._cq_calling or self._qso_engine.is_active()
                                         or self._ft8_tx_lock.locked()):
            print(f"[ft8] operator uid={uid!r} left - stopping CQ/automation", flush=True)
            self._stop_cq_calling()          # also sets _ft8_tx_abort
            self._autoqso_tx_seq += 1        # drop anything already scheduled
            if self._qso_engine.is_active():
                self._qso_engine.abort_qso()
                self._qso_period_locked = False
            await self.hub.broadcast({"type": "auto_qso_status", "state": "IDLE", "partner": None})
        self._tune_stop = True
        self._vk_abort = True
        if self._ptt_owner and self._ptt_owner["uid"] == uid and self.rig.ptt:
            await self._drop_ptt("operator oddał radio")
        if self._cw_uid == uid and time.time() < self._cw_until:
            try: await self._cw_stop()
            except Exception as e: print(f"[cw] stop error: {e}", flush=True)

    # ── SWR TX protection (2026-11-14) ─────────────────────────────────
    # A remote operator can't see or hear that an antenna/feeder just failed
    # (wind, connector, wrong antenna selected) - and the FT8 automation
    # would keep keying into it every 30 s. If SWR stays above the limit
    # for two consecutive fresh readings (~0.6 s) while WE are transmitting,
    # TX is stopped and everyone is told why. Not during the TUNE carrier
    # (tuning an external tuner = high SWR on purpose) and not during the
    # radio's own ATU cycle (the radio transmits by itself then, our PTT is
    # off). ALC is deliberately NOT guarded - speech peaks push it up in
    # normal operation and it doesn't endanger the radio.
    _SWR_TRIP = 3.0

    async def _swr_guard_tick(self):
        r = self.rig
        if not getattr(r, "ptt", False) or (
                getattr(self, "_tune_active", False) and not self._level_try):
            self._swr_hi = 0
            return
        n = getattr(r, "swr_n", 0)
        if n == getattr(self, "_swr_last_n", None):
            return                      # no new reading since last tick
        self._swr_last_n = n
        swr = float(getattr(r, "swr", 1.0) or 1.0)
        self._swr_hi = (getattr(self, "_swr_hi", 0) + 1) if swr > self._SWR_TRIP else 0
        if self._swr_hi >= 2:
            self._swr_hi = 0
            await self._swr_trip(swr)

    async def _swr_trip(self, swr: float):
        print(f"[swr] TX STOPPED: SWR {swr:.1f} > {self._SWR_TRIP}", flush=True)
        self._audit.add("swr_trip", self.radio_lock.get("callsign") or "", "",
                        f"SWR {swr:.1f} na {getattr(self.rig, 'freq', 0) / 1e6:.3f} MHz")
        _mhz = f"{getattr(self.rig, 'freq', 0) / 1e6:.3f}"
        _op = self.radio_lock.get("callsign") or "?"
        asyncio.ensure_future(self._admin_alert(
            "swr", f"Ochrona SWR przerwała nadawanie: SWR {swr:.1f} na {_mhz} MHz (operator {_op})",
            f"SWR protection stopped the transmission: SWR {swr:.1f} on {_mhz} MHz (operator {_op})"))
        _ptt_log_line(f"SWR protection: TX stopped at SWR {swr:.1f}")
        self._ft8_tx_abort = True
        self._autoqso_tx_seq += 1        # also a message waiting for its turn
        self._stop_cq_calling()
        if self._qso_engine.is_active():
            self._qso_engine.abort_qso()
            self._qso_period_locked = False
            await self.hub.broadcast({"type": "auto_qso_status",
                                       "state": "IDLE", "partner": None})
        self.rig.ptt = False
        if not self.rig.sim:
            try: await self.rig.set_ptt(False)
            except Exception as e: print(f"[swr] set_ptt(False) error: {e}", flush=True)
        if getattr(self.audio, "tx_active", False):
            self.audio.stop_tx()
        await self.hub.broadcast({"type": "ptt", "ptt": False})
        await self.hub.broadcast({"type": "toast", "level": "error",
            "msg": f"⛔ Nadawanie przerwane: SWR {swr:.1f} (limit {self._SWR_TRIP:.0f}:1) "
                   f"— sprawdź antenę / tuner"})

    async def _relay_connect_task(self):
        """Connect to the Arduino relay controller in the background."""
        if self.relay:
            await self.relay.connect()

    async def _relay_reconnect_task(self):
        """Disconnect and reconnect with the new configuration."""
        async with self._relay_lock:
            await self._relay_reconnect()

    async def _relay_reconnect(self):
        if self.relay:
            await self.relay.disconnect()
            self.relay = None
        rcfg = self.cfg.get("relay", {})
        if _RELAY_OK and rcfg.get("enabled") and rcfg.get("port"):
            try:
                self.relay = RelayController(
                    port=rcfg["port"],
                    baudrate=int(rcfg.get("baudrate", 9600)),
                )
                await self.relay.connect()
            except Exception as e:
                print(f"[relay] reconnect error: {e}")

    def _supervise(self, coro_factory, name: str, restart_delay: float = 5.0):
        """
        Run a background loop under supervision: if, despite internal
        try/except blocks, the task crashes (an unexpected exception, a
        bug), the supervisor RESTARTS it after restart_delay seconds.

        Without this, a single unexpected error kills the feature (e.g.
        the device watchdog or FT8 decoding) until the server is manually restarted.

        coro_factory: a zero-argument function that returns a coroutine
                      (not a coroutine itself!), e.g. lambda: self._device_watchdog()
        """
        async def _runner():
            _fails = 0
            while True:
                try:
                    await coro_factory()
                    # The loop ended normally (it shouldn't) - restart it
                    print(f"[supervisor] '{name}' ended on its own - restarting "
                          f"in {restart_delay}s", flush=True)
                except asyncio.CancelledError:
                    print(f"[supervisor] '{name}' cancelled (shutting down)", flush=True)
                    raise
                except Exception as e:
                    _fails += 1
                    print(f"[supervisor] '{name}' CRASHED ({_fails}x): "
                          f"{type(e).__name__}: {e}", flush=True)
                    import traceback as _tb
                    _tb.print_exc()
                    # Growing backoff on repeated failures (5s, 10s, 20s,
                    # ... max 300s) to avoid a crash loop
                    _delay = min(restart_delay * (2 ** min(_fails - 1, 6)), 300.0)
                    print(f"[supervisor] '{name}' restarting in {_delay:.0f}s",
                          flush=True)
                    await asyncio.sleep(_delay)
                    continue
                await asyncio.sleep(restart_delay)

        return asyncio.ensure_future(_runner())

    async def _device_watchdog(self):
        """
        Every 1h checks whether devices (radio, rotators, relays) respond
        on their COM port. If a port is stuck / a device doesn't respond -
        disconnects and reconnects (soft reset).

        SAFETY: doesn't touch anything when:
          - the radio is transmitting (PTT active) - we don't interrupt a transmission
          - someone holds radio_lock - we don't interrupt someone else's QSO
        In that case the check is deferred to the next cycle.

        The radio already has its own _reconnect_loop in civ.py (auto-
        recovers from SIM once the port frees up), so for the radio we
        only log its state and try to wake it up if it's in SIM despite an
        available port.
        """
        INTERVAL_S = 3600.0   # 1h
        # First check 5 min after startup (give time for initialization)
        await asyncio.sleep(300.0)

        while True:
            try:
                # ── Safety conditions ────────────────────────────────────
                ptt_active = bool(getattr(self.rig, "ptt", False))
                lock_held = self.radio_lock.get("user_id") is not None
                if ptt_active or lock_held:
                    reason = "PTT active" if ptt_active else "operator holding the radio"
                    print(f"[watchdog] skipping device check ({reason})",
                          flush=True)
                    await asyncio.sleep(INTERVAL_S)
                    continue

                print("[watchdog] checking devices...", flush=True)

                await self._watchdog_check_radio()
                await self._watchdog_check_relay()

            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[watchdog] general error: {e}", flush=True)

            await asyncio.sleep(INTERVAL_S)

    async def _watchdog_check_radio(self):
        """
        Radio: check whether CI-V responds. The radio has its own
        reconnect_loop in civ.py so here we only do diagnostics + force a
        retry if it's in SIM.
        """
        try:
            is_sim = bool(getattr(self.rig, "sim", False))
            has_port = getattr(self.rig, "_ser", None) is not None
            if is_sim:
                print("[watchdog] radio in SIMULATION - civ reconnect_loop "
                      "will try to recover the port automatically", flush=True)
                return
            if not has_port:
                print("[watchdog] radio: no open port", flush=True)
                return
            # Health check: ask for the frequency (command 0x03).
            # If the radio doesn't respond, get_freq returns None/raises.
            ok = False
            try:
                if hasattr(self.rig, "get_freq"):
                    # get_freq is async (CivRig) - called directly
                    f = await asyncio.wait_for(self.rig.get_freq(), timeout=5.0)
                    ok = f is not None and f > 0
            except Exception:
                ok = False
            if ok:
                print("[watchdog] radio OK (responds on CI-V)", flush=True)
            else:
                print("[watchdog] radio NOT RESPONDING - trying reconnect",
                      flush=True)
                # Close the port - civ's _reconnect_loop will reopen it
                try:
                    if hasattr(self.rig, "_ser") and self.rig._ser:
                        self.rig._ser.close()
                        self.rig._ser = None
                    if hasattr(self.rig, "_start_sim"):
                        self.rig._start_sim()  # this kicks off _reconnect_loop
                    print("[watchdog] radio: port closed, reconnect_loop "
                          "will try to recover", flush=True)
                except Exception as e:
                    print(f"[watchdog] radio reconnect error: {e}", flush=True)
        except Exception as e:
            print(f"[watchdog] radio check error: {e}", flush=True)

    async def _watchdog_check_relay(self):
        """Relays: check whether the Arduino responds to RPK, reconnect if not."""
        rcfg = self.cfg.get("relay", {})
        if not rcfg.get("enabled") or not rcfg.get("port"):
            return
        relay = getattr(self, "relay", None)
        if not relay:
            print("[watchdog] relay: no instance, trying to connect", flush=True)
            await self._relay_reconnect_task()
            return
        try:
            if not relay.is_connected():
                print("[watchdog] relay: disconnected, reconnecting", flush=True)
                await self._relay_reconnect_task()
                return
            # A missing reply is only logged: reopening the port restarts the
            # Arduino, which would drop every relay that is on.
            ok = await relay.read_all_states()
            print("[watchdog] relay OK (Arduino responds)" if ok else
                  "[watchdog] relay: no reply to RPK", flush=True)
        except Exception as e:
            print(f"[watchdog] relay check error: {e}", flush=True)

    # ── Admin e-mail alerts (2026-11-14) ───────────────────────────────
    # Things a remote admin can't see from home: the radio dropped off the
    # COM port, the audio engine died, the HTTPS certificate is about to
    # expire, the SWR protection stopped a transmission. Every alert goes to
    # the station log; if the admin enabled it (config "alertEmail"), also
    # by e-mail to every active admin with an address - at most once per
    # 30 minutes per kind.
    _ALERT_EVERY_S = 1800

    async def _admin_alert(self, kind: str, text: str, en: str, force: bool = False):
        self._audit.add("alert", "", "", text)
        print(f"[alert] {kind}: {text}", flush=True)
        if not (force or self.cfg.get("alertEmail")):
            return []
        now = time.time()
        if not force and now - self._alert_last.get(kind, 0) < self._ALERT_EVERY_S:
            return []
        self._alert_last[kind] = now
        to = sorted({(u.get("email") or "").strip() for u in self.users
                     if u.get("role") == "admin" and u.get("active", True) and u.get("email")})
        results = []
        for addr in to:
            when = time.strftime('%Y-%m-%d %H:%M:%S')
            if self._lang() == "en":
                ok, err = await self._send_email(addr, f"HAMCTRL - alert: {en[:60]}",
                                                 f"{en}\n\nStation: {CALLSIGN}\nTime: {when}\n")
            else:
                ok, err = await self._send_email(addr, f"HAMCTRL - alarm: {text[:60]}",
                                                 f"{text}\n\nStacja: {CALLSIGN}\nCzas: {when}\n")
            results.append((addr, ok, err))
            if not ok:
                print(f"[alert] e-mail to {addr} failed: {err}", flush=True)
        return results

    async def _health_watch(self):
        """Background check every 30 s for the admin alerts above."""
        rig_down = audio_down = rx_down = None
        last_cert_check = 0.0
        await asyncio.sleep(60)          # let everything start up first
        while True:
            try:
                now = time.time()
                # Radio (CI-V) connection
                if not getattr(self.rig, "sim", True):
                    if not getattr(self.rig, "connected", True):
                        rig_down = rig_down or now
                        if now - rig_down > 60:
                            await self._admin_alert("radio", "Utracono połączenie z radiem (CI-V / port COM) - od ponad minuty",
                                                    "Connection to the radio lost (CI-V / COM port) - for over a minute")
                    else:
                        rig_down = None
                # Audio engine (ham_audio.exe)
                ra = self.rust_audio
                if ra is not None and not getattr(ra, "_connected", True):
                    audio_down = audio_down or now
                    if now - audio_down > 60:
                        await self._admin_alert("audio", "Silnik audio (ham_audio) nie odpowiada od ponad minuty - brak dźwięku i dekodowania FT8",
                                                "The audio engine (ham_audio) has not responded for over a minute - no sound and no FT8 decoding")
                else:
                    audio_down = None
                # RX sound card (listening + FT8 waterfall)
                if getattr(self.audio, "rx_wanted", False) and not self.audio.rx_active:
                    rx_down = rx_down or now
                    if now - rx_down > 60:
                        await self._admin_alert("audio_rx", "Karta dźwiękowa RX niedostępna od ponad minuty - brak odsłuchu; serwer próbuje ją otworzyć co 5 s",
                                                "RX sound card unavailable for over a minute - no receive audio; the server tries to open it every 5 s")
                else:
                    rx_down = None
                # HTTPS certificate - twice a day is plenty
                if now - last_cert_check > 43200:
                    last_cert_check = now
                    cert = getattr(self, "_tls_cert_path", None)
                    if cert and __import__("os").path.exists(str(cert)):
                        import ssl as _ssl
                        try:
                            na = _ssl._ssl._test_decode_cert(str(cert)).get("notAfter")
                            days = (_ssl.cert_time_to_seconds(na) - now) / 86400 if na else 999
                            if days < 14:
                                await self._admin_alert("cert", f"Certyfikat HTTPS wygasa za {max(0, int(days))} dni ({na})",
                                                        f"The HTTPS certificate expires in {max(0, int(days))} days ({na})")
                        except Exception as e:
                            print(f"[alert] cert check error: {e}", flush=True)
            except Exception as e:
                print(f"[alert] health watch error: {e}", flush=True)
            await asyncio.sleep(30)

    # ── Voice keyer (2026-11-14) ───────────────────────────────────────
    # Recorded SSB messages ("CQ contest SQ3MZM...") - 4 slots per operator,
    # recorded in the browser (16 kHz mono WAV, max 30 s), stored in
    # DATA/voice/. Played on air through the SAME TX audio path as the live
    # microphone (TX volume/AGC, anti-lag, SWR protection all apply) with
    # the server keying PTT itself.
    _VK_SLOTS = 4
    _VK_MAX_S = 30

    def _vk_path(self, uid, slot: int):
        import re as _re
        safe = _re.sub(r"[^A-Za-z0-9_-]", "_", str(uid)) or "unknown"
        return DATA / "voice" / f"{safe}_{int(slot)}.wav"

    @staticmethod
    def _vk_read_wav(data: bytes):
        """(int16 numpy mono samples at 48 kHz, seconds) from a 16-bit PCM
        WAV, or raise ValueError."""
        import io, wave
        with wave.open(io.BytesIO(data), "rb") as w:
            if w.getsampwidth() != 2:
                raise ValueError("tylko 16-bit PCM WAV")
            ch, rate, n = w.getnchannels(), w.getframerate(), w.getnframes()
            if not (8000 <= rate <= 48000) or ch not in (1, 2):
                raise ValueError("nieobslugiwany format WAV")
            pcm = np.frombuffer(w.readframes(n), dtype="<i2")
        if ch == 2:
            pcm = pcm.reshape(-1, 2).mean(axis=1).astype(np.int16)
        secs = len(pcm) / rate
        if rate != 48000 and len(pcm):
            x_new = np.arange(int(len(pcm) * 48000 / rate)) * (rate / 48000.0)
            pcm = np.interp(x_new, np.arange(len(pcm)), pcm.astype(np.float32)).astype(np.int16)
        return pcm, secs

    async def _vk_play(self, uid: str, slot: int):
        """Transmit a recorded message. Runs as a task; _vk_stop aborts it."""
        p = self._vk_path(uid, slot)
        if not p.exists():
            return
        try:
            pcm, secs = self._vk_read_wav(p.read_bytes())
        except Exception as e:
            print(f"[voice] bad recording {p.name}: {e}", flush=True)
            return
        if getattr(self.rig, "ptt", False):
            return          # already transmitting (mic / FT8) - don't mix
        self._vk_abort = False
        self._vk_playing = slot
        started_audio = False
        try:
            if not self.audio.tx_active:
                dev = self.cfg.get("audio", {}).get("txDevice")
                self.audio.start_tx(device=dev)
                started_audio = True
            frame = 960                      # 20 ms at 48 kHz
            chunks = [pcm[i:i + frame].tobytes() for i in range(0, len(pcm), frame)]
            # Two frames ready before keying, so the first syllable isn't lost
            for c in chunks[:2]:
                self.audio.feed_tx_pcm(c)
            self.rig.ptt = True
            if not self.rig.sim:
                try: await self.rig.set_ptt(True)
                except Exception as e: print(f"[voice] set_ptt error: {e}", flush=True)
            await self.hub.broadcast({"type": "ptt", "ptt": True})
            await self.hub.broadcast({"type": "voice_status", "playing": slot})
            print(f"[voice] TX slot {slot} ({secs:.1f}s)", flush=True)
            # Real-time pacing against a fixed clock (no drift), keeping the
            # queue short - the playback thread's anti-lag drops anything
            # above 8 queued frames.
            t0 = time.time()
            for i, c in enumerate(chunks[2:], start=2):
                if self._vk_abort or not self.rig.ptt:
                    break
                self.audio.feed_tx_pcm(c)
                delay = t0 + (i - 1) * 0.02 - time.time()
                if delay > 0:
                    await asyncio.sleep(delay)
            if not self._vk_abort:
                await asyncio.sleep(0.12)    # let the queue and the card buffer play out
        finally:
            self.rig.ptt = False
            if not self.rig.sim:
                try: await self.rig.set_ptt(False)
                except Exception: pass
            if started_audio and self.audio.tx_active:
                self.audio.stop_tx()
            self._vk_playing = None
            await self.hub.broadcast({"type": "ptt", "ptt": False})
            await self.hub.broadcast({"type": "voice_status", "playing": None})

    # ── Any-radio support (2026-11-14) ─────────────────────────────────
    # The panel used to assume an Icom on CI-V everywhere (FIL1/2/3 filter
    # slots, the radio's own scope, autotune). rig_ui tells the browser what
    # the CONNECTED radio really has, so it can offer filter widths instead
    # of filter slots, hide what doesn't exist, and show an audio waterfall
    # when the radio has no scope of its own.
    _HAMLIB_WIDTHS = {
        "SSB": [1800, 2100, 2400, 2700, 3000],
        "CW":  [250, 500, 1000, 2400],
        "AM":  [3000, 6000, 9000],
        "FM":  [7000, 10000, 15000],
        "DATA": [500, 1200, 2400, 3000],
    }

    def _radio_models(self):
        """Radio list for the settings: every model the installed Hamlib
        knows (rigcat.hamlib_model_list), else the built-in short list."""
        try:
            from rigcat import hamlib_model_list
            full = hamlib_model_list()
        except Exception:
            full = None
        return full or HAMLIB_MODELS

    def _rig_has_scope(self) -> bool:
        return (isinstance(self.rig, CivRig)
                and bool(self.rig.profile.get("capabilities", {}).get("scope", False)))

    def _rig_ui_state(self) -> dict:
        civ = isinstance(self.rig, CivRig)
        return {"type": "rig_ui",
                "driver": "civ" if civ else "hamlib",
                "connected": bool(getattr(self.rig, "connected", False)),
                "sim": bool(getattr(self.rig, "sim", True)),
                "filterSlots": civ,                 # Icom FIL1/2/3
                "scope": self._rig_has_scope(),     # radio's own spectrum scope
                "autotune": civ,                    # CI-V 1C 01 02 tuner cycle
                "widths": {} if civ else self._HAMLIB_WIDTHS}

    async def _audio_scope_loop(self):
        """RADIO-tab waterfall for radios WITHOUT their own scope: a
        spectrum of the receiver audio (100-3000 Hz around the dial), sent
        as the same scope_frame message the Icom scope uses (source
        'audio'). Before this a non-scope radio showed the simulation with
        made-up stations. Runs only while someone has the RADIO tab open.
        Own level scaling - the waterfall module's smoothing state belongs
        to the FT8 waterfall."""
        q = None
        buf = np.zeros(0, dtype=np.float32)
        lo_db = hi_db = None
        F0, F1, NB = 100, 3000, 320
        while True:
            try:
                want = (not self._rig_has_scope()
                        and getattr(self.audio, "rx_active", False)
                        and any("scope" in s for s in list(self.hub._subs.values())))
                if not want:
                    if q is not None:
                        self.audio.unsubscribe_rx_pcm(q)
                        q = None
                    await asyncio.sleep(1.0)
                    continue
                if q is None:
                    q = self.audio.subscribe_rx_pcm(asyncio.get_running_loop(), maxsize=100)
                    buf = np.zeros(0, dtype=np.float32)
                rate = int(getattr(self.audio, "_rx_rate", 48000) or 48000)
                t_end = time.time() + 0.1
                while time.time() < t_end:
                    try:
                        chunk = await asyncio.wait_for(q.get(), timeout=0.15)
                    except asyncio.TimeoutError:
                        break
                    a = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
                    buf = np.concatenate((buf, a))[-8192:]
                if len(buf) < 2048:
                    continue
                win = buf[-4096:] * np.hanning(min(4096, len(buf)))
                spec = np.abs(np.fft.rfft(win, n=8192))
                freqs = np.fft.rfftfreq(8192, 1.0 / rate)
                edges = np.linspace(F0, F1, NB + 1)
                idx = np.searchsorted(freqs, edges)
                col = np.array([spec[idx[i]:max(idx[i] + 1, idx[i + 1])].max() for i in range(NB)])
                db = 20 * np.log10(col + 1e-9)
                p_lo, p_hi = float(np.percentile(db, 20)), float(np.percentile(db, 99.5))
                lo_db = p_lo if lo_db is None else lo_db * 0.9 + p_lo * 0.1
                hi_db = max(p_hi, lo_db + 25) if hi_db is None else hi_db * 0.9 + max(p_hi, lo_db + 25) * 0.1
                arr = np.clip((db - lo_db) / max(1e-6, hi_db - lo_db), 0, 1) * 160
                dial = int(getattr(self.rig, "freq", 0) or 0)
                mode = str(getattr(self.rig, "mode", "USB") or "USB")
                if mode.upper().startswith("LSB"):
                    lo, hi, data = dial - F1, dial - F0, arr[::-1]
                else:
                    lo, hi, data = dial + F0, dial + F1, arr
                await self.hub.broadcast({
                    "type": "scope_frame", "source": "audio",
                    "data": [int(v) for v in data],
                    # centerHz = the dial, so the axis reads +1k/+2k from the
                    # radio's frequency (like WSJT-X) rather than from the
                    # middle of the picture.
                    "centerHz": dial, "spanHz": hi - lo,
                    "loHz": lo, "hiHz": hi, "mode": mode,
                }, channel="scope")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[audio-scope] error: {e}", flush=True)
                await asyncio.sleep(1.0)

    def _psk_cfg(self):
        """(enabled, receiver call, receiver locator, software) for the PSK
        Reporter upload. The receiver is whoever operates the station now
        (TRX holder's callsign), else the station callsign; the locator is
        the station's (where the antenna is)."""
        _holder = (self.radio_lock.get("callsign") or "").strip().upper()
        _call = _holder if re.match(r"^(?=.*\d)(?=.*[A-Z])[A-Z0-9/]{3,12}$", _holder) else CALLSIGN
        _grid = (self.cfg.get("stationLocator") or LOCATOR or "").strip().upper()
        return (bool(self.cfg.get("pskReporter", False)), _call, _grid,
                f"HAMCTRL {SERVER_VERSION}")

    def _login_response(self, u: dict) -> dict:
        """Session token + login info (after the password, and the second
        factor if the account has one)."""
        # pw_ver = password version. A password change increments it in
        # users.json, invalidating all old tokens (they no longer match the new version).
        token = jwt_sign({"id": u["id"], "role": u["role"], "username": u["username"],
                          "pw_ver": int(u.get("pw_ver", 0))})
        # Force a change of the default password: when an admin logs in
        # still using the working default password (Admin1234!), the
        # frontend shows a password-change screen. CRITICAL for the
        # product - every club starts with the same default password,
        # so it MUST be changed on first login.
        must_change = (u.get("role") == "admin"
                       and verify_pw(ADMIN_PW, u.get("password", ""))
                       and not u.get("pw_changed"))
        return {"ok": True, "token": token, "role": u["role"],
                "username": u["username"],
                "callsign": CALLSIGN, "locator": LOCATOR,
                "must_change_password": must_change,
                "first_run": FIRST_RUN}

    # ── Two-factor login (2026-11-14) ──────────────────────────────────
    def _check_2fa_code(self, u: dict, code: str) -> bool:
        """Code from the authenticator app / the e-mail, or a one-time
        recovery code (removed once used)."""
        tfa = u.get("twofa") or {}
        code = (code or "").strip()
        if tfa.get("method") == "totp":
            if totp_verify(decrypt_secret(tfa.get("secret", "")), code):
                return True
        elif tfa.get("method") == "email":
            pend = self._tfa_email_codes.get(u["id"])
            if (pend and time.time() < pend["exp"] and pend["tries"] < 5):
                pend["tries"] += 1
                if verify_pw(code, pend["hash"]):
                    self._tfa_email_codes.pop(u["id"], None)
                    return True
        left = use_recovery_code(code, tfa.get("recovery", []))
        if left is not None:
            tfa["recovery"] = left
            save_json(USR_F, self.users)
            print(f"[auth] recovery code used by {u.get('username')!r} "
                  f"({len(left)} left)", flush=True)
            return True
        return False

    async def _send_2fa_email_code(self, u: dict, lang: str = "pl", enable: bool = False):
        """Send a 6-digit one-time code (valid 10 min) to the account's
        e-mail. Returns (ok, error)."""
        if not u.get("email"):
            return False, "konto nie ma adresu e-mail"
        code = f"{secrets.randbelow(1_000_000):06d}"
        self._tfa_email_codes[u["id"]] = {"hash": hash_pw_secure(code),
                                          "exp": time.time() + 600, "tries": 0}
        if lang == "en":
            what = "switching on two-factor login" if enable else "login"
            return await self._send_email(
                u["email"], f"HAMCTRL - code: {code}",
                f"Your one-time code ({what}) for the account {u.get('username')}: {code}\n\n"
                f"The code is valid for 10 minutes. If it is not you trying to log in, "
                f"change your password.\n")
        what = "włączenie logowania dwuetapowego" if enable else "logowanie"
        return await self._send_email(
            u["email"], f"HAMCTRL - kod: {code}",
            f"Twój jednorazowy kod ({what}) dla konta {u.get('username')}: {code}\n\n"
            f"Kod jest ważny 10 minut. Jeśli to nie Ty próbujesz się zalogować, "
            f"zmień hasło.\n")

    def _radio_idle_left_s(self):
        if not self.radio_lock.get("user_id"):
            return None
        last = self.radio_lock.get("last_activity") or self.radio_lock.get("locked_at") or time.time()
        return max(0, int(self.radio_lock["timeout_min"] * 60 - (time.time() - last)))

    async def _radio_lock_watchdog(self):
        """
        Every 30s checks whether the active operator has exceeded the idle
        timeout. If so — automatically releases the radio and broadcasts the state.
        """
        await asyncio.sleep(5)   # give it a moment to initialize
        while True:
            await asyncio.sleep(30)
            try:
                uid = self.radio_lock["user_id"]
                if not uid:
                    continue
                last = self.radio_lock["last_activity"] or self.radio_lock["locked_at"] or 0
                timeout_s = self.radio_lock["timeout_min"] * 60
                if time.time() - last > timeout_s:
                    uname = self.radio_lock["username"]
                    self._release_radio("bezczynnosc")
                    await self.hub.broadcast({
                        "type":    "radio_lock_state",
                        **self._radio_lock_state(),
                    })
                    await self.hub.broadcast({
                        "type":    "toast",
                        "message": f"Radio zwolnione automatycznie ({uname} — przekroczono czas bezczynnosci {self.radio_lock['timeout_min']} min)",
                    })
                    print(f"[radio_lock] Auto-release: {uname} exceeded the {self.radio_lock['timeout_min']} min timeout")
                else:
                    # Refresh everyone's countdown (activity resets it
                    # without a broadcast of its own).
                    await self.hub.broadcast({"type": "radio_lock_idle",
                                              "idle_left_s": self._radio_idle_left_s()})
            except Exception as e:
                print(f"[radio_lock] watchdog error: {e}")

    # ── SMTP — password reset ────────────────────────────────────────────────────
    def _lang(self, body=None) -> str:
        """Language of an e-mail: what the user's page is set to, otherwise
        the language chosen at installation (also used for admin alerts)."""
        lang = (body or {}).get("lang") if isinstance(body, dict) else None
        return lang if lang in ("pl", "en") else ("en" if self.cfg.get("lang") == "en" else "pl")

    async def _send_email(self, to_email: str, subject: str, body: str):
        """Generic SMTP send (subject + plain-text body) using the same SMTP
        config as password reset. Returns (True, None) or (False, error).
        Used for admin update notices as well as password resets."""
        import smtplib, email.message
        smtp_cfg = self.cfg.get("smtp", {})
        if not smtp_cfg.get("host") or not smtp_cfg.get("user") or not smtp_cfg.get("password"):
            return False, "SMTP niekompletny (host/user/haslo)"
        msg = email.message.EmailMessage()
        msg["Subject"] = subject
        msg["From"]    = smtp_cfg.get("from") or smtp_cfg["user"]
        msg["To"]      = to_email
        msg.set_content(body)
        host = smtp_cfg["host"]; port = int(smtp_cfg.get("port", 587))
        use_tls = smtp_cfg.get("use_tls", True)
        user = smtp_cfg["user"]; password = decrypt_secret(smtp_cfg["password"])
        def _send():
            if use_tls:
                with smtplib.SMTP(host, port, timeout=15) as s:
                    s.ehlo(); s.starttls(); s.ehlo(); s.login(user, password)
                    s.send_message(msg)
            else:
                with smtplib.SMTP_SSL(host, port, timeout=15) as s:
                    s.login(user, password); s.send_message(msg)
        try:
            await asyncio.to_thread(_send)
            print(f"[smtp] Email sent to {to_email}: {subject}")
            return True, None
        except Exception as e:
            print(f"[smtp] Send error to {to_email}: {e}")
            return False, str(e)

    async def _send_reset_email(self, to_email: str, username: str, token: str, base_url: str,
                                lang: str = "pl"):
        """
        Send an email via SMTP. Returns (True, None) or (False, error_str).
        """
        import smtplib, email.message
        smtp_cfg = self.cfg.get("smtp", {})
        if not smtp_cfg.get("host"):
            return False, "Brak hosta SMTP w konfiguracji"
        if not smtp_cfg.get("user"):
            return False, "Brak uzytkownika SMTP w konfiguracji"
        if not smtp_cfg.get("password"):
            return False, "Brak hasla SMTP — zapisz konfiguracje SMTP z haslem"

        reset_url = f"{base_url.rstrip('/')}/reset.html?token={token}&lang={lang}"
        msg = email.message.EmailMessage()
        msg["Subject"] = ("Ham Radio Control — password reset" if lang == "en"
                          else "Ham Radio Control — reset hasła")
        msg["From"]    = smtp_cfg.get("from") or smtp_cfg["user"]
        msg["To"]      = to_email
        msg.set_content(
            f"Hello {username},\n\n"
            f"A password reset was requested for your Ham Radio Control Server account.\n\n"
            f"Click the link below (valid for 1 hour):\n\n"
            f"  {reset_url}\n\n"
            f"If you did not ask for a password reset, ignore this e-mail.\n\n"
            f"73 de Ham Radio Control Server\n"
            if lang == "en" else
            f"Cześć {username},\n\n"
            f"Otrzymaliśmy prośbę o reset hasła do konta Ham Radio Control Server.\n\n"
            f"Kliknij poniższy link (ważny przez 1 godzinę):\n\n"
            f"  {reset_url}\n\n"
            f"Jeśli to nie Ty prosisz o reset hasła — zignoruj ten e-mail.\n\n"
            f"73 de Ham Radio Control Server\n"
        )

        host     = smtp_cfg["host"]
        port     = int(smtp_cfg.get("port", 587))
        use_tls  = smtp_cfg.get("use_tls", True)
        user     = smtp_cfg["user"]
        password = decrypt_secret(smtp_cfg["password"])

        def _send():
            if use_tls:
                with smtplib.SMTP(host, port, timeout=15) as s:
                    s.ehlo()
                    s.starttls()
                    s.ehlo()
                    s.login(user, password)
                    s.send_message(msg)
            else:
                with smtplib.SMTP_SSL(host, port, timeout=15) as s:
                    s.login(user, password)
                    s.send_message(msg)

        try:
            await asyncio.to_thread(_send)
            print(f"[smtp] Email sent to {to_email}")
            return True, None
        except smtplib.SMTPAuthenticationError as e:
            err = f"Blad autoryzacji SMTP ({e.smtp_code}): nieprawidlowy login lub haslo. Dla Gmail uzyj 'App Password'."
            print(f"[smtp] {err}")
            return False, err
        except smtplib.SMTPConnectError as e:
            err = f"Nie mozna polaczyc z {host}:{port} — sprawdz host i port."
            print(f"[smtp] {err}: {e}")
            return False, err
        except smtplib.SMTPException as e:
            err = f"Blad SMTP: {e}"
            print(f"[smtp] {err}")
            return False, err
        except TimeoutError:
            err = f"Timeout polaczenia z {host}:{port} — sprawdz host/port/firewall."
            print(f"[smtp] {err}")
            return False, err
        except Exception as e:
            err = f"Blad wysylania: {type(e).__name__}: {e}"
            print(f"[smtp] {err}")
            return False, err


    def get_rot(self, rid: int) -> Rotator | None:
        return next((r for r in self.rotators if r.id == rid), None)

    def init_rotators(self):
        for r in self.rotators: r.close()
        self.rotators = []
        for rc in self.cfg.get("rotators", []):
            if not rc.get("enabled", True): continue
            rot = Rotator(rc, self.hub.broadcast_sync)
            self.rotators.append(rot)      # connected by rot_poll in server.py
        n = len(self.rotators)
        print(f"[rotator] {n} active" if n else "[rotator] none configured")

    def _check_pw_ver(self, payload: dict | None) -> dict | None:
        """
        Check whether the token has the current password version (pw_ver).
        A password change increments pw_ver in users.json, so old tokens
        (with a lower version) stop working - this invalidates sessions on
        all devices.

        Returns the payload if OK, or None if the token is stale/invalid.
        Tokens issued before pw_ver was introduced (missing field) are
        accepted only when the user also has no pw_ver (i.e. never changed
        their password).
        """
        if not payload:
            return None
        uid = payload.get("id") or payload.get("user_id")
        if not uid:
            return None
        u = next((x for x in self.users if x.get("id") == uid), None)
        if not u:
            return None  # user deleted
        token_ver = int(payload.get("pw_ver", 0))
        user_ver = int(u.get("pw_ver", 0))
        if token_ver != user_ver:
            print(f"[auth] token rejected: pw_ver={token_ver} != {user_ver} "
                  f"(user {u.get('username')!r} changed their password)", flush=True)
            return None
        # SECURITY (2026-11-14): a token is valid for 7 days and used to
        # carry the role from LOGIN time - a deactivated account kept full
        # access, and a demoted admin kept admin rights, until the token
        # expired. Reject inactive accounts and always use the CURRENT role
        # from users.json (copy, so the caller can't mutate the payload).
        if not u.get("active", True):
            return None
        payload = dict(payload)
        payload["role"] = u.get("role", "viewer")
        # An admin still on the installer's default password gets no admin
        # (or any control) rights until it's changed - see
        # _has_default_admin_pw. The login screen forces the change, so a
        # real admin never notices; an attacker trying Admin1234! on a
        # public install gets a read-only viewer at most.
        if payload["role"] == "admin" and self._has_default_admin_pw(u):
            payload["role"] = "viewer"
            payload["must_change_password"] = True
        return payload

    def _has_default_admin_pw(self, u: dict) -> bool:
        """True if this account's password is still the installer default
        (ADMIN_PW). scrypt is deliberately slow, so the answer is cached per
        stored hash - it changes only when the password does."""
        if u.get("pw_changed"):
            return False
        stored = u.get("password", "")
        cache = getattr(self, "_default_pw_cache", None)
        if cache is None:
            cache = self._default_pw_cache = {}
        if stored not in cache:
            if len(cache) > 100:
                cache.clear()
            cache[stored] = verify_pw(ADMIN_PW, stored)
        return cache[stored]

    def _safe_reset_base_url(self, requested: str) -> str:
        """Base address for the link in a password-reset e-mail.

        SECURITY (2026-11-14): this used to be taken straight from the
        request body, so anyone could request a reset for the admin with
        base_url=https://attacker.example - the admin then got a GENUINE
        e-mail from this server whose link handed the reset token to the
        attacker (one click = account takeover). The browser's own address
        (location.origin) is still accepted, but only if it really is this
        server: the public address from the INTERNET tab (DuckDNS / own
        domain / static IP / tunnel), localhost, or a private LAN address.
        Anything else falls back to the public address."""
        import ipaddress
        from urllib.parse import urlsplit
        public = (getattr(self.tunnel, "_public_url", "") or "").rstrip("/")
        try:
            parts = urlsplit((requested or "").strip())
            host = (parts.hostname or "").lower()
            if parts.scheme in ("http", "https") and host:
                origin = f"{parts.scheme}://{parts.netloc}".rstrip("/")
                if public and host == (urlsplit(public).hostname or "").lower():
                    return origin
                if host == "localhost":
                    return origin
                try:
                    ip = ipaddress.ip_address(host)
                    if ip.is_private or ip.is_loopback:
                        return origin
                except ValueError:
                    pass
                print(f"[auth] reset link: ignoring foreign base_url {origin!r}", flush=True)
        except Exception:
            pass
        return public or f"https://localhost:{PORT}"

    async def _kick_user_sessions(self, uid: str, reason: str):
        """Close every open WebSocket of this user (role change,
        deactivation, password reset, deletion). The frontend reconnects on
        its own; the new connection goes through _check_pw_ver again, so it
        gets the new role - or is refused."""
        for _ws, _info in list(self.online_users.items()):
            if _info.get("user_id") == uid:
                print(f"[auth] closing session of {_info.get('username')!r}: {reason}",
                      flush=True)
                try:
                    await _ws.close(code=4001, message=b"session ended")
                except Exception:
                    pass

    # ── Login rate limiting (brute-force protection) ──────────────────
    # The server is on the internet (duckdns) - bots scan and try to crack
    # passwords. We limit login attempts per IP and per username.
    #
    # Rules:
    #   - max 5 failed attempts from one IP within 5 minutes -> 15 min block
    #   - max 5 failed attempts for one username within 5 min -> 15 min block
    #     (protects a specific account even when the attack comes from many IPs)
    #   - a successful login clears the counter for that IP and user
    # Data is kept in memory (reset on restart) - enough for a club server,
    # no need for Redis.
    _LOGIN_MAX_FAILS = 5           # how many failed attempts before a block
    _LOGIN_WINDOW_S = 300.0        # attempt-counting window (5 min)
    _LOGIN_BLOCK_S = 900.0         # how long the block lasts (15 min)

    def _rl_key_state(self, store: dict, key: str) -> dict:
        st = store.get(key)
        if st is None:
            st = {"fails": [], "blocked_until": 0.0}
            store[key] = st
        return st

    def _login_is_blocked(self, ip: str, username: str) -> tuple[bool, int]:
        """Is login blocked? Returns (blocked, seconds_left)."""
        now = time.time()
        for store, key in ((self._login_fails_ip, ip),
                           (self._login_fails_user, username)):
            if not key:
                continue
            st = store.get(key)
            if st and st["blocked_until"] > now:
                return True, int(st["blocked_until"] - now)
        return False, 0

    def _login_record_fail(self, ip: str, username: str):
        """Record a failed attempt. If the limit is exceeded - block."""
        self._audit.add("login_fail", username, ip)
        now = time.time()
        for store, key, label in ((self._login_fails_ip, ip, "IP"),
                                  (self._login_fails_user, username, "user")):
            if not key:
                continue
            st = self._rl_key_state(store, key)
            # Remove old attempts outside the window
            st["fails"] = [t for t in st["fails"] if now - t < self._LOGIN_WINDOW_S]
            st["fails"].append(now)
            if len(st["fails"]) >= self._LOGIN_MAX_FAILS:
                st["blocked_until"] = now + self._LOGIN_BLOCK_S
                st["fails"] = []
                print(f"[auth] BLOCKING {label}={key!r} for "
                      f"{int(self._LOGIN_BLOCK_S/60)} min "
                      f"(too many failed login attempts)", flush=True)

    def _login_record_success(self, ip: str, username: str):
        """Successful login - clear the counters."""
        self._audit.add("login_ok", username, ip)
        self._login_fails_ip.pop(ip, None)
        self._login_fails_user.pop(username, None)

    def _login_cleanup(self):
        """
        Remove old entries so the dicts don't grow without bound.
        STABILITY: under attack (millions of different usernames), just
        removing "empty" entries isn't enough - all of them have fresh
        attempts. So we additionally remove entries whose attempt window
        has already passed, and if the dict is still too big - hard-trim
        it to the most recent ones.
        """
        now = time.time()
        HARD_CAP = 500
        for store in (self._login_fails_ip, self._login_fails_user):
            # 1. Remove entries with no active block and no attempts in the window
            dead = []
            for k, st in store.items():
                st["fails"] = [t for t in st["fails"]
                               if now - t < self._LOGIN_WINDOW_S]
                if st["blocked_until"] < now and not st["fails"]:
                    dead.append(k)
            for k in dead:
                store.pop(k, None)
            # 2. Hard limit - if still too many (an attack), keep only
            #    active blocks + the most recent attempts
            if len(store) > HARD_CAP:
                blocked = {k: st for k, st in store.items()
                           if st["blocked_until"] > now}
                rest = [(k, st) for k, st in store.items()
                        if st["blocked_until"] <= now]
                # Most recent attempts at the end of the fails list
                rest.sort(key=lambda kv: (kv[1]["fails"][-1]
                                           if kv[1]["fails"] else 0),
                          reverse=True)
                keep = dict(rest[:max(0, HARD_CAP - len(blocked))])
                keep.update(blocked)  # blocks always stay
                store.clear()
                store.update(keep)
                print(f"[auth] cleanup: trimmed to {len(store)} entries "
                      f"(possible brute-force attack)", flush=True)

    # ── API ───────────────────────────────────────────────────────────────────
    async def api(self, method: str, path: str, body: dict,
                  user: dict | None, query: dict, client_ip: str = "") -> tuple[int, any]:
        p = path

        if p == "/api/auth/login" and method == "POST":
            un = body.get("username", "").lower()
            pw = body.get("password", "")

            # Rate limiting - check whether the IP/user is blocked
            blocked, secs_left = self._login_is_blocked(client_ip, un)
            if blocked:
                mins = max(1, secs_left // 60)
                print(f"[auth] login rejected (blocked) ip={client_ip} user={un!r}",
                      flush=True)
                return 429, {"error": f"Za duzo nieudanych prob. "
                                       f"Sprobuj ponownie za {mins} min."}

            u  = self.find_user(un)
            if not u or not u.get("active") or not verify_pw(pw, u.get("password", "")):
                self._login_record_fail(client_ip, un)
                # Sporadic cleanup of old entries. We check BOTH dicts -
                # an attacker could send millions of different usernames to
                # exhaust memory (_login_fails_user would grow unbounded).
                if (len(self._login_fails_ip) > 200
                        or len(self._login_fails_user) > 200):
                    self._login_cleanup()
                print(f"[auth] failed login ip={client_ip} user={un!r}", flush=True)
                return 401, {"error": "Błędne dane logowania"}

            self._login_record_success(client_ip, un)
            # Transparent upgrade: if this account still has a legacy SHA-256
            # hash, now that we have the correct plaintext, re-hash it with
            # scrypt and persist. Users migrate silently on their next login.
            if needs_rehash(u.get("password", "")):
                u["password"] = hash_pw_secure(pw)
                try:
                    save_json(USR_F, self.users)
                except Exception:
                    pass
            # Two-factor login (2026-11-14): the password was right, but the
            # account wants a second factor - hand out a 5-minute challenge
            # (NOT a session token: it has no "id", so _check_pw_ver rejects
            # it everywhere else) and wait for /api/auth/login-2fa.
            _tfa = u.get("twofa") or {}
            if _tfa.get("method") in ("totp", "email"):
                if _tfa["method"] == "email":
                    _ok_mail, _err = await self._send_2fa_email_code(u, self._lang(body))
                    if not _ok_mail:
                        return 500, {"error": f"Nie udalo sie wyslac kodu e-mail: {_err}"}
                _chal = jwt_sign({"tfa_uid": u["id"], "pw_ver": int(u.get("pw_ver", 0))},
                                 expires_in=300)
                return 200, {"ok": False, "twofa_required": True,
                             "method": _tfa["method"], "challenge": _chal}
            return 200, self._login_response(u)

        if p == "/api/auth/login-2fa" and method == "POST":
            _pl = jwt_verify(str(body.get("challenge", ""))) or {}
            u = self.find_user_by_id(_pl.get("tfa_uid")) if _pl.get("tfa_uid") else None
            if not u or not u.get("active") or int(_pl.get("pw_ver", -1)) != int(u.get("pw_ver", 0)):
                return 401, {"error": "Sesja logowania wygasla - zaloguj sie ponownie"}
            un = (u.get("username") or "").lower()
            blocked, secs_left = self._login_is_blocked(client_ip, un)
            if blocked:
                return 429, {"error": f"Za duzo nieudanych prob. "
                                       f"Sprobuj ponownie za {max(1, secs_left // 60)} min."}
            if not self._check_2fa_code(u, str(body.get("code", ""))):
                self._login_record_fail(client_ip, un)
                print(f"[auth] wrong 2FA code ip={client_ip} user={un!r}", flush=True)
                self._audit.add("login_2fa_fail", un, client_ip)
                return 401, {"error": "Zly kod"}
            self._login_record_success(client_ip, un)
            return 200, self._login_response(u)

        # ── Password reset: step 1 — send an email with a token ──────────────────
        if p == "/api/auth/reset-request" and method == "POST":
            email_or_user = body.get("email", "").strip().lower()
            # Look up by email or username
            u = (self.find_user_by_email(email_or_user) or
                 self.find_user(email_or_user))
            # Throttle: without this anyone could flood a user's mailbox
            # (and get the server's SMTP account blacklisted). Max 3 mails
            # per account and 10 requests per IP in 15 minutes; the answer
            # stays the same either way, so nothing is revealed.
            _now_rr = time.time()
            _rr = getattr(self, "_reset_req_log", None)
            if _rr is None:
                _rr = self._reset_req_log = {}
            if len(_rr) > 500:
                _rr.clear()
            _rr_keys = [f"ip:{client_ip}"] + ([f"user:{u['id']}"] if u else [])
            for _k in _rr_keys:
                _rr[_k] = [t for t in _rr.get(_k, []) if _now_rr - t < 900]
            _throttled = (len(_rr.get(f"ip:{client_ip}", [])) >= 10
                          or (u is not None and len(_rr.get(f"user:{u['id']}", [])) >= 3))
            for _k in _rr_keys:
                _rr[_k].append(_now_rr)
            if _throttled:
                print(f"[auth] reset request throttled ip={client_ip}", flush=True)
                u = None
            # Always respond "ok" — don't reveal whether the user exists
            if u and u.get("email"):
                from auth import make_reset_token
                token    = make_reset_token(u["id"], u["username"], u["email"])
                base_url = self._safe_reset_base_url(body.get("base_url", ""))
                ok, err  = await self._send_reset_email(u["email"], u["username"], token, base_url, self._lang(body))
                if not ok:
                    # Do NOT log the token itself — the log is a place a token
                    # could leak from, and it grants account takeover. Log only
                    # that delivery failed so the admin knows to check SMTP.
                    print(f"[auth] SMTP error sending reset for "
                          f"{u['username']!r}: {err} (token NOT written to the log)")
            return 200, {"ok": True, "message": "Jesli konto istnieje i ma email — link zostal wyslany"}

        # ── Password reset: step 2 — set the new password from the token ────────
        if p == "/api/auth/reset-confirm" and method == "POST":
            token    = body.get("token", "")
            new_pw   = body.get("password", "")
            if len(new_pw) < 8:
                return 400, {"error": "Haslo musi miec minimum 8 znakow"}
            from auth import consume_reset_token
            entry = consume_reset_token(token)
            if not entry:
                return 400, {"error": "Link resetowania jest nieprawidlowy lub wygasl (wazny 1h)"}
            u = self.find_user_by_id(entry["user_id"])
            if not u:
                return 400, {"error": "Uzytkownik nie istnieje"}
            u["password"] = hash_pw_secure(new_pw)
            u["pw_ver"] = int(u.get("pw_ver", 0)) + 1  # invalidate old tokens
            save_json(USR_F, self.users)
            print(f"[auth] Password reset for: {u['username']} "
                  f"(pw_ver={u['pw_ver']}, old sessions invalidated)")
            await self._kick_user_sessions(u["id"], "haslo zresetowane")
            self._audit.add("pw_reset_email", u.get("username"), client_ip)
            return 200, {"ok": True, "message": "Haslo zostalo zmienione — mozesz sie zalogowac"}

        # ── Password reset by an admin (no email) ─────────────────────────────
        if p == "/api/auth/admin-reset" and method == "POST":
            if not user: return 401, {"error": "Wymagane logowanie"}
            if user.get("role") != "admin": return 403, {"error": "Tylko admin"}
            target_id = body.get("user_id")
            new_pw    = body.get("password", "")
            if len(new_pw) < 8:
                return 400, {"error": "Haslo musi miec minimum 8 znakow"}
            u = self.find_user_by_id(target_id)
            if not u: return 404, {"error": "Uzytkownik nie istnieje"}
            u["password"] = hash_pw_secure(new_pw)
            u["pw_ver"] = int(u.get("pw_ver", 0)) + 1  # invalidate the user's old tokens
            # Account recovery by the admin also switches off two-factor
            # login (lost phone + lost recovery codes) - the user can turn
            # it back on in PROFILE.
            u.pop("twofa", None)
            u.pop("twofa_pending", None)
            save_json(USR_F, self.users)
            print(f"[auth] Admin reset the password for {u['username']!r} "
                  f"(pw_ver={u['pw_ver']}, old sessions invalidated)", flush=True)
            await self._kick_user_sessions(u["id"], "haslo zresetowane przez admina")
            self._audit.add("pw_reset_admin", u.get("username"), client_ip, f"przez {user.get('username')}")
            return 200, {"ok": True}

        if p == "/api/config/lang" and method == "GET":
            # Public (no auth) - deliberately placed BEFORE the "if not
            # user" gate right below. Read by an inline script at the very
            # top of index.html, which runs for EVERY visitor including a
            # fresh browser that has never logged in yet (before the
            # client-side redirect to login.html even happens) - so this
            # can't require a token the visitor doesn't have. Lets i18n.js
            # pick the server-wide default language (set at install time -
            # see HAMCTRL-installer.iss / data.py::get_cfg) instead of
            # always starting in Polish. A per-browser choice saved in
            # localStorage always overrides this once someone actually
            # toggles the language via the UI.
            return 200, {"lang": self.cfg.get("lang", "pl")}

        if not user:
            return 401, {"error": "Wymagane logowanie"}

        role = user.get("role", "viewer")
        uid  = user.get("id", "")
        # FIX: same promotion as ws_handler (see the comment there) - the
        # JWT's role is frozen at login time, so granting the "admin"
        # granular permission afterward only satisfied _has_perm() checks,
        # not the many plain "role == 'admin'" checks throughout this file.
        # A user with the Admin-panel permission should BE an admin, not a
        # partial one.
        if role != "admin":
            _u_obj_perm = self.find_user_by_id(uid) or {}
            if _u_obj_perm.get("permissions", {}).get("admin") and not user.get("must_change_password"):
                role = "admin"

        # ── Two-factor login settings (own account, PROFILE) ─────────────
        if p == "/api/auth/2fa" and method == "GET":
            _u = self.find_user_by_id(uid) or {}
            _t = _u.get("twofa") or {}
            return 200, {"method": _t.get("method"), "recovery_left": len(_t.get("recovery", [])),
                         "has_email": bool(_u.get("email")),
                         "smtp": bool(self.cfg.get("smtp", {}).get("host"))}

        if p.startswith("/api/auth/2fa/") and method == "POST":
            _u = self.find_user_by_id(uid)
            if not _u: return 404, {"error": "Brak konta"}
            _act = p.rsplit("/", 1)[-1]
            # Every change needs the current password (a stolen open session
            # alone can't switch the protection off).
            if _act in ("setup-totp", "setup-email", "disable", "logout-all"):
                if not verify_pw(str(body.get("password", "")), _u.get("password", "")):
                    return 403, {"error": "Zle haslo"}
            if _act == "setup-totp":
                _sec = totp_new_secret()
                _u["twofa_pending"] = {"method": "totp", "secret": encrypt_secret(_sec)}
                save_json(USR_F, self.users)
                return 200, {"secret": _sec, "uri": totp_uri(_sec, _u.get("username", "user"))}
            if _act == "setup-email":
                _ok_mail, _err = await self._send_2fa_email_code(_u, self._lang(body), enable=True)
                if not _ok_mail:
                    return 400, {"error": f"Nie udalo sie wyslac kodu: {_err}"}
                _u["twofa_pending"] = {"method": "email"}
                save_json(USR_F, self.users)
                return 200, {"ok": True}
            if _act == "enable":
                _pend = _u.get("twofa_pending") or {}
                _code = str(body.get("code", ""))
                if _pend.get("method") == "totp":
                    _good = totp_verify(decrypt_secret(_pend.get("secret", "")), _code)
                elif _pend.get("method") == "email":
                    _good = self._check_2fa_code({**_u, "twofa": {"method": "email"}}, _code)
                else:
                    return 400, {"error": "Najpierw wybierz sposob (aplikacja / e-mail)"}
                if not _good:
                    return 400, {"error": "Zly kod - sprobuj jeszcze raz"}
                _codes = new_recovery_codes()
                _u["twofa"] = {"method": _pend["method"], "secret": _pend.get("secret", ""),
                               "recovery": recovery_hashes(_codes)}
                _u.pop("twofa_pending", None)
                save_json(USR_F, self.users)
                print(f"[auth] 2FA ({_pend['method']}) enabled for {_u.get('username')!r}", flush=True)
                self._audit.add("2fa_on", _u.get("username"), client_ip, _pend["method"])
                return 200, {"ok": True, "recovery_codes": _codes}
            if _act == "disable":
                _u.pop("twofa", None)
                _u.pop("twofa_pending", None)
                save_json(USR_F, self.users)
                print(f"[auth] 2FA disabled for {_u.get('username')!r}", flush=True)
                self._audit.add("2fa_off", _u.get("username"), client_ip)
                return 200, {"ok": True}
            if _act == "logout-all":
                # Every token of this account stops working (other devices,
                # forgotten browsers); this browser logs in again.
                _u["pw_ver"] = int(_u.get("pw_ver", 0)) + 1
                save_json(USR_F, self.users)
                await self._kick_user_sessions(uid, "wylogowanie ze wszystkich urzadzen")
                self._audit.add("logout_all", _u.get("username"), client_ip)
                return 200, {"ok": True}
            return 404, {"error": "Nieznana akcja"}

        if p == "/api/auth/change-password" and method == "POST":
            old_pw  = body.get("old_password", "")
            new_pw  = body.get("new_password", "")
            u_obj   = self.find_user_by_id(uid)
            if not u_obj: return 404, {"error": "Brak konta"}
            if not verify_pw(old_pw, u_obj.get("password", "")):
                return 403, {"error": "Złe stare hasło"}
            if len(new_pw) < 8:
                return 400, {"error": "Hasło min. 8 znaków"}
            u_obj["password"] = hash_pw_secure(new_pw)
            # Mark that the password was changed from the default - disables
            # the forced password-change prompt on login (must_change_password).
            u_obj["pw_changed"] = True
            # Increment the password version - invalidates ALL old JWT
            # tokens (on other devices too). The user has to log in again
            # everywhere. Important when the password is changed because it leaked.
            u_obj["pw_ver"] = int(u_obj.get("pw_ver", 0)) + 1
            save_json(USR_F, self.users)
            print(f"[auth] password changed for {u_obj.get('username')!r}, "
                  f"pw_ver={u_obj['pw_ver']} (old tokens invalidated)", flush=True)
            # Generate a new token for the current session (so the user doesn't get logged out)
            new_token = jwt_sign({"id": u_obj["id"], "role": u_obj["role"],
                                   "username": u_obj["username"],
                                   "pw_ver": u_obj["pw_ver"]})
            return 200, {"ok": True, "token": new_token}

        if p == "/api/user/profile" and method == "POST":
            u_obj = self.find_user_by_id(uid)
            if not u_obj: return 404, {"error": "Brak konta"}
            # The reset link goes to this address: changing it takes the password
            if ("email" in body and str(body["email"] or "").strip()[:128] != (u_obj.get("email") or "")
                    and not verify_pw(str(body.get("password") or ""), u_obj.get("password", ""))):
                return 403, {"error": ("Zle haslo" if body.get("password") else "Podaj haslo, zeby zmienic adres e-mail"),
                             "need_password": True}
            # Field validation (defense against XSS - this data ends up in
            # HTML in the admin panel, the online-users list, etc.)
            if "callsign" in body:
                _cs = str(body.get("callsign", "")).strip().upper()
                if _cs and not re.match(r'^[A-Z0-9/]{1,16}$', _cs):
                    return 400, {"error": "Znak wywolawczy: tylko litery, cyfry i /"}
                u_obj["callsign"] = _cs
            if "locator" in body:
                _loc = str(body.get("locator", "")).strip().upper()
                if _loc and not re.match(r'^[A-Z0-9]{1,8}$', _loc):
                    return 400, {"error": "Lokator: tylko litery i cyfry"}
                u_obj["locator"] = _loc
            if "name" in body:
                _nm = re.sub(r'[<>"\']', '', str(body.get("name", "")).strip())[:64]
                u_obj["name"] = _nm
            if "email" in body:
                u_obj["email"] = str(body.get("email", "")).strip()[:128]
            save_json(USR_F, self.users)
            return 200, {"ok": True}

        if p == "/api/digi/user" and method in ("GET", "POST"):
            # Macros and station data of the DIGI window, per operator
            u_obj = self.find_user_by_id(uid)
            if not u_obj: return 404, {"error": "Brak konta"}
            if method == "POST":
                d = body.get("digi") if isinstance(body.get("digi"), dict) else {}
                sets = d.get("macros") if isinstance(d.get("macros"), list) else []
                u_obj["digi"] = {
                    "macros": [[[str(m[0])[:16], str(m[1])[:400]] if isinstance(m, list) and len(m) == 2 else None
                                for m in (s if isinstance(s, list) else [])[:8]] for s in (sets + [[]] * 4)[:4]],
                    "qth": str(d.get("qth") or "")[:40], "rig": str(d.get("rig") or "")[:80]}
                save_json(USR_F, self.users)
            return 200, {"ok": True, "digi": u_obj.get("digi") or {}}

        if p == "/api/user/tx_eq" and method == "GET":
            u_obj = self.find_user_by_id(uid)
            if not u_obj: return 404, {"error": "Brak konta"}
            return 200, {"ok": True, "tx_eq": u_obj.get("tx_eq", None)}

        if p == "/api/user/tx_eq" and method == "POST":
            u_obj = self.find_user_by_id(uid)
            if not u_obj: return 404, {"error": "Brak konta"}
            # Validate the structure: preset (str) and bands (dict with 5 bands)
            preset = body.get("preset", "default")
            bands = body.get("bands", {})
            if not isinstance(preset, str) or not isinstance(bands, dict):
                return 400, {"error": "Nieprawidlowa struktura"}
            # Validate the band values (int/float, range -20..+15)
            allowed_bands = {"bass", "mud", "clarity", "punch", "air"}
            clean_bands = {}
            for k, v in bands.items():
                if k in allowed_bands and isinstance(v, (int, float)):
                    clean_bands[k] = max(-20, min(15, float(v)))
            u_obj["tx_eq"] = {"preset": preset, "bands": clean_bands}
            save_json(USR_F, self.users)
            return 200, {"ok": True}

        # System-wide COM port listing — used by every settings dropdown that
        # picks a serial port (radio, CW DTR/RTS keyer, rotator), so the
        # operator selects from what Windows actually sees instead of typing
        # a port name by hand (source of confusion/typos, esp. with the many
        # COM ports the CI-V<->CW<->rotator setup can involve at once).
        # Shares the same 30s cache pattern as the relay port list below —
        # list_serial_ports() can be slow on Windows.
        if p == "/api/system/serial-ports" and method == "GET":
            if not self._has_perm(uid, role, "settings"):
                return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            now = time.time()
            if not hasattr(self, '_serial_ports_cache') or now - getattr(self, '_serial_ports_cache_time', 0) > 30:
                try:
                    self._serial_ports_cache = list_serial_ports() if _RELAY_OK else []
                except Exception as _pe:
                    print(f"[system] serial-ports enumeration failed: {_pe}")
                    self._serial_ports_cache = []
                self._serial_ports_cache_time = now
            return 200, {"ok": True, "ports": self._serial_ports_cache}

        # ── Relay controller (Arduino SP5IOU) ─────────────────────────────────
        if p == "/api/relay/config" and method == "GET":
            # Config + list of ports to choose from (admin only)
            if role != "admin":
                return 403, {"error": "Tylko admin"}
            rcfg = self.cfg.get("relay", {})
            # Cache the port list for 30s - list_serial_ports() can be slow on Windows
            now = time.time()
            if not hasattr(self, '_relay_ports_cache') or now - getattr(self, '_relay_ports_cache_time', 0) > 30:
                self._relay_ports_cache = list_serial_ports() if _RELAY_OK else []
                self._relay_ports_cache_time = now
            return 200, {
                "ok": True,
                "config": rcfg,
                "ports": self._relay_ports_cache,
                "connected": bool(self.relay and self.relay.is_connected()),
                "states": self.relay.get_states() if self.relay else [False] * 8,
                "max_pulse_s": MAX_PULSE_S if _RELAY_OK else 10.0,
            }

        if p == "/api/relay/config" and method == "POST":
            if role != "admin":
                return 403, {"error": "Tylko admin"}
            enabled = bool(body.get("enabled", False))
            port = str(body.get("port", "")).strip()
            baudrate = int(body.get("baudrate", 9600))
            relays = body.get("relays", [])
            if not isinstance(relays, list):
                return 400, {"error": "relays musi byc lista"}
            # Validate each relay
            clean_relays = []
            for i, r in enumerate(relays[:8]):
                if not isinstance(r, dict): continue
                mode = r.get("mode", "manual")
                if mode not in ("manual", "momentary"):
                    mode = "manual"
                clean_relays.append({
                    "id": i,
                    "name": str(r.get("name", f"REL{i}"))[:30],
                    "mode": mode,
                    "pulse_s": max(0.1, min(10.0, float(r.get("pulse_s", 1.0)))),
                    "visible": bool(r.get("visible", True)),
                })
            self.cfg["relay"] = {
                "enabled": enabled,
                "port": port,
                "baudrate": baudrate,
                "relays": clean_relays,
            }
            save_json(CFG_F, self.cfg)
            # Restart the Arduino connection
            asyncio.ensure_future(self._relay_reconnect_task())
            return 200, {"ok": True}

        if p == "/api/relay/state" and method == "GET":
            # Available to all logged-in users - state + relays visible per user
            rcfg = self.cfg.get("relay", {})
            configured = rcfg.get("relays", [])
            u_obj = self.find_user_by_id(uid) or {}
            u_perms = u_obj.get("permissions", {})
            # Admin sees all of them, a regular user only the ones granted via permissions[relay_N]
            visible_relays = []
            states = self.relay.get_states() if self.relay else [False] * 8
            for r in configured:
                rid = r.get("id", 0)
                perm_key = f"relay_{rid}"
                allowed = role == "admin" or bool(u_perms.get(perm_key, False))
                if allowed and r.get("visible", True):
                    visible_relays.append({
                        **r,
                        "state": states[rid] if 0 <= rid < 8 else False,
                    })
            return 200, {
                "ok": True,
                "connected": bool(self.relay and self.relay.is_connected()),
                "relays": visible_relays,
            }

        if p == "/api/relay/action" and method == "POST":
            # User clicks a relay button
            if not self.relay or not self.relay.is_connected():
                # The cable may be back - this click reconnects for the next one
                if self.cfg.get("relay", {}).get("enabled") and not self._relay_lock.locked():
                    asyncio.ensure_future(self._relay_reconnect_task())
                return 503, {"error": "Kontroler przekaznikow niepodlaczony"}
            relay_id = int(body.get("id", -1))
            if not 0 <= relay_id < 8:
                return 400, {"error": "Nieprawidlowy id przekaznika"}
            # Check permissions
            u_obj = self.find_user_by_id(uid) or {}
            u_perms = u_obj.get("permissions", {})
            perm_key = f"relay_{relay_id}"
            if role != "admin" and not u_perms.get(perm_key, False):
                return 403, {"error": "Brak dostepu do tego przekaznika"}
            # With the radio free it is allowed: a relay may switch its power on
            if role != "admin" and self.radio_lock["user_id"] and not self._user_has_lock(uid):
                holder = self.radio_lock["callsign"] or self.radio_lock["username"] or ""
                return 403, {"error": f"Przekazniki zablokowane - radio ma {holder}"}
            # Find this relay's configuration
            rcfg = self.cfg.get("relay", {})
            relay_conf = None
            for r in rcfg.get("relays", []):
                if r.get("id") == relay_id:
                    relay_conf = r
                    break
            if not relay_conf:
                return 404, {"error": "Przekaznik nieskonfigurowany"}
            mode = relay_conf.get("mode", "manual")
            if mode == "momentary":
                duration = float(relay_conf.get("pulse_s", 1.0))
                asyncio.ensure_future(self.relay.pulse(relay_id, duration))
                await self.hub.broadcast({"type": "relay_state", "id": relay_id, "state": True})
                # Broadcast the off state after the pulse (simplified - delayed)
                async def _notify_off():
                    await asyncio.sleep(duration + 0.1)
                    await self.hub.broadcast({"type": "relay_state", "id": relay_id,
                                              "state": bool(self.relay and self.relay.get_state(relay_id))})
                asyncio.ensure_future(_notify_off())
                return 200, {"ok": True, "mode": "momentary", "duration_s": duration}
            else:  # manual
                if not await self.relay.toggle(relay_id):
                    return 503, {"error": "Kontroler przekaznikow niepodlaczony"}
                state = self.relay.get_state(relay_id)
                await self.hub.broadcast({"type": "relay_state", "id": relay_id, "state": state})
                return 200, {"ok": True, "mode": "manual", "state": state}

        # ── DX Cluster ─────────────────────────────────────────────────────────
        if p == "/api/dxcluster/config" and method == "GET":
            u_obj = self.find_user_by_id(uid)
            if not u_obj: return 404, {"error": "Brak konta"}
            cfg = u_obj.get("dxcluster", {})
            # Don't return the password in plaintext (just a flag whether it's set)
            return 200, {
                "ok": True,
                "config": {
                    "host":         cfg.get("host", ""),
                    "port":         cfg.get("port", 7300),
                    "login":        cfg.get("login", ""),
                    "has_password": bool(cfg.get("password", "")),
                    "auto_connect": bool(cfg.get("auto_connect", False)),
                },
                "connected": bool(self.dxcluster and self.dxcluster.get_client(uid) and self.dxcluster.get_client(uid).is_connected()),
                # Merged across every connected login (see ClusterManager.
                # get_merged_history), not just this user's own - matches the
                # live dx_spot broadcast, which is now global too.
                "history":   self.dxcluster.get_merged_history() if self.dxcluster else [],
            }

        if p == "/api/dxcluster/config" and method == "POST":
            u_obj = self.find_user_by_id(uid)
            if not u_obj: return 404, {"error": "Brak konta"}
            host = str(body.get("host", "")).strip()
            try:
                port = int(body.get("port", 7300))
            except (TypeError, ValueError):
                port = 7300
            login = str(body.get("login", "")).strip()
            password = body.get("password", None)
            auto_connect = bool(body.get("auto_connect", False))
            existing = u_obj.get("dxcluster", {})
            # Keep the old (already-encrypted) password if a new one wasn't
            # given (null = no change); a new password is encrypted before saving.
            if password is None:
                password = existing.get("password", "")
            else:
                password = encrypt_secret(password)
            u_obj["dxcluster"] = {
                "host": host,
                "port": port,
                "login": login,
                "password": password,
                "auto_connect": auto_connect,
            }
            save_json(USR_F, self.users)
            return 200, {"ok": True}

        if p == "/api/dxcluster/connect" and method == "POST":
            if not self.dxcluster:
                return 503, {"error": "DX Cluster niedostepny"}
            u_obj = self.find_user_by_id(uid)
            if not u_obj: return 404, {"error": "Brak konta"}
            cfg = u_obj.get("dxcluster", {})
            if not cfg.get("host") or not cfg.get("login"):
                return 400, {"error": "Skonfiguruj adres serwera i login"}
            asyncio.ensure_future(self.dxcluster.connect_user(
                uid, cfg["host"], int(cfg.get("port", 7300)),
                cfg["login"], decrypt_secret(cfg.get("password", ""))
            ))
            return 200, {"ok": True}

        if p == "/api/dxcluster/disconnect" and method == "POST":
            if not self.dxcluster:
                return 200, {"ok": True}
            asyncio.ensure_future(self.dxcluster.disconnect_user(uid))
            return 200, {"ok": True}

        if p == "/api/dxcluster/command" and method == "POST":
            if not self.dxcluster:
                return 503, {"error": "DX Cluster niedostepny"}
            cmd = str(body.get("cmd", "")).strip()
            if not cmd: return 400, {"error": "Brak komendy"}
            ok = await self.dxcluster.send_command(uid, cmd)
            return 200 if ok else 503, {"ok": ok}

        if p == "/api/dxcluster/spot" and method == "POST":
            # Send a spot to the DX cluster.
            # Command: DX <freq_khz> <call> <comment>
            # The cluster signs the spot with the user's own login
            # (per-user connection), so the spot goes out under the
            # callsign of whoever sent it.
            if not self.dxcluster:
                return 503, {"ok": False, "error": "DX Cluster niedostępny"}

            call    = str(body.get("call", "")).strip().upper()
            freq_hz = body.get("freq_hz", 0)
            comment = str(body.get("comment", "")).strip()

            # ── Validation (a spot goes out to the WHOLE WORLD - don't send junk) ────
            if not call or not re.match(r'^[A-Z0-9/]{3,16}$', call):
                return 400, {"ok": False,
                             "error": "Nieprawidłowy znak (litery, cyfry, /)"}
            try:
                freq_hz = int(float(freq_hz))
            except (ValueError, TypeError):
                return 400, {"ok": False, "error": "Nieprawidłowa częstotliwość"}
            # Reasonable range: 1.8 MHz - 1300 MHz
            if not (1_800_000 <= freq_hz <= 1_300_000_000):
                return 400, {"ok": False,
                             "error": "Częstotliwość poza zakresem (1.8 MHz – 1.3 GHz)"}
            # Comment: max 30 characters (most clusters' limit), no control
            # characters that could break the telnet protocol
            comment = re.sub(r'[\r\n\t]', ' ', comment)[:30].strip()

            # The cluster expects the frequency in kHz (e.g. 14074.0 for 14.074 MHz).
            # Given with one decimal digit - that's the convention.
            freq_khz = freq_hz / 1000.0
            khz_str = f"{freq_khz:.1f}".rstrip("0").rstrip(".")

            cmd = f"DX {khz_str} {call}"
            if comment:
                cmd += f" {comment}"

            ok = await self.dxcluster.send_command(uid, cmd)
            if ok:
                u = self.find_user_by_id(uid) or {}
                print(f"[dx] spot sent by {u.get('callsign') or u.get('username')}: "
                      f"{cmd}", flush=True)
                return 200, {"ok": True, "sent": cmd}
            return 503, {"ok": False,
                         "error": "Brak połączenia z klastrem — połącz się najpierw"}

        if p == "/api/dxcluster/history" and method == "GET":
            if not self.dxcluster:
                return 200, {"ok": True, "history": []}
            return 200, {"ok": True, "history": self.dxcluster.get_merged_history()}

        # ── Server status + diagnostics (admin) ─────────────────────────────
        if p == "/api/health" and method == "GET":
            # Lightweight status for the Settings tab ("System status"
            # panel). Public - this is just basic server health, no
            # sensitive data. Fields match what settings.js's loadStatus()
            # expects. (The 'node' field is kept for frontend compatibility
            # - a leftover from a Node.js template, we report the Python version.)
            import platform as _plat
            try:
                _clients = len(getattr(self.hub, "_clients", set()))
            except Exception:
                _clients = 0
            return 200, {
                "ok":        True,
                "uptime":    round(time.time() - self._server_start_time),
                "node":      f"Python {_plat.python_version()}",
                "platform":  _plat.system(),
                "hamlib":    (not bool(getattr(self.rig, "sim", True))),
                "audio":     bool(getattr(self.audio, "rx_active", False)),
                "listeners": _clients,
            }

        if p == "/api/status/perf" and method == "GET":
            # Detailed performance diagnostics - CPU, threads, loops, clients.
            # Helps assess whether the server keeps up with many users.
            if role != "admin":
                return 403, {"error": "Tylko admin"}
            import threading as _th
            import platform as _plat

            out = {
                "ok": True,
                "uptime_s": round(time.time() - self._server_start_time, 1),
                "python": _plat.python_version(),
                "platform": _plat.system(),
            }

            # ── Event loop (asyncio) ──────────────────────────────────────────
            try:
                _loop = asyncio.get_running_loop()
                _tasks = [t for t in asyncio.all_tasks(_loop) if not t.done()]
                out["event_loop"] = {
                    "backend": _JSON_BACKEND,  # orjson / stdlib
                    "impl": type(_loop).__name__,  # uvloop/winloop = faster
                    "active_tasks": len(_tasks),
                    # Names of the background loops (for diagnosing what's running)
                    "task_names": sorted({
                        (t.get_coro().__qualname__.split('.')[-1]
                         if hasattr(t, 'get_coro') and t.get_coro() else '?')
                        for t in _tasks
                    })[:20],
                }
            except Exception as e:
                out["event_loop"] = {"error": str(e)}

            # ── Python threads ─────────────────────────────────────────────────
            try:
                threads = _th.enumerate()
                out["threads"] = {
                    "count": len(threads),
                    "names": sorted(t.name for t in threads)[:20],
                }
            except Exception as e:
                out["threads"] = {"error": str(e)}

            # ── CPU / RAM / processes (psutil) ──────────────────────────────────
            # psutil on Windows blocks even with interval=None: cpu_times /
            # process_iter read per-process info from the OS synchronously
            # (looplag stack: cpu_percent -> _proc_info, and process_iter over
            # every system process). Since this endpoint is admin-only and polled
            # on a timer, run the entire psutil gather in a thread so it never
            # freezes the event loop (which was causing the audio hitches).
            def _gather_psutil():
                _r = {}
                try:
                    import psutil as _ps
                    _proc = _ps.Process()
                    with _proc.oneshot():
                        _cpu_proc = _proc.cpu_percent(interval=None)
                        _mem = _proc.memory_info()
                        _nthreads = _proc.num_threads()
                    _r["cpu"] = {
                        "cores_physical": _ps.cpu_count(logical=False),
                        "cores_logical": _ps.cpu_count(logical=True),
                        "system_percent": _ps.cpu_percent(interval=None),
                        "per_core_percent": _ps.cpu_percent(interval=None, percpu=True),
                        "python_process_percent": _cpu_proc,
                        "python_threads": _nthreads,
                    }
                    _vm = _ps.virtual_memory()
                    _r["memory"] = {
                        "system_percent": _vm.percent,
                        "system_total_mb": round(_vm.total / 1048576),
                        "python_rss_mb": round(_mem.rss / 1048576, 1),
                    }
                    _rust = None
                    for pr in _ps.process_iter(["name", "cpu_percent", "memory_info"]):
                        try:
                            if (pr.info["name"] or "").lower().startswith("ham_audio"):
                                _rust = {
                                    "pid": pr.pid,
                                    "cpu_percent": pr.cpu_percent(interval=None),
                                    "rss_mb": round(pr.info["memory_info"].rss / 1048576, 1),
                                }
                                break
                        except Exception:
                            continue
                    _r["rust_audio_process"] = _rust or {"running": False}
                except ImportError:
                    _r["cpu"] = {"error": "psutil niedostepny"}
                return _r
            try:
                out.update(await asyncio.to_thread(_gather_psutil))
            except Exception as _pe:
                out["cpu"] = {"error": str(_pe)}
            # ── WS clients + channel subscriptions ──────────────────────────────
            try:
                _clients = getattr(self.hub, "_clients", set())
                _subs = getattr(self.hub, "_subs", {})
                # Count how many clients subscribe to each channel
                _chan_count = {}
                for _ws, _chans in _subs.items():
                    for ch in (_chans or []):
                        _chan_count[ch] = _chan_count.get(ch, 0) + 1
                out["websocket"] = {
                    "clients": len(_clients),
                    "online_users": len(getattr(self, "online_users", {})),
                    "channel_subscribers": _chan_count,
                }
            except Exception as e:
                out["websocket"] = {"error": str(e)}

            # ── Hot-path state (what's loading the CPU) ────────────────────────────────
            out["workload"] = {
                "ft8_rx_enabled": bool(getattr(self, "_ft8_rx_enabled", False)),
                "ft8_decode_mode": getattr(self, "_ft8_decode_mode", None),
                "audio_rx_active": bool(getattr(self.audio, "rx_active", False)),
                "rust_audio_connected": bool(getattr(self, "rust_audio", None)),
                "rig_sim": bool(getattr(self.rig, "sim", True)),
                "ptt": bool(getattr(self.rig, "ptt", False)),
                "cq_calling": bool(getattr(self, "_cq_calling", False)),
                "radio_lock_held": self.radio_lock.get("user_id") is not None,
                "com_bridge_clients": len(getattr(
                    getattr(self, "com_bridge_ws", None), "_clients", {}) or {}),
                "rotators": len(getattr(self, "rotators", [])),
                "relay_connected": bool(getattr(self, "relay", None)
                                          and self.relay.is_connected()),
            }
            return 200, out

        if p == "/api/status" and method == "GET":
            if role != "admin":
                return 403, {"error": "Tylko admin"}
            import platform as _plat
            uptime_s = time.time() - self._server_start_time
            # CI-V / rig
            is_civ = isinstance(self.rig, CivRig)
            # Active radio from the rigs[] list (model/port/speed live
            # here, not in the flat cfg). The first entry = active radio.
            _active_rig = (self.cfg.get("rigs") or [{}])[0]
            rig_connected = False
            rig_sim = True
            try:
                rig_sim = bool(getattr(self.rig, "sim", True))
                rig_connected = is_civ and not rig_sim and getattr(self.rig, "_ser", None) is not None
            except Exception:
                pass
            # Audio backend
            audio_backend = "rust" if self.rust_audio else ("ffmpeg" if getattr(self.audio, "_ffmpeg", None) else "python")
            # CPU/RAM via psutil (if available)
            cpu_pct = None
            ram_pct = None
            ram_used_mb = None
            try:
                import psutil as _ps
                cpu_pct = _ps.cpu_percent(interval=None)   # non-blocking (see above)
                vm = _ps.virtual_memory()
                ram_pct = vm.percent
                ram_used_mb = round(vm.used / (1024*1024))
            except Exception:
                pass
            return 200, {
                "ok": True,
                "uptime_s": round(uptime_s),
                "version": SERVER_VERSION,
                # Update notice — only surfaced to admins (operators can't act on
                # it). None unless a newer release was found on GitHub.
                "update": (getattr(self, "_update_info", None)
                           if role == "admin" else None),
                "python": _plat.python_version(),
                "platform": _plat.system(),
                "online_count": len(self.online_users),
                "rig": {
                    "backend": "civ" if is_civ else "hamlib",
                    "connected": rig_connected,
                    "sim": rig_sim,
                    # Model/port live in cfg["rigs"][0] (the radio list),
                    # not in the flat cfg["model"]. Read from the active
                    # radio, falling back to the old fields and the value
                    # actually used by the driver (self.rig.port/speed).
                    "model": (_active_rig.get("model")
                              or self.cfg.get("model") or "?"),
                    "port": (getattr(self.rig, "port", None)
                             or _active_rig.get("port")
                             or self.cfg.get("civ_port")
                             or self.cfg.get("port") or "?"),
                    "speed": (getattr(self.rig, "speed", None)
                              or _active_rig.get("speed") or "?"),
                    "freq": getattr(self.rig, "freq", 0),
                },
                "audio": {
                    "backend": audio_backend,
                    "rust": bool(self.rust_audio),
                },
                "dxcluster": {
                    "available": bool(self.dxcluster),
                },
                "relay": {
                    "available": _RELAY_OK,
                    "connected": bool(self.relay and self.relay.is_connected()),
                },
                "system": {
                    "cpu_pct": cpu_pct,
                    "ram_pct": ram_pct,
                    "ram_used_mb": ram_used_mb,
                },
            }

        # CI-V connection test — sends a test freq read
        if p == "/api/status/test_civ" and method == "POST":
            if role != "admin":
                return 403, {"error": "Tylko admin"}
            if not isinstance(self.rig, CivRig):
                return 200, {"ok": False, "message": "Radio nie jest w trybie CI-V (Hamlib/sim)"}
            try:
                freq = getattr(self.rig, "freq", 0)
                sim = getattr(self.rig, "sim", True)
                if sim:
                    return 200, {"ok": False, "message": "Radio w trybie symulacji — brak fizycznego CI-V"}
                return 200, {"ok": True, "message": f"CI-V odpowiada, freq={freq/1e6:.3f} MHz"}
            except Exception as e:
                return 200, {"ok": False, "message": f"Blad CI-V: {e}"}

        # ── Config backup / restore (admin) ────────────────────────────
        if p == "/api/backup" and method == "GET":
            if role != "admin":
                return 403, {"error": "Tylko admin"}
            # Return config.json + users.json as one downloadable JSON
            # (user passwords included — this is a backup, the admin has access)
            import datetime as _dt
            # 2026-11-14: the QSO log (all operators) is included too - it's
            # the one thing a club can't recreate by hand.
            self._audit.add("backup", user.get("username"), client_ip)
            try:
                _qso_rows = await asyncio.to_thread(qso_db.export_all_rows)
                _contests = await asyncio.to_thread(qso_db.contest_tables)
            except Exception as _e:
                # Never hand out a backup that silently lacks the log
                print(f"[backup] QSO log export error: {_e}", flush=True)
                return 500, {"error": f"Nie udalo sie odczytac logu QSO: {_e}"}
            return 200, {
                "ok": True,
                "backup_version": 2,
                "created": _dt.datetime.utcnow().isoformat() + "Z",
                "server_version": SERVER_VERSION,
                "config": self.cfg,
                "users": self.users,
                "qso_log": _qso_rows,
                "contests": _contests,
            }

        if p == "/api/restore" and method == "POST":
            if role != "admin":
                return 403, {"error": "Tylko admin"}
            data = body.get("backup", body)  # accept {backup:{...}} or directly
            if not isinstance(data, dict):
                return 400, {"error": "Nieprawidlowy format backupu"}
            if data.get("users") is not None and not (
                    isinstance(data["users"], list)
                    and all(isinstance(u, dict) and u.get("id") and u.get("username") for u in data["users"])
                    and any(u.get("role") == "admin" and u.get("active", True) for u in data["users"])):
                return 400, {"error": "Kopia nie zawiera aktywnego konta administratora - nic nie zmieniono"}
            try:
                await self._backup_before("restore")
            except BackupError as _e:
                return 500, {"error": f"Nic nie zmieniono - nie udalo sie zrobic kopii: {_e}"}
            restored = []
            if "config" in data and isinstance(data["config"], dict):
                self.cfg = data["config"]
                save_json(CFG_F, self.cfg)
                restored.append("config")
            if isinstance(data.get("users"), list):
                self.users = data["users"]
                save_json(USR_F, self.users)
                restored.append("users")
            if isinstance(data.get("contests"), dict):
                await asyncio.to_thread(qso_db.contest_restore, data["contests"])
            if isinstance(data.get("qso_log"), list) and data["qso_log"]:
                _ins, _dup, _bad = await self._merge_log(data["qso_log"])
                restored.append(f"log QSO (+{_ins} nowych, {_dup} juz bylo, {_bad} pominietych)")
            if not restored:
                return 400, {"error": "Backup nie zawiera config, users ani logu QSO"}
            self._audit.add("restore", user.get("username"), client_ip, ", ".join(restored))
            return 200, {"ok": True, "restored": restored,
                         "message": "Przywrocono. Zrestartuj serwer aby zastosowac wszystkie zmiany."}

        # ── Automatic backups (admin) - list / make now / restore the log ─
        if p == "/api/admin/backups" and method == "GET":
            if role != "admin": return 403, {"error": "Tylko admin"}
            return 200, {"dir": str(self._backup.dir), "error_text": self._backup.last_error,
                         "backups": await asyncio.to_thread(self._backup.list)}

        if p == "/api/admin/backups" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            try:
                if body.get("action") == "now":
                    res = await asyncio.to_thread(self._backup.snapshot, "manual")
                    self._audit.add("backup", user.get("username"), client_ip, res["name"])
                    return 200, {"ok": True, **res}
                if body.get("action") == "restore":
                    rows = await asyncio.to_thread(self._backup.read_log, body.get("name"))
                    contests = await asyncio.to_thread(self._backup.read_contests, body.get("name"))
                    await self._backup_before("restore")
                    await asyncio.to_thread(qso_db.contest_restore, contests)
                    _ins, _dup, _bad = await self._merge_log(rows)
                    self._audit.add("restore", user.get("username"), client_ip, f"{body.get('name')} +{_ins} QSO")
                    return 200, {"ok": True, "inserted": _ins, "duplicates": _dup, "skipped": _bad}
            except Exception as _e:
                return 500, {"error": str(_e)}
            return 400, {"error": "Nieznana akcja"}

        if p == "/api/auth/me" and method == "GET":
            u_obj = self.find_user_by_id(uid)
            return 200, {"ok": True, "user": {
                "id":          uid,
                "username":    user.get("username", ""),
                "role":        role,
                "callsign":    (u_obj or {}).get("callsign") or user.get("username", ""),
                "name":        (u_obj or {}).get("name", ""),
                "locator":     (u_obj or {}).get("locator") or LOCATOR,
                "email":       (u_obj or {}).get("email", ""),
                "active":      (u_obj or {}).get("active", True),
                "permissions": (u_obj or {}).get("permissions", {}),
            }}

        if p == "/api/radio/state" and method == "GET":
            return 200, {**self._radio_lock_state(), "online": self._online_users_state()}

        if p == "/api/radio/lock" and method == "POST":
            """Take over the radio (if free, or if you're an admin)."""
            # FIX (2026-09-03): a viewer could acquire radio_lock - nothing
            # here checked role at all. Beyond being semantically wrong
            # ("widz" = read-only), this let a viewer satisfy
            # _can_control_radio() and reach any WS handler that relies on
            # it without ALSO being in _CONTROL_TYPES's role-based
            # hard-block (ft8_tune, ft8_qsy) - see the fix in
            # _can_control_radio for the full story.
            if role == "viewer":
                return 403, {"error": "Widz nie moze przejac radia"}
            u_obj = self.find_user_by_id(uid)
            if not u_obj: return 403, {"error": "Brak konta"}
            if self.radio_lock["user_id"] and self.radio_lock["user_id"] != uid and role != "admin":
                holder = self.radio_lock["username"]
                return 409, {"error": f"Radio zajete przez {holder}. Popros o zwolnienie."}
            _prev = self.radio_lock["user_id"]
            if _prev and _prev != uid:
                # An admin takes it from somebody: nothing of theirs stays on air
                await self._stop_unattended_tx(_prev)
            self._lock_radio({"id": uid, "username": user.get("username",""),
                              "callsign": u_obj.get("callsign", user.get("username",""))})
            await self.hub.broadcast({**self._radio_lock_state(), "online": self._online_users_state()})
            return 200, {"ok": True}

        if p == "/api/radio/release" and method == "POST":
            """Release the radio (active operator or admin only)."""
            if self.radio_lock["user_id"] != uid and role != "admin":
                return 403, {"error": "Nie masz aktywnej blokady radia"}
            released_by = self.radio_lock["username"] or user.get("username", "")
            self._release_radio("oddane" if self._user_has_lock(uid) else f"admin {user.get('username')}")
            # Clear pending requests (same as force-release below) — once
            # the radio is free, everyone sees "TAKE TRX" directly anyway,
            # and stale requests would only leave the requester's "REQUEST
            # TRX" button permanently disabled (hasReq would never clear,
            # since _lock_radio() removes the entry ONLY for the user who
            # actually takes the radio, not for everyone who requested it).
            self.radio_requests.clear()
            await self.hub.broadcast({**self._radio_lock_state(), "online": self._online_users_state()})
            await self.hub.broadcast({"type": "toast",
                                      "message": f"✓ Radio zwolnione przez {released_by}"})
            return 200, {"ok": True}

        if p == "/api/radio/request" and method == "POST":
            """Send a radio request to the active operator."""
            # Same rule as /api/radio/lock: an observer can't hold the radio
            # (if it was free, this endpoint used to hand it over directly).
            if role == "viewer":
                return 403, {"error": "Widz nie moze przejac radia"}
            if self._user_has_lock(uid):
                return 400, {"error": "Juz masz radio"}
            if not self.radio_lock["user_id"]:
                # Radio free — take it immediately
                u_obj = self.find_user_by_id(uid) or {}
                self._lock_radio({"id": uid, "username": user.get("username",""),
                                  "callsign": u_obj.get("callsign", user.get("username",""))})
                await self.hub.broadcast({**self._radio_lock_state(), "online": self._online_users_state()})
                return 200, {"ok": True, "granted": True}
            u_obj = self.find_user_by_id(uid) or {}
            callsign = u_obj.get("callsign", user.get("username",""))
            self.radio_requests[uid] = {
                "username":     user.get("username",""),
                "callsign":     callsign,
                "requested_at": time.time(),
            }
            # Notify the active operator
            await self.hub.broadcast({
                "type":     "radio_request_received",
                "from_uid": uid,
                "from_cs":  callsign,
                "message":  f"{callsign} prosi o dostep do radia",
            })
            await self.hub.broadcast({**self._radio_lock_state(), "online": self._online_users_state()})
            return 200, {"ok": True, "granted": False, "message": "Prosba wyslana"}

        if p == "/api/radio/cancel-request" and method == "POST":
            """Withdraw a radio request."""
            self.radio_requests.pop(uid, None)
            await self.hub.broadcast({**self._radio_lock_state(), "online": self._online_users_state()})
            return 200, {"ok": True}

        if p == "/api/radio/reject-request" and method == "POST":
            """The active operator (or admin) rejects someone else's radio request.

            The frontend (the "REJECT" button in _showRequestToast,
            index.html) used to ONLY remove the toast locally and never
            call any API — the request stayed in self.radio_requests
            FOREVER (nothing removed it except taking/releasing the radio
            or an admin force-release), so the requester's "REQUEST TRX"
            button stayed permanently disabled (_renderOpPanel:
            hasReq==True -> disabled)."""
            target_uid = str(body.get("uid", ""))
            if not target_uid:
                return 400, {"error": "Brak uid"}
            if role != "admin" and not self._user_has_lock(uid):
                return 403, {"error": "Tylko aktywny operator lub admin moze odrzucic prosbe"}
            req = self.radio_requests.pop(target_uid, None)
            if req is None:
                return 200, {"ok": True}  # already stale (e.g. withdrawn in the meantime)
            u_obj = self.find_user_by_id(uid) or {}
            by_callsign = u_obj.get("callsign", user.get("username", ""))
            await self.hub.broadcast({**self._radio_lock_state(), "online": self._online_users_state()})
            await self.hub.broadcast({
                "type":   "radio_request_rejected",
                "to_uid": target_uid,
                "by":     by_callsign,
            })
            return 200, {"ok": True}

        if p == "/api/radio/force-release" and method == "POST":
            """Admin: force-release the radio."""
            if role != "admin": return 403, {"error": "Tylko admin"}
            holder = self.radio_lock["username"] or "?"
            self._release_radio(f"admin {user.get('username')} wymusil")
            self.radio_requests.clear()
            await self.hub.broadcast({**self._radio_lock_state(), "online": self._online_users_state()})
            await self.hub.broadcast({"type": "toast",
                                      "message": f"Admin wymusil zwolnienie radia (bylo: {holder})"})
            return 200, {"ok": True}

        if p == "/api/radio/timeout" and method == "POST":
            """Admin: change the idle timeout."""
            if role != "admin": return 403, {"error": "Tylko admin"}
            minutes = int(body.get("minutes", 20))
            if not 1 <= minutes <= 480: return 400, {"error": "Zakres: 1-480 min"}
            self.radio_lock["timeout_min"] = minutes
            self.cfg["radio_lock_timeout"] = minutes
            save_json(CFG_F, self.cfg)
            await self.hub.broadcast({**self._radio_lock_state(), "online": self._online_users_state()})
            return 200, {"ok": True}

        # ── SMTP config (admin) ───────────────────────────────────────────────
        if p == "/api/smtp/config" and method == "GET":
            if role != "admin": return 403, {"error": "Tylko admin"}
            smtp = self.cfg.get("smtp", {})
            # Don't send the SMTP password to the frontend — just **** if it's set
            return 200, {"host": smtp.get("host",""), "port": smtp.get("port", 587),
                         "user": smtp.get("user",""), "from": smtp.get("from",""),
                         "use_tls": smtp.get("use_tls", True),
                         "has_password": bool(smtp.get("password"))}

        if p == "/api/smtp/config" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            smtp = self.cfg.setdefault("smtp", {})
            smtp.update({
                "host":    body.get("host", smtp.get("host","")),
                "port":    int(body.get("port", smtp.get("port", 587))),
                "user":    body.get("user", smtp.get("user","")),
                "from":    body.get("from", smtp.get("from","")),
                "use_tls": bool(body.get("use_tls", smtp.get("use_tls", True))),
            })
            if body.get("password"):  # Only overwrite the password if a new one was given
                smtp["password"] = encrypt_secret(body["password"])
            save_json(CFG_F, self.cfg)
            return 200, {"ok": True}

        if p == "/api/smtp/test" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            u_obj    = self.find_user_by_id(uid) or {}
            to_email = body.get("email") or u_obj.get("email", "")
            if not to_email:
                return 400, {"error": "Podaj adres email docelowy w polu 'EMAIL TESTOWY — WYŚLIJ NA'"}
            base_url = body.get("base_url", f"http://localhost:{PORT}")
            ok, err  = await self._send_reset_email(to_email, "test", "TEST_TOKEN_XXXX", base_url, self._lang(body))
            if ok:
                return 200, {"ok": True,  "message": f"✓ Email testowy wysłany do {to_email}"}
            return     200, {"ok": False, "message": f"✗ Błąd: {err}"}
            return 200, {"user": udata, "ok": True}

        if p == "/api/clublog/config" and method == "GET":
            u_obj = self.find_user_by_id(uid) or {}
            cb = u_obj.get("clublog", {}) or {}
            return 200, {"email": cb.get("email", ""), "callsign": cb.get("callsign", ""),
                         "has_password": bool(cb.get("password")),
                         "api_key_set": bool(self.cfg.get("clublogApiKey")),
                         "last": self._clublog_last.get(uid)}

        if p == "/api/clublog/config" and method == "POST":
            u_obj = self.find_user_by_id(uid)
            if not u_obj: return 404, {"error": "Brak konta"}
            cb = dict(u_obj.get("clublog", {}) or {})
            if "email" in body: cb["email"] = str(body.get("email") or "").strip()[:120]
            if "callsign" in body: cb["callsign"] = str(body.get("callsign") or "").strip().upper()[:20]
            if body.get("password"): cb["password"] = encrypt_secret(str(body["password"]))
            if body.get("clear_password"): cb.pop("password", None)
            u_obj["clublog"] = cb
            if "api_key" in body and role == "admin":
                _k = str(body.get("api_key") or "").strip()
                self.cfg["clublogApiKey"] = encrypt_secret(_k) if _k else ""
                save_json(CFG_F, self.cfg)
            save_json(USR_F, self.users)
            for _u in (self.users if "api_key" in body and role == "admin" else [u_obj]):
                qso_db.upload_release(_u["id"], "clublog")
            return 200, {"ok": True}

        if p == "/api/voicekeyer" and method == "GET":
            _out = []
            for _s in range(1, self._VK_SLOTS + 1):
                _p = self._vk_path(uid, _s)
                _secs = 0.0
                if _p.exists():
                    try:
                        _secs = round(self._vk_read_wav(_p.read_bytes())[1], 1)
                    except Exception:
                        _secs = 0.0
                _out.append({"slot": _s, "secs": _secs})
            return 200, {"slots": _out, "max_s": self._VK_MAX_S}

        _vkm = re.match(r"^/api/voicekeyer/(\d)$", p)
        if _vkm:
            _s = int(_vkm.group(1))
            if not (1 <= _s <= self._VK_SLOTS):
                return 404, {"error": "Zly numer"}
            _p = self._vk_path(uid, _s)
            if method == "POST":
                if role == "viewer" or not self._has_perm(uid, role, "ptt"):
                    return 403, {"error": "Brak uprawnien"}
                if not isinstance(body, (bytes, bytearray)) or not body:
                    return 400, {"error": "Brak nagrania"}
                try:
                    _pcm, _secs = self._vk_read_wav(bytes(body))
                except Exception as _e:
                    return 400, {"error": f"Zly plik: {_e}"}
                if _secs > self._VK_MAX_S + 0.5:
                    return 400, {"error": f"Nagranie za dlugie (max {self._VK_MAX_S} s)"}
                _p.parent.mkdir(parents=True, exist_ok=True)
                _p.write_bytes(bytes(body))
                return 200, {"ok": True, "secs": round(_secs, 1)}
            if method == "GET":
                if not _p.exists():
                    return 404, {"error": "Brak nagrania"}
                return "export", {"body": _p.read_bytes(), "content_type": "audio/wav",
                                  "filename": f"wywolanie_F{_s}.wav"}
            if method == "DELETE":
                if _p.exists():
                    _p.unlink()
                return 200, {"ok": True}

        if p == "/api/admin/alerts" and method == "GET":
            if role != "admin": return 403, {"error": "Tylko admin"}
            _to = [u.get("email") for u in self.users
                   if u.get("role") == "admin" and u.get("active", True) and u.get("email")]
            return 200, {"enabled": bool(self.cfg.get("alertEmail")), "recipients": _to,
                         "smtp": bool(self.cfg.get("smtp", {}).get("host"))}

        if p == "/api/admin/alerts" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            if "enabled" in body:
                self.cfg["alertEmail"] = bool(body["enabled"])
                save_json(CFG_F, self.cfg)
            if body.get("test"):
                _res = await self._admin_alert("test", f"Test alarmów HAMCTRL (wysłał {user.get('username')})",
                                               f"HAMCTRL alert test (sent by {user.get('username')})", force=True)
                if not _res:
                    return 400, {"error": "Brak adresow: zaden aktywny admin nie ma wpisanego e-maila"}
                _bad = [a for a, ok, _e in _res if not ok]
                if _bad:
                    return 500, {"error": "Nie udalo sie wyslac do: " + ", ".join(_bad)}
                return 200, {"ok": True, "sent": [a for a, ok, _e in _res]}
            return 200, {"ok": True, "enabled": bool(self.cfg.get("alertEmail"))}

        if p == "/api/admin/audit" and method == "GET":
            if role != "admin": return 403, {"error": "Tylko admin"}
            try:
                _n = max(10, min(int((query.get("n") or ["300"])[0]), 2000))
            except (TypeError, ValueError):
                _n = 300
            return 200, {"entries": await asyncio.to_thread(self._audit.tail, _n)}

        if p == "/api/pskreporter/config" and method == "GET":
            if role != "admin": return 403, {"error": "Tylko admin"}
            _en, _call, _grid, _sw = self._psk_cfg()
            _lu = self._psk.last_upload
            return 200, {"enabled": _en, "call": _call, "grid": _grid,
                         "last": ({"epoch": _lu[0], "spots": _lu[1], "error": _lu[2]} if _lu else None)}

        if p == "/api/pskreporter/config" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            self.cfg["pskReporter"] = bool(body.get("enabled", False))
            save_json(CFG_F, self.cfg)
            print(f"[pskreporter] {'ENABLED' if self.cfg['pskReporter'] else 'disabled'}", flush=True)
            return 200, {"ok": True, "enabled": self.cfg["pskReporter"]}

        if p == "/api/update/config" and method == "GET":
            if role != "admin": return 403, {"error": "Tylko admin"}
            return 200, {
                "enabled": self.cfg.get("updateCheck", True),
                "email": self.cfg.get("updateEmail", False),
                "current": SERVER_VERSION,
                "repo_configured": bool(GITHUB_REPO),
                "update": getattr(self, "_update_info", None),
                "email_diag": getattr(self, "_update_email_diag", None),
            }

        if p == "/api/update/config" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            if "enabled" in body:
                self.cfg["updateCheck"] = bool(body["enabled"])
            if "email" in body:
                self.cfg["updateEmail"] = bool(body["email"])
            save_json(CFG_F, self.cfg)
            return 200, {"ok": True,
                         "enabled": self.cfg.get("updateCheck", True),
                         "email": self.cfg.get("updateEmail", False)}

        if p == "/api/update/check" and method == "POST":
            # Manual "check now" - the automatic check only ever runs once,
            # 8s after server startup (_do_update_check), so without this an
            # admin would have to restart the whole server just to see
            # whether a newer release showed up since then.
            if role != "admin": return 403, {"error": "Tylko admin"}
            if not GITHUB_REPO:
                return 200, {"ok": False, "error": "GITHUB_REPO nie skonfigurowany"}
            await self._run_update_check()
            return 200, {"ok": True, "current": SERVER_VERSION,
                         "update": getattr(self, "_update_info", None),
                         "email_diag": getattr(self, "_update_email_diag", None)}

        if p == "/api/config" and method == "GET":
            return 200, {"callsign": CALLSIGN, "locator": LOCATOR, "port": PORT,
                         "rigs": self.cfg.get("rigs", []),
                         "rotators": self.cfg.get("rotators", []),
                         "cwMacros": self.cfg.get("cwMacros", DEFAULT_MACROS),
                         "models": self._radio_models(),
                         "modes":  ["USB","LSB","AM","FM","CW","RTTY","PKTUSB","PKTLSB"],
                         "enabledBands": self.cfg.get("enabledBands", []),
                         "enabledModes": self.cfg.get("enabledModes", [])}

        if p == "/api/config/bands" and method == "GET":
            # Bands come from the connected radio's PROFILE, not a shared
            # list. This way an IC-9700 shows only 2m/70cm/23cm (no HF),
            # while an IC-7300 shows HF+6m+4m (no 2m). The admin picks the
            # profile via the radio model; when there's no profile,
            # get_civ_profile gives a safe fallback.
            try:
                from rigs import get_civ_profile
                _model = str(self.cfg.get("model") or self.cfg.get("rig_model") or "3073")
                _profile = get_civ_profile(_model)
                _pbands = _profile.get("bands", {})
            except Exception:
                _pbands = {}
            if _pbands:
                # profile format: name -> (min, max, def); the UI wants a min/max/def dict
                all_bands = {name: {'min': lo, 'max': hi, 'def': df}
                             for name, (lo, hi, df) in _pbands.items()}
            else:
                # Fallback (in case the profile has no bands) — the full list as before
                all_bands = {
                    '160m': {'min':1810000,  'max':2000000,  'def':1850000},
                    '80m':  {'min':3500000,  'max':3800000,  'def':3650000},
                    '60m':  {'min':5351500,  'max':5366500,  'def':5357000},
                    '40m':  {'min':7000000,  'max':7200000,  'def':7100000},
                    '30m':  {'min':10100000, 'max':10150000, 'def':10125000},
                    '20m':  {'min':14000000, 'max':14350000, 'def':14200000},
                    '17m':  {'min':18068000, 'max':18168000, 'def':18100000},
                    '15m':  {'min':21000000, 'max':21450000, 'def':21200000},
                    '12m':  {'min':24890000, 'max':24990000, 'def':24930000},
                    '10m':  {'min':28000000, 'max':29700000, 'def':28400000},
                    '6m':   {'min':50000000, 'max':52000000, 'def':50150000},
                    '4m':   {'min':70000000, 'max':70500000, 'def':70150000},
                    '2m':   {'min':144000000,'max':146000000,'def':144300000},
                    '70cm': {'min':430000000,'max':440000000,'def':432100000},
                }
            enabled = self.cfg.get("enabledBands", list(all_bands.keys()))
            # filter out bands outside the profile (in case the config remembers older ones)
            enabled = [b for b in enabled if b in all_bands]
            return 200, {"allBands": all_bands, "enabledBands": enabled}

        if p == "/api/config/station" and method == "GET":
            # STATION locator — where the antenna is physically located.
            # Used to compute the rotor azimuth toward a correspondent (the
            # same for every user, since there's only one antenna). Defaults
            # from .env STATION_LOCATOR.
            return 200, {
                "stationLocator": (self.cfg.get("stationLocator")
                                   or LOCATOR or "").strip().upper(),
                "callsign": CALLSIGN,
            }

        if p == "/api/config/station" and method == "POST":
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            _loc = str(body.get("stationLocator", "")).strip().upper()
            if _loc and not re.match(r"^[A-R]{2}\d{2}([A-X]{2})?$", _loc):
                return 400, {"error": "Zly format lokatora (np. JO72 lub JO72AB)"}
            self.cfg["stationLocator"] = _loc
            save_json(CFG_F, self.cfg)
            await self.hub.broadcast({"type": "init_patch",
                                       "stationLocator": _loc})
            print(f"[config] Station locator set: {_loc}", flush=True)
            return 200, {"ok": True, "stationLocator": _loc}

        if p == "/api/config/bands" and method == "POST":
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            self.cfg["enabledBands"] = body.get("enabledBands", [])
            save_json(CFG_F, self.cfg)
            # Broadcast to clients so they refresh the band grid
            await self.hub.broadcast({
                "type": "config_update",
                "enabledBands": self.cfg["enabledBands"],
            })
            return 200, {"ok": True}

        if p == "/api/config/modes" and method == "GET":
            all_modes = ["USB","LSB","AM","FM","CW","CW-R","RTTY","RTTY-R",
                         "USB-D","LSB-D","PSK","PSK-R","PKTUSB","PKTLSB",
                         "WFM","DV"]
            _has_key = "enabledModes" in self.cfg
            enabled = self.cfg.get("enabledModes", ["USB","LSB","AM","FM","CW","RTTY","PKTUSB","PKTLSB"])
            # Modes with filters — the admin can assign a preferred filter
            mode_filters = self.cfg.get("modeFilters", {})
            _modes_log_line(f"GET /api/config/modes uid={uid} role={role} "
                             f"cfg_id={id(self.cfg)} has_key={_has_key} "
                             f"returned_enabledModes={enabled}")
            return 200, {"allModes": all_modes, "enabledModes": enabled, "modeFilters": mode_filters}

        if p == "/api/config/modes" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            if "enabledModes" in body:
                self.cfg["enabledModes"] = body["enabledModes"]
            if "modeFilters" in body:
                self.cfg["modeFilters"] = body["modeFilters"]
            save_json(CFG_F, self.cfg)
            _modes_log_line(f"POST /api/config/modes uid={uid} cfg_id={id(self.cfg)} "
                             f"saved_enabledModes={self.cfg.get('enabledModes')}")
            await self.hub.broadcast({
                "type": "config_update",
                "enabledModes": self.cfg.get("enabledModes", []),
                "modeFilters":  self.cfg.get("modeFilters", {}),
            })
            return 200, {"ok": True}

        if p == "/api/hamlib/status" and method == "GET":
            mgr = getattr(self, 'hamlib', None)
            if mgr:
                return 200, {"servers": mgr.status()}
            # Fallback — return the config without state (the server hasn't started yet)
            cfg_servers = self.cfg.get('hamlibServers', [
                {"port":4532,"enabled":True, "label":"Radio 1 — główne (WSJT-X)"},
                {"port":4533,"enabled":False,"label":"Radio 2 — log/skimmer"},
                {"port":4534,"enabled":False,"label":"Radio 3 — zapasowy"},
            ])
            return 200, {"servers": [
                {**s, "slot":i, "running":False, "clients":0}
                for i, s in enumerate(cfg_servers)
            ]}

        if p == "/api/hamlib/config" and method == "POST":
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            servers = body.get("servers", [])
            # Validate ports
            ports = [s.get("port", 4532+i) for i,s in enumerate(servers)]
            if len(set(ports)) != len(ports):
                return 400, {"error": "Porty muszą być unikalne"}
            for port in ports:
                if not (1024 <= port <= 65535):
                    return 400, {"error": f"Port {port} poza zakresem 1024-65535"}
            self.cfg["hamlibServers"] = servers
            save_json(CFG_F, self.cfg)
            # Restart if the manager is active
            mgr = getattr(self, 'hamlib', None)
            if mgr:
                try:
                    await mgr.restart()
                    return 200, {"ok": True, "message": "✓ Konfiguracja zapisana i serwery zrestartowane"}
                except Exception as e:
                    return 200, {"ok": True, "message": f"✓ Zapisano — restart wymagany ({e})"}
            return 200, {"ok": True, "message": "✓ Konfiguracja zapisana — zrestartuj serwer aby zastosować"}

        m = re.match(r"^/api/config/rig/(\d+)$", p)
        if m and method == "POST":
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            rid = m.group(1)
            if not self.cfg.get("rigs"):
                self.cfg["rigs"] = []
            rigs = self.cfg["rigs"]
            existing = next((r for r in rigs if str(r.get("id")) == str(rid)), None)
            if existing:
                existing.update(body)
            else:
                rigs.append({**body, "id": rid})
            # Sync audio devices from the rig into the global audio config
            if "audio" not in self.cfg:
                self.cfg["audio"] = {}
            if body.get("audioRx") is not None:
                self.cfg["audio"]["rxDevice"] = body["audioRx"]
            if body.get("audioTx") is not None:
                self.cfg["audio"]["txDevice"] = body["audioTx"]
            save_json(CFG_F, self.cfg)
            return 200, {"ok": True}

        if p == "/api/rig/status" and method == "GET":
            return 200, {"freq": self.rig.freq, "mode": self.rig.mode,
                         "bandwidth": self.rig.bw, "ptt": self.rig.ptt,
                         "split": self.rig.split, "freqB": self.rig.freq_b,
                         "smeter": self.rig.s_meter,
                         "connected": self.rig.connected, "sim": self.rig.sim}

        if p == "/api/rig/connect" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            # Pick the backend by model: any model with a civ_profiles.py
            # entry (CIV_NATIVE_MODELS - scope-capable OR an older Icom like
            # the IC-746 with just a verified command set) -> direct CI-V
            # (CivRig), everything else -> rigctld (RigCAT). Swaps app.rig
            # on the fly if needed.
            sel_model = str((body or {}).get("model") or "").strip()
            want_civ  = sel_model in CIV_NATIVE_MODELS
            is_civ    = isinstance(self.rig, CivRig)
            if want_civ != is_civ and sel_model:
                try: self.rig.close()
                except Exception as _ce: print(f"[rig] closing the old backend: {_ce}")
                # Give Windows a moment to actually release the serial port
                # (terminating the rigctld process isn't instant)
                await asyncio.sleep(0.5)
                self.rig = CivRig(self.cfg, self._rig_bcast, log=print) if want_civ else RigCAT()
                print(f"[rig] backend -> {'direct CI-V' if want_civ else 'rigctld'} (model {sel_model})")
                # IMPORTANT: ComBridgeWs held a reference to the OLD CivRig.
                # After creating the new one, the listener has to be
                # rewired, otherwise COM Bridge clients (CW Skimmer/HRD)
                # get no radio responses.
                if hasattr(self, 'com_bridge_ws') and self.com_bridge_ws:
                    new_civ = self.rig if isinstance(self.rig, CivRig) else None
                    self.com_bridge_ws.attach_civ_rig(new_civ)
                    print(f"[rig] com_bridge_ws rewired to new CivRig={new_civ is not None}")
            # Use values from the form (model/port/speed/civ) if given
            ok = await self.rig.connect(self.cfg, override=body or None)

            # Save the connection parameters to config.json — so after a
            # server restart, App.__init__ picks the right backend
            # (CivRig/RigCAT) and connect() connects to the same radio/port at startup.
            if body:
                rig_id = str(body.get("rigId") or body.get("id") or "1")
                if not self.cfg.get("rigs"):
                    self.cfg["rigs"] = []
                rigs = self.cfg["rigs"]
                existing = next((r for r in rigs if str(r.get("id")) == rig_id), None)
                persist_keys = {"model", "port", "speed", "civ", "civAddr", "name"}
                persist = {k: v for k, v in body.items() if k in persist_keys and v}
                if existing:
                    existing.update(persist)
                else:
                    rigs.append({"id": rig_id, **persist})
                save_json(CFG_F, self.cfg)
                print(f"[rig] saved config for rig={rig_id}: {persist}")

            # The panel adapts to the connected radio (filter slots vs widths,
            # scope, autotune) - see _rig_ui_state.
            try:
                await self.hub.broadcast(self._rig_ui_state())
            except Exception:
                pass
            # After connecting, broadcast the full radio state so the panel
            # immediately shows the current freq/mode/S-meter (rig_poll only sends deltas).
            try:
                if ok:
                    self.rig.s_meter = await self.rig.get_smeter()
                await self.hub.broadcast({
                    "type": "telemetry",
                    "freq": self.rig.freq, "freqB": self.rig.freq_b,
                    "mode": self.rig.mode, "bandwidth": self.rig.bw,
                    "filterNum": self.rig.filter_num,
                    "preamp": self.rig.preamp, "attenuator": self.rig.attenuator,
                "tuner": self.rig.tuner,
                    "tuner": self.rig.tuner,
                    "sMeter": self.rig.s_meter, "ptt": self.rig.ptt,
                    "split": self.rig.split,
                    "connected": self.rig.connected, "sim": self.rig.sim,
                })
            except Exception as _be:
                print(f"[rig] broadcast after connect: {_be}")
            await self._refresh_caps_cache()
            return 200, {"ok": ok, "sim": self.rig.sim,
                         "message": self.rig.last_msg,
                         "error": self.rig.last_err,
                         "rigctldPath": self.rig.rigctld_path,
                         "rigctldFound": self.rig.rigctld_found,
                         "freq": self.rig.freq, "mode": self.rig.mode,
                         "bandwidth": self.rig.bw}

        # ── Radio features panel (capabilities + admin whitelist) ──────────────
        if p == "/api/rig/features" and method == "GET":
            # FIX, REVISED same day: the first version of this fix
            # made ONLY role=="admin" ever get the admin-shaped response
            # (every detected dynamic action/slider, including DISABLED
            # ones, each tagged with its enabled state - meant for the
            # config table). That broke a real, intended feature: the user
            # confirmed "settings" is a DELIBERATE admin-delegated grant -
            # an operator with it is meant to fully use KONFIGURACJA
            # (including FUNKCJE RADIA), same as an admin would, not a
            # narrower "can see their own audio device" permission.
            #
            # The actual bug was narrower: radiofunctions.js's regular
            # RADIO-tab panel (the LIVE control surface) and admin.js's
            # KONFIGURACJA->FUNKCJE RADIA config table both call this same
            # endpoint, and the response shape alone tells the frontend
            # which one it's rendering into - so whichever shape a
            # settings-holder received leaked into BOTH places at once.
            # Fixed by making the caller's INTENT explicit instead:
            # admin.js's config-page fetch now passes ?view=admin (see
            # loadRigFeatures() in admin.js) - only THAT gets the full
            # shape for a settings-holding non-admin. radiofunctions.js's
            # plain fetch (no param) never does, so the live RADIO-tab
            # panel is now always the filtered view unless the caller is
            # a real admin (who reasonably sees/can-toggle everything
            # everywhere anyway, same as before this whole investigation).
            view_param = query.get("view", "")
            if isinstance(view_param, list):
                view_param = view_param[0] if view_param else ""
            wants_admin_view = (view_param == "admin")
            _admin_view = "admin" if (role == "admin" or
                                       (wants_admin_view and self._has_perm(uid, role, "settings"))) else role
            return 200, await self._get_rig_features(_admin_view)

        if p == "/api/rig/features" and method == "POST":
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            return 200, await self._set_rig_features(body or {})

        # ── Advanced radio settings — modulation input, AGC mode, VOX
        # fine-tuning, NB depth/width, TX delay (see rigs/civ_profiles.py's
        # _IC7300_ADV for the full list). Most entries are "settings"-only
        # (admin/delegated-admin, infrastructure-level - a deliberate
        # 2026-10-15 decision, see the long comment on /api/rig/features GET
        # above). A spec entry can opt into gating by the per-rig FEATURES
        # whitelist instead via "feature" (see AGC_MODE in civ_profiles.py,
        # "feature": "agc") - ONE KONFIGURACJA -> FUNKCJE RADIA switch then
        # exposes it to every regular operator, same as tx_power/tuner/
        # autotune already work (_feature_allowed, not _has_perm). Falls
        # back to the "settings" permission when a spec has no "feature"
        # field, so every pre-existing entry keeps today's behavior.
        if p == "/api/rig/adv" and method == "GET":
            adv_spec = (getattr(self.rig, "profile", None) or {}).get("adv", {})     # none on a Hamlib radio
            values, visible_spec = {}, {}
            for key, spec in adv_spec.items():
                feat = spec.get("feature")
                allowed = self._feature_allowed(feat, role) if feat else self._has_perm(uid, role, "settings")
                if not allowed:
                    continue
                visible_spec[key] = spec
                values[key] = await self.rig.get_adv(key)
            return 200, {"ok": True, "values": values, "spec": visible_spec}

        if p == "/api/rig/adv" and method == "POST":
            key = str(body.get("key", ""))
            spec = (getattr(self.rig, "profile", None) or {}).get("adv", {}).get(key.upper())
            if spec is None:
                return 400, {"error": f"Nieznane ustawienie: {key}"}
            feat = spec.get("feature")
            allowed = self._feature_allowed(feat, role) if feat else self._has_perm(uid, role, "settings")
            if not allowed:
                return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            ok = await self.rig.set_adv(key, body.get("value"))
            if not ok:
                return 200, {"ok": False, "error": "Radio odrzucilo komende (NG) lub nie odpowiedzialo"}
            return 200, {"ok": True}

        # REMOVED (2026-10-18): /api/rig/rit GET/POST (RIT/ΔTX, CI-V 0x21).
        # Hz-set gave NG even after fixing
        # the BCD byte order to match this file's proven frequency
        # convention (freq_to_bcd/bcd_to_freq) - root cause not found. Fully removed end-to-end (civ.py's
        # get_rit/_read_rit/set_rit_hz/set_rit_enabled/set_dtx_enabled,
        # advradio.js's rit* functions, the #rit-row UI, the "rit" entry in
        # rigs/features.py's FEATURES and _BASE_CAPS_CIV).

        # ── CW Keyer (DTR/RTS keying - CAT/cmd-17 retired 2026-08-26) ───────
        # Frontend (cw.js) calls:
        #   POST /api/cw/send    {text, vars} -> sends text as CW (DTR/RTS)
        #   POST /api/cw/stop                 -> aborts sending, key up
        #   GET  /api/cw/status                -> {method, dtrPort, dtrLine, usbKeying}
        # Settings UI (settings.js Settings._cwKeyerSave) calls:
        #   POST /api/cw/dtr-port {port, line} -> the ONE save action: sets
        #     cwMethod/cwDtrPort/cwDtrLine, calls configure_keyer, derives
        #     and sends the matching CI-V USB Keying value (1A 05 00 97),
        #     and turns BK-IN on - see the handler below for why this is
        #     all one call instead of three.
        # /api/cw/method and /api/cw/usb-keying still exist standalone
        # (harmless if called directly) but the UI no longer calls them
        # separately - doing so used to require the two to be kept in sync
        # by hand.
        if p == "/api/cw/macros" and method == "GET":
            u_obj = self.find_user_by_id(uid) or {}
            macros = u_obj.get("cwMacros") or self.cfg.get("cwMacros", DEFAULT_MACROS)
            return 200, {"macros": macros}

        if p == "/api/cw/macros" and method == "POST":
            macros = body.get("macros", [])
            u_obj = self.find_user_by_id(uid)
            if not u_obj: return 404, {"error": "Brak konta"}
            u_obj["cwMacros"] = macros
            save_json(USR_F, self.users)
            return 200, {"ok": True}

        if p == "/api/cw/send" and method == "POST":
            print(f"[cw] /api/cw/send: method={self.cfg.get('cwMethod','dtr')!r} text={body.get('text','')!r} sim={self.rig.sim} ser={getattr(self.rig, '_ser', None) is not None}", flush=True)
            if role == "viewer":
                return 403, {"ok": False, "error": "Brak uprawnien (CW)"}
            # FIX (2026-09-03, same audit as rotator/webrtc_offer): the
            # granular per-operator "cw" permission (users.json
            # permissions.cw) was only ever enforced by hiding the CW tile
            # in the frontend (data-perm="cw") - a direct POST here worked
            # for ANY non-viewer operator holding the lock, even one the
            # admin explicitly denied CW access to.
            if not self._has_perm(uid, role, "cw"):
                return 403, {"ok": False, "error": "Brak uprawnien (CW)"}
            if not self._user_has_lock(uid):
                holder = self.radio_lock["callsign"] or self.radio_lock["username"] or ""
                msg_err = f"CW zablokowany — radio ma {holder}" if holder else "CW zablokowany — najpierw przejmij radio"
                return 403, {"ok": False, "error": msg_err}
            # Reject overlap: a CW transmission holds PTT for its whole duration.
            # Firing a second macro before the first finishes made both texts
            # overlap in the rig's CW buffer (garbled / truncated output). One
            # transmission at a time — the operator waits for it to finish.
            if self._cw_tx_busy or time.time() < self._cw_until:
                return 200, {"ok": False, "error": "CW zajete — trwa nadawanie, poczekaj"}
            if not self._is_band_allowed():
                return 403, {"ok": False, "error": "TX zablokowany — pasmo niedozwolone przez admina"}
            cross, band_a, band_b = await self._is_split_cross_band()
            if cross:
                return 403, {"ok": False, "error": f"CW TX zablokowany — split cross-band ({band_a} RX / {band_b} TX). Wylacz split lub ustaw VFO-B na to samo pasmo."}
            text = str(body.get("text", ""))
            cw_vars = body.get("vars", {}) or {}
            for key, val in cw_vars.items():
                text = text.replace("{" + key.upper() + "}", str(val))
                text = text.replace("{" + key + "}", str(val))
            text = text.strip()
            if not text:
                return 200, {"ok": False, "error": "Pusty tekst"}
            # DTR/RTS is the only CW keying method - see cw_empty_ptt saga:
            # cmd-17 CAT keying was retired entirely (2026-08-26) once
            # DTR/RTS+BK-IN was live-confirmed reliable. DTR/RTS covers both
            # modern radios (IC-7300+: internal CI-V "USB Keying", see
            # set_usb_keying) and older non-USB radios (external transistor
            # keyer physically wired into the KEY jack from the DTR line -
            # the same mechanism, just without the CI-V 00 97 step, since
            # there the wiring itself does the job).
            method_cw = self.cfg.get("cwMethod", "dtr")
            if method_cw not in ("dtr", "rts"):
                method_cw = "dtr"
            wpm = int(self.rig.level_values.get("KEYSPD", 18) or 18)
            print(f"[cw] method {method_cw!r}, port={self.cfg.get('cwDtrPort','') or '(same as CI-V)'}", flush=True)
            try:
                duration_s = self.rig._cw_text_duration_s(text, wpm) + 0.15
            except Exception:
                duration_s = len(text) * 10 * 1.2 / max(5, wpm)
            duration_s = max(0.3, duration_s)
            self._cw_tx_busy = True
            # cw_tx_start drives the live sidetone (public/js/cw_sidetone.js)
            # - the keyer thread shapes real dits/dahs on the DTR/RTS line,
            # the browser can't observe that directly, so it synthesizes a
            # same-content, same-WPM tone locally instead.
            await self.hub.broadcast({"type": "cw_tx_start", "text": text, "wpm": wpm})
            await self.hub.broadcast({"type": "cw_sending", "text": text,
                                       "method": method_cw, "wpm": wpm,
                                       "duration": round(duration_s, 1)})
            try:
                try:
                    # Approximate PTT indicator for connected clients - the
                    # real PTT ON happens moments later inside the
                    # background keyer thread (after its own ACK wait).
                    await self.hub.broadcast({"type": "ptt", "ptt": True})
                    await self.rig.send_cw_dtr_rts(text, wpm)
                except Exception as e:
                    await self.hub.broadcast({"type": "ptt", "ptt": False})
                    return 200, {"ok": False, "error": str(e)}
            finally:
                self._cw_tx_busy = False

            # send_cw_dtr_rts() only starts a background keyer thread, so the end
            # is counted from the Morse timing and confirmed by the thread.
            self._cw_uid, self._cw_until = uid, time.time() + duration_s + 5
            keyer = getattr(self.rig, "_keyer_th", None)
            async def _cw_done_after(delay):
                await asyncio.sleep(delay)
                while keyer is not None and keyer.is_alive() is True and time.time() < self._cw_until:
                    await asyncio.sleep(0.05)
                self._cw_until, self._cw_done_task = 0.0, None
                await self.hub.broadcast({"type": "ptt", "ptt": False})
                await self.hub.broadcast({"type": "cw_done"})
            self._cw_done_task = asyncio.create_task(_cw_done_after(duration_s))
            return 200, {"ok": True}

        if p == "/api/cw/stop" and method == "POST":
            if not self._can_operate_tx(uid, role):
                return 403, {"ok": False, "error": "Tylko osoba trzymajaca TRX moze zatrzymac nadawanie"}
            try:
                await self._cw_stop()
            except Exception as e:
                return 200, {"ok": False, "error": str(e)}
            return 200, {"ok": True}

        if p == "/api/cw/status" and method == "GET":
            return 200, {
                "method":   self.cfg.get("cwMethod", "dtr"),
                "dtrPort":  self.cfg.get("cwDtrPort", ""),
                "dtrLine":  self.cfg.get("cwDtrLine", "DTR"),
                "usbKeying": self.cfg.get("cwUsbKeying", 0),
                "wpm":      self.rig.level_values.get("KEYSPD", 18),
                "capabilities": {"dtr": True, "rts": True},
            }

        if p == "/api/cw/method" and method == "POST":
            if role != "admin":
                return 403, {"error": "Tylko admin"}
            m = body.get("method", "dtr")
            if m not in ("dtr", "rts"):
                return 400, {"error": "Nieznana metoda"}
            self.cfg["cwMethod"] = m
            save_json(CFG_F, self.cfg)
            port = self.cfg.get("cwDtrPort", "")
            self.rig.configure_keyer(port, m.upper())
            # BK-IN must be ON for the DTR/RTS key line to actually trigger
            # TX (live-confirmed 2026-08-26).
            if hasattr(self.rig, "set_bk_in") and not self.rig.sim:
                try:
                    await asyncio.to_thread(self.rig.set_bk_in, True)
                except Exception as e:
                    print(f"[cw] set_bk_in error: {e}", flush=True)
            return 200, {"ok": True, "method": m}

        if p == "/api/cw/usb-keying" and method == "POST":
            if role != "admin":
                return 403, {"error": "Tylko admin"}
            try:
                value = int(body.get("value", 0))
            except (TypeError, ValueError):
                return 400, {"ok": False, "error": "Nieprawidlowa wartosc"}
            if value not in (0, 1, 2, 3, 4):
                return 400, {"ok": False, "error": "value musi byc 0-4"}
            if not hasattr(self.rig, "set_usb_keying"):
                return 500, {"ok": False, "error": "set_usb_keying niedostepne w tym profilu"}
            try:
                # Blocking (up to 0.4s, waits for radio ACK/NG) - off the event loop thread.
                ok = await asyncio.get_running_loop().run_in_executor(
                    None, self.rig.set_usb_keying, value)
            except Exception as e:
                return 500, {"ok": False, "error": str(e)}
            if ok:
                self.cfg["cwUsbKeying"] = value
                save_json(CFG_F, self.cfg)
                return 200, {"ok": True, "value": value}
            return 200, {"ok": False, "error": "Radio nie potwierdzilo ustawienia USB Keying (zobacz log [civ] USB Keying)"}

        if p == "/api/cw/dtr-port" and method == "POST":
            if role != "admin":
                return 403, {"error": "Tylko admin"}
            port = body.get("port", "").strip()
            line = body.get("line", "DTR").upper()
            if line not in ("DTR", "RTS"):
                return 400, {"error": "Linia musi byc DTR lub RTS"}
            self.cfg["cwMethod"]  = line.lower()  # 'dtr' or 'rts'
            self.cfg["cwDtrPort"] = port
            self.cfg["cwDtrLine"] = line
            save_json(CFG_F, self.cfg)
            try:
                self.rig.configure_keyer(port, line)
            except Exception as e:
                return 200, {"ok": False, "error": str(e)}

            # Derive and send the matching CI-V USB Keying value (1A 05 00
            # 97) automatically instead of making the admin pick USB(A)/
            # USB(B) by hand - compare the entered port against the REAL
            # CI-V port (self.rig.port), case-insensitively, empty=same.
            # FIX (2026-08-26): this used to be guessed on the FRONTEND
            # from "is the PORT field empty" alone - broke for this user,
            # who types the SAME port CI-V already uses (not leaving it
            # blank), which looked like a genuinely separate second port
            # and picked USB(B) - a value the radio correctly rejects,
            # surfaced as "Radio nie potwierdzilo ustawienia USB Keying"
            # even though DTR itself keys fine via the same-port fallback.
            civ_port = (getattr(self.rig, "port", "") or "").strip().upper()
            same_as_civ = (not port) or (port.strip().upper() == civ_port)
            usb_value = (1 if line == "DTR" else 2) + (0 if same_as_civ else 2)
            usb_ok = True
            if hasattr(self.rig, "set_usb_keying") and not self.rig.sim:
                try:
                    usb_ok = await asyncio.get_running_loop().run_in_executor(
                        None, self.rig.set_usb_keying, usb_value)
                except Exception as e:
                    usb_ok = False
                    print(f"[cw] set_usb_keying error: {e}", flush=True)
                if usb_ok:
                    self.cfg["cwUsbKeying"] = usb_value
                    save_json(CFG_F, self.cfg)

            # BK-IN must be ON for the DTR/RTS key line to actually trigger
            # TX (live-confirmed 2026-08-26).
            if hasattr(self.rig, "set_bk_in") and not self.rig.sim:
                try:
                    await asyncio.to_thread(self.rig.set_bk_in, True)
                except Exception as e:
                    print(f"[cw] set_bk_in error: {e}", flush=True)

            msg = f"CW Keyer {line} skonfigurowany: {port or 'port CI-V'}"
            if not usb_ok:
                msg += " — UWAGA: radio NIE potwierdzilo USB Keying, kluczowanie moze nie dzialac"
            return 200, {"ok": True, "message": msg, "usbKeyingOk": usb_ok, "usbKeyingValue": usb_value}

        if p == "/api/rotator" and method == "GET":
            return 200, [r.state() for r in self.rotators]

        m = re.match(r"^/api/rotator/(\d+)/position$", p)
        if m and method == "POST":
            # Without this check, ANY logged-in user (even a viewer) could
            # turn the antenna via a direct API call, regardless of whether
            # the START/STOP buttons were grayed out in the UI (CSS
            # .radio-readonly). Same pattern as /api/cw/send: a viewer is
            # always blocked, everyone else must hold radio_lock (unless admin).
            if role == "viewer":
                return 403, {"error": "Brak uprawnien (rotator)"}
            # FIX (2026-09-03): the granular per-operator "rotator"
            # permission (users.json permissions.rotator, admin-editable
            # per user) was ONLY ever enforced by hiding the tile in the
            # frontend (index.html's data-perm="rotator") - a direct POST
            # here worked regardless, for ANY non-viewer operator, even
            # one the admin explicitly denied rotator access. Found while
            # changing that tile to stay visible-but-disabled instead of
            # hidden (a UI-only hide is not a permission boundary).
            if not self._has_perm(uid, role, "rotator"):
                return 403, {"error": "Brak uprawnien (rotator)"}
            if role != "admin" and not self._user_has_lock(uid):
                holder = self.radio_lock["callsign"] or self.radio_lock["username"] or ""
                msg_err = f"Rotator zablokowany — radio ma {holder}" if holder else "Rotator zablokowany — najpierw przejmij radio"
                return 403, {"error": msg_err}
            rot = self.get_rot(int(m.group(1)))
            if not rot: return 404, {"error": "Rotator nie znaleziony"}
            try:
                if not rot.go_to(float(body.get("az"))):
                    return 503, {"error": "Sterownik rotora nie odpowiada"}
            except (TypeError, ValueError):
                return 400, {"error": "Nieprawidlowy azymut"}
            return 200, {"ok": True}

        m = re.match(r"^/api/rotator/(\d+)/stop$", p)
        if m and method == "POST":
            # Same as /position above — see the comment there (both the
            # viewer block and the granular "rotator" permission check).
            if role == "viewer":
                return 403, {"error": "Brak uprawnien (rotator)"}
            if not self._has_perm(uid, role, "rotator"):
                return 403, {"error": "Brak uprawnien (rotator)"}
            if role != "admin" and not self._user_has_lock(uid):
                holder = self.radio_lock["callsign"] or self.radio_lock["username"] or ""
                msg_err = f"Rotator zablokowany — radio ma {holder}" if holder else "Rotator zablokowany — najpierw przejmij radio"
                return 403, {"error": msg_err}
            rot = self.get_rot(int(m.group(1)))
            if not rot: return 404, {"error": "Rotator nie znaleziony"}
            # FIX: stop() now reports whether the
            # write to the port actually succeeded (see the comment on
            # Rotator.stop in rotator.py) - surface that here instead of
            # always claiming success, so the operator gets a real error
            # instead of a false "stopped" when the port write failed.
            if not await asyncio.to_thread(rot.stop):
                return 200, {"ok": False, "error": "Nie udało się wysłać STOP do rotora (port nie odpowiada)"}
            return 200, {"ok": True}

        m = re.match(r"^/api/rotator/(\d+)/test$", p)
        if m and method == "POST":
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            rot = self.get_rot(int(m.group(1)))
            if not rot:
                return 200, {"testOk": False, "testMsg": "Rotator nie znaleziony"}
            if rot.sim:
                return 200, {"testOk": True, "driverType": "SYMULACJA",
                             "testPos": {"az": round(rot.az, 1)},
                             "testMsg": "Tryb symulacji (brak fizycznego portu)"}
            # A real question to the controller, in a thread (the port blocks)
            def _test():
                if not rot.connected:
                    return rot.az if rot.connect() else None
                return rot._read_pos(3.0)
            az = await asyncio.to_thread(_test)
            if az is None:
                return 200, {"testOk": False, "driverType": rot.model,
                             "testMsg": f"Połączenie nieudane: {rot.last_err or 'brak odpowiedzi'}"}
            return 200, {"testOk": True, "driverType": rot.model,
                         "testPos": {"az": round(az, 1)}, "testMsg": "Port odpowiada"}

        if p == "/api/rotator/config" and method == "POST":
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            self.cfg["rotators"] = body.get("rotators", [])
            save_json(CFG_F, self.cfg)
            self.init_rotators()
            return 200, {"ok": True, "count": len(self.rotators)}

        if p == "/api/users" and method == "GET":
            if role != "admin": return 403, {"error": "Tylko admin"}
            # Return the full set of editable profile fields - otherwise
            # the admin doesn't see the current values when opening the
            # user editor, and their changes "reset" fields to empty.
            # The password (hash) isn't returned, for security.
            return 200, [{"id": u["id"], "username": u["username"],
                          "callsign":    u.get("callsign", u["username"]),
                          "name":        u.get("name", ""),
                          "email":       u.get("email", ""),
                          "locator":     u.get("locator", ""),
                          "role":        u["role"],
                          "active":      u.get("active", True),
                          "permissions": u.get("permissions", {}),
                          }
                         for u in self.users]

        if p == "/api/users" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            # Validation - username and callsign only allow safe characters
            # (no < > " etc.), so HTML/JS can't be injected (defense
            # against XSS at the source, independent of escaping in the UI).
            _un = body.get("username", "").strip()
            if not _un or len(_un) > 32 or not re.match(r'^[A-Za-z0-9_.\-]+$', _un):
                return 400, {"error": "Nazwa uzytkownika: 1-32 znakow, tylko litery, cyfry, . _ -"}
            if self.find_user(_un):
                return 400, {"error": "Taka nazwa uzytkownika juz istnieje"}
            if len(str(body.get("password") or "")) < 8:
                return 400, {"error": "Haslo musi miec minimum 8 znakow"}
            _cs = body.get("callsign", "").strip().upper()
            if _cs and not re.match(r'^[A-Z0-9/]{1,16}$', _cs):
                return 400, {"error": "Znak wywolawczy: tylko litery, cyfry i / (max 16)"}
            _loc = body.get("locator", "").strip().upper()
            if _loc and not re.match(r'^[A-Z0-9]{1,8}$', _loc):
                return 400, {"error": "Lokator: tylko litery i cyfry (max 8)"}
            # name and email - truncate length and strip HTML-unsafe characters
            _nm = body.get("name", "").strip()[:64]
            _nm = re.sub(r'[<>"\']', '', _nm)
            _role = body.get("role", "viewer")
            if _role not in ("admin", "operator", "viewer"):
                return 400, {"error": "Nieprawidlowa rola (admin/operator/viewer)"}
            new_u = {"id": str(int(time.time()*1000)),
                     "username": _un,
                     "password": hash_pw_secure(body["password"]),
                     "role": _role, "active": True,
                     "name":        _nm,
                     "callsign":    _cs,
                     "locator":     _loc,
                     "email":       body.get("email", "").strip()[:128],
                     "permissions": body.get("permissions", {}),
                     }
            self.users.append(new_u)
            save_json(USR_F, self.users)
            return 200, {"ok": True, "id": new_u["id"]}

        m = re.match(r"^/api/users/(.+)$", p)
        if m and method in ("PUT", "PATCH", "DELETE"):
            if role != "admin": return 403, {"error": "Tylko admin"}
            target_uid = m.group(1)

            # Nothing used to protect against deleting/demoting/
            # deactivating the LAST active admin - such a request would
            # succeed and leave the whole system with no one able to
            # manage anything (recovery would require manually editing
            # users.json on the server disk). The frontend hides the
            # DELETE button for your OWN account (see renderUsers in
            # admin.js), but that's UI only - nothing stopped deleting
            # ANOTHER admin if it was the only one, or demoting/disabling your own account.
            def _other_active_admins():
                return sum(1 for _u in self.users
                           if _u["id"] != target_uid and _u.get("role") == "admin"
                           and _u.get("active", True))

            if method == "DELETE":
                _target = self.find_user_by_id(target_uid)
                if (_target and _target.get("role") == "admin"
                        and _target.get("active", True) and _other_active_admins() == 0):
                    return 400, {"error": "Nie można usunąć ostatniego aktywnego admina"}
                self.users = [u for u in self.users if u["id"] != target_uid]
                save_json(USR_F, self.users)
                await self._kick_user_sessions(target_uid, "konto usuniete")
                self._audit.add("user_delete", (_target or {}).get("username", target_uid), client_ip,
                                f"przez {user.get('username')}")
                return 200, {"ok": True}
            u = self.find_user_by_id(target_uid)
            if not u: return 404, {"error": "Nie znaleziono"}
            _is_last_admin = u.get("role") == "admin" and u.get("active", True) and _other_active_admins() == 0
            # Full set of editable fields - kept in sync with the user
            # profile (the user edits via /api/user/profile, the admin via
            # here - both write to the same fields in users.json).
            _old_access = (u.get("role"), u.get("active", True))
            _pw_set = False
            if "password"    in body and body["password"]:
                if len(str(body["password"])) < 8:
                    return 400, {"error": "Haslo musi miec minimum 8 znakow"}
                u["password"] = hash_pw_secure(body["password"])
                # Same as change-password/admin-reset: a new password must
                # end every existing session of that user.
                u["pw_ver"] = int(u.get("pw_ver", 0)) + 1
                _pw_set = True
            if "role"        in body:
                _new_role = body["role"]
                if _new_role not in ("admin", "operator", "viewer"):
                    return 400, {"error": "Nieprawidlowa rola (admin/operator/viewer)"}
                if _is_last_admin and _new_role != "admin":
                    return 400, {"error": "Nie można odebrać roli admina ostatniemu aktywnemu adminowi"}
                u["role"] = _new_role
            if "active"      in body:
                _new_active = bool(body["active"])
                if _is_last_admin and not _new_active:
                    return 400, {"error": "Nie można dezaktywować ostatniego aktywnego admina"}
                u["active"] = _new_active
            if "name"        in body: u["name"]        = (body["name"] or "").strip()
            if "callsign"    in body: u["callsign"]    = (body["callsign"] or "").strip().upper()
            if "locator"     in body: u["locator"]     = (body["locator"] or "").strip().upper()
            if "email"       in body: u["email"]       = (body["email"] or "").strip()
            if "permissions" in body: u["permissions"] = body["permissions"]
            save_json(USR_F, self.users)
            # Open WebSocket sessions keep the role they connected with -
            # close them so the browser reconnects with the new rights
            # (or gets refused, if the account was deactivated).
            if _pw_set or (u.get("role"), u.get("active", True)) != _old_access:
                await self._kick_user_sessions(target_uid, "zmiana uprawnien konta")
            self._audit.add("user_edit", u.get("username"), client_ip,
                            f"przez {user.get('username')}: " + ", ".join(
                                k for k in ("role", "active", "password", "permissions") if k in body)
                            + (f" (rola {u.get('role')}, aktywne={u.get('active', True)})"
                               if ("role" in body or "active" in body) else ""))
            return 200, {"ok": True}

        if p.startswith("/api/scope"):
            # One scope shared by everybody watching: only the TRX holder
            # changes it. An admin has to take the TRX as well.
            _holder = self.radio_lock.get("user_id")
            if not _holder:
                return 403, {"ok": False, "error": "Najpierw przejmij TRX (przycisk 'PRZEJMIJ TRX' w panelu OPERATORZY)"}
            if _holder != uid:
                return 403, {"ok": False, "error": f"TRX jest w rekach: {self.radio_lock.get('callsign') or self.radio_lock.get('username') or '?'}"}
            # Scope only available in direct CI-V mode AND on a model whose
            # profile actually claims scope hardware - CIV_NATIVE_MODELS now
            # also includes CI-V radios with NO scope (e.g. IC-746), so
            # isinstance(CivRig) alone would let scope endpoints "succeed"
            # into a radio that never sends 0x27 0x00 data at all.
            _civ_scope = (isinstance(self.rig, CivRig)
                          and self.rig.profile.get("capabilities", {}).get("scope", False))
            if not _civ_scope:
                return 200, {"ok": False, "sim": True, "running": False,
                             "message": "Scope dostępny tylko dla radia ze scope (IC-7300/7610/705...) "
                                        "w trybie bezpośrednim CI-V. Wybierz taki model i połącz."}
            if p.endswith("/stop"):
                return 200, self.rig.scope_stop()
            if p.endswith("/span") and method == "POST":
                # Change the waterfall span (the IC-7300 supports 2.5/5/10/25/50/100/250/500 kHz)
                try:
                    span_hz = int(body.get("span_hz", 25000))
                except (TypeError, ValueError):
                    return 400, {"ok": False, "error": "Nieprawidlowa wartosc span_hz"}
                if hasattr(self.rig, 'set_scope_span'):
                    try:
                        # set_scope_span waits (blocking, up to 0.4s) for
                        # the radio's own ACK/NG - run off the event loop
                        # thread, same as every other rig set_* call.
                        ok = await asyncio.get_running_loop().run_in_executor(
                            None, self.rig.set_scope_span, span_hz)
                        if ok:
                            return 200, {"ok": True, "span_hz": span_hz}
                        return 400, {"ok": False, "error": f"Radio nie potwierdzil zmiany spanu na {span_hz} Hz "
                                                            f"(zobacz log [civ] scope span)"}
                    except Exception as e:
                        return 500, {"ok": False, "error": str(e)}
                return 500, {"ok": False, "error": "set_scope_span niedostepne w tym profilu"}
            if p.endswith("/mode") and method == "POST":
                # Center/Fixed - czy okno wodospadu "podaza" za VFO (Center)
                # czy zostaje na stalym zakresie czestotliwosci (Fixed).
                try:
                    mode_code = int(body.get("mode", 0))
                except (TypeError, ValueError):
                    return 400, {"ok": False, "error": "Nieprawidlowa wartosc mode"}
                if mode_code not in (0, 1):
                    return 400, {"ok": False, "error": "mode musi byc 0 (Center) lub 1 (Fixed)"}
                if hasattr(self.rig, 'set_scope_mode'):
                    try:
                        ok = await asyncio.get_running_loop().run_in_executor(
                            None, self.rig.set_scope_mode, mode_code)
                        if ok:
                            return 200, {"ok": True, "mode": mode_code}
                        return 400, {"ok": False, "error": f"Radio nie potwierdzilo zmiany trybu wodospadu na {mode_code} "
                                                            f"(zobacz log [civ] scope mode)"}
                    except Exception as e:
                        return 500, {"ok": False, "error": str(e)}
                return 500, {"ok": False, "error": "set_scope_mode niedostepne w tym profilu"}
            return 200, self.rig.scope_start()
        if p == "/api/tunnel/cleanup" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            result = await self.tunnel.cleanup()
            return 200, result

        if p == "/api/tunnel/status" and method == "GET":
            return 200, self.tunnel.get_status()

        if p == "/api/tunnel/config" and method == "GET":
            # get_config() returns the WHOLE config, including the
            # Cloudflare Tunnel token and the DuckDNS token in plaintext
            # (see TunnelManager._cfg / save_config in tunnel_manager.py -
            # no redaction here like e.g. /api/dxcluster/config, which only
            # sends has_password). The whole INTERNET tab is
            # data-perm="admin" in index.html, but that only HIDES the tab
            # button in the UI - the real enforcement MUST be here. Without
            # this gate, any logged-in viewer/operator could read these
            # tokens via fetch('/api/tunnel/config') in the browser console
            # (full control over the Cloudflare tunnel / ability to change
            # the DuckDNS DNS record).
            if role != "admin": return 403, {"error": "Tylko admin"}
            return 200, self.tunnel.get_config()

        if p == "/api/tunnel/config" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            try:
                self.tunnel.save_config(body)
            except ValueError as _e:
                return 400, {"error": str(_e)}
            return 200, {"ok": True}

        if p == "/api/tunnel/start" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            asyncio.create_task(self.tunnel.start(
                mode=body.get("mode"),
                token=body.get("token"),
                hostname=body.get("hostname"),
            ))
            return 200, {"ok": True}

        if p == "/api/tunnel/stop" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            asyncio.create_task(self.tunnel.stop())
            return 200, {"ok": True}

        if p == "/api/tunnel/check" and method == "GET":
            # check_available runs several subprocess.run calls (sc query,
            # cloudflared --version) — all blocking. The frontend polls this
            # status on a timer, so run it in a thread to avoid freezing the
            # event loop (looplag stack pointed at _is_service_installed).
            return 200, await asyncio.to_thread(self.tunnel.check_available)

        if p == "/api/tunnel/gen-cert" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            asyncio.create_task(self.tunnel.gen_cert_task())
            return 200, {"ok": True}

        if p == "/api/wsjtx/start" and method == "POST":
            # 2026-11-14: was open to any logged-in user (even a viewer) -
            # (re)binds a server UDP port. Same permission as the rest of
            # the server-settings tab.
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            port = int(body.get("port", body.get("udpPort", 2237)))
            ok   = await self.wsjtx.start(port=port)
            if ok:
                await self.hub.broadcast({"type": "wsjtx_status", "running": True,
                                          "text": f"UDP monitor aktywny (port {port})"})
            return 200, {"ok": ok, "status": self.wsjtx.get_status()}

        if p == "/api/ft8/halt" and method == "POST":
            # Same rule as ft8_tx_stop over WS (_can_operate_tx): only the
            # TRX holder (or admin) may halt and reset the FT8 sequence.
            if not self._can_operate_tx(uid, role):
                return 403, {"error": "Tylko osoba trzymajaca TRX moze zatrzymac nadawanie"}
            self._skip_partner()
            self._ft8_tx_abort = True
            # Invalidate ANY message already scheduled (waiting for its window
            # or for the end of the present transmission), automatic or manual:
            # _ft8_tx_abort alone is cleared when the next one starts.
            self._autoqso_tx_seq += 1
            self._tune_stop = True
            self._stop_cq_calling()  # stop periodic CQ
            # See the identical block/comment in WS "ft8_tx_stop" above —
            # the frontend's haltTx() sends BOTH (WS + this REST call) on
            # every HALT click, so the same fix has to be here too.
            if self._qso_engine.is_active():
                print(f"[autoqso] HALT: aborting QSO with {self._qso_engine.partner_call}")
                self._qso_engine.abort_qso()
                self._qso_period_locked = False
                await self.hub.broadcast({"type": "auto_qso_status",
                                           "state": self._qso_engine.state,
                                           "partner": None})
            if not self.rig.sim:
                try: await self.rig.set_ptt(False)
                except: pass
            self.rig.ptt = False
            await self.hub.broadcast({"type": "ptt", "ptt": False})
            await self.hub.broadcast({"type": "ft8_tx_halted"})
            return 200, {"ok": True}

        if p == "/api/wsjtx/stop" and method == "POST":
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            await self.wsjtx.stop()
            await self.hub.broadcast({"type": "wsjtx_status", "running": False,
                                      "text": "UDP monitor zatrzymany"})
            return 200, {"ok": True}

        if p == "/api/wsjtx/status" and method == "GET":
            return 200, self.wsjtx.get_status()

        if p == "/api/audio/enumerate":
            rust = getattr(self, 'rust_audio', None)
            if rust and rust._connected:
                try:
                    devices = await rust.list_devices()
                    if isinstance(devices, list):
                        rx = [d["name"] for d in devices if isinstance(d, dict) and d.get("is_input")]
                        tx = [d["name"] for d in devices if isinstance(d, dict) and not d.get("is_input")]
                        return 200, {"devices":{"rx":rx,"tx":tx},"source":"rust"}
                except Exception as e:
                    print(f"[audio] Rust enumerate error: {e}", flush=True)
            try: dev = enumerate_audio_devices()
            except Exception: dev = {"rx":[],"tx":[],"source":"error"}
            return 200, {"devices":{"rx":dev.get("rx",[]),"tx":dev.get("tx",[])},"source":dev.get("source","none")}

        if p == "/api/audio/status" and method == "GET":
            rust = getattr(self, 'rust_audio', None)
            # txVolume is held by Python (config.json), NOT Rust. The Rust
            # status doesn't know this value -> the UI reading status from
            # Rust showed a stale/default one ("the backend shows something
            # else"). So we ALWAYS inject txVolume (and the devices) from
            # the Python config into the returned status.
            _py_audio = self.cfg.get("audio", {})
            _py_txvol = float(_py_audio.get("txVolume", 4.0))
            _py_txvol_ssb = float(_py_audio.get("txVolumeSsb", 1.0))
            _py_gain_mode_ssb = _py_audio.get("txGainModeSsb", "manual")
            # Devices ALWAYS come from the Python config (not from Rust/not
            # from self.audio) — Python is the source of truth for saved
            # settings, in BOTH branches below. FIX: the fallback branch
            # (Rust unavailable/error, e.g. right after saving a device
            # while Rust is restarting the RX stream) had no "tx_device"
            # at all, and took "rx_device" from self.audio.rx_device — an
            # attribute of Python's OWN, UNRELATED capture (the CW
            # decoder), not from the saved configuration. On refresh at
            # that moment the UI got empty/wrong devices and visually
            # "forgot" the selection despite the correct value being saved
            # in config.json.
            _rxd = _py_audio.get("rxDevice", "")
            _txd = _py_audio.get("txDevice", "")
            if rust and rust._connected:
                try:
                    status = await rust.get_status()
                    if isinstance(status, dict) and "error" not in status:
                        if _rxd: status["rx_device"] = _rxd
                        if _txd: status["tx_device"] = _txd
                        status["txVolume"] = _py_txvol       # overwrite with the value from config.json (FT8/FT4)
                        status["txVolumeSsb"] = _py_txvol_ssb  # separate multiplier for the SSB microphone
                        status["txGainModeSsb"] = _py_gain_mode_ssb
                        status["txVolumeBand"] = _py_audio.get("txVolumeBand") or {}
                        return 200, status
                except Exception as e:
                    print(f"[audio] Rust status error: {e}", flush=True)
            _st = self.audio.get_status()
            if isinstance(_st, dict):
                if _rxd: _st["rx_device"] = _rxd
                if _txd: _st["tx_device"] = _txd
                _st["txVolume"] = _py_txvol
                _st["txVolumeSsb"] = _py_txvol_ssb
                _st["txGainModeSsb"] = _py_gain_mode_ssb
                _st["txVolumeBand"] = _py_audio.get("txVolumeBand") or {}
            return 200, _st

        if p == "/api/audio/detect" and method == "GET":
            # Return the radio-card auto-detect status.
            # Doesn't trigger a new detection - this is the cache from init.
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            return 200, {
                "ok": True,
                "auto_enabled": self._audio_auto,
                "detection":    self._audio_detection,
                "current":      self.cfg.get("audio", {}),
            }

        if p == "/api/audio/detect" and method == "POST":
            # Force a fresh detection (e.g. after plugging in the radio after the server started)
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            try:
                detection = auto_detect_radio_audio()
                self._audio_detection = detection
                if detection["detected"]:
                    if "audio" not in self.cfg: self.cfg["audio"] = {}
                    if detection["rx"]: self.cfg["audio"]["rxDevice"] = detection["rx"]
                    if detection["tx"]: self.cfg["audio"]["txDevice"] = detection["tx"]
                    self.audio.cfg = self.cfg["audio"]
                    save_json(CFG_F, self.cfg)
                return 200, {"ok": True, "detection": detection}
            except Exception as e:
                return 500, {"error": str(e)}

        # ── CI-V TCP Bridge (for legacy software via com0com) ─────────────────
        # ── COM Bridge WS - per-user COM port configuration ────────────────
        if p == "/api/com/config" and method == "GET":
            # Return the current user's port configuration
            # The JWT payload uses 'id' (not 'user_id') - consistent with the rest of the code
            if not user:
                return 401, {'error': 'not authenticated'}
            uid = user.get('id') or user.get('user_id')  # fallback for old tokens
            u = next((x for x in self.users if x.get('id') == uid), None)
            if not u:
                return 404, {'error': 'user not found'}
            ports = u.get('com_bridge', {}).get('ports', [])
            return 200, {'ok': True, 'ports': ports}

        if p == "/api/com/config" and method == "POST":
            # Save the current user's port configuration
            if not user:
                return 401, {'error': 'not authenticated'}
            uid = user.get('id') or user.get('user_id')
            u = next((x for x in self.users if x.get('id') == uid), None)
            if not u:
                return 404, {'error': 'user not found'}
            ports = body.get('ports', [])
            if not isinstance(ports, list):
                return 400, {'error': 'ports musi byc lista'}
            if len(ports) > 16:
                return 400, {'error': 'max 16 portow'}
            # Validate each port
            clean = []
            for entry in ports:
                if not isinstance(entry, dict):
                    continue
                service = entry.get('service', '')
                if service not in self.com_bridge_ws.SERVICES:
                    continue
                clean.append({
                    'service': service,
                    'baud':    int(entry.get('baud', 19200)),
                    'parity':  str(entry.get('parity', 'N'))[:1],
                    'bits':    int(entry.get('bits', 8)),
                    'stop':    int(entry.get('stop', 1)),
                })
            if 'com_bridge' not in u:
                u['com_bridge'] = {}
            u['com_bridge']['ports'] = clean
            save_json(USR_F, self.users)
            return 200, {'ok': True, 'ports': clean}

        if p == "/api/com/stats" and method == "GET":
            # Stats of connected clients (for the admin)
            if role != "admin":
                return 403, {'error': 'tylko admin'}
            return 200, self.com_bridge_ws.get_stats()

        # ── Debug endpoint for diagnosing subscriptions (available to everyone)
        if p == "/api/debug/subscriptions" and method == "GET":
            clients_info = []
            for cli_ws, channels in self.hub._subs.items():
                info = self.online_users.get(cli_ws, {})
                clients_info.append({
                    "user_id":  info.get("user_id", "?"),
                    "username": info.get("username", "?"),
                    "callsign": info.get("callsign", ""),
                    "role":     info.get("role", "?"),
                    "channels": sorted(channels),
                })
            my_uid = user.get("id", "") if user else ""
            my_role = role if user else "?"  # already promoted for the "admin" permission - see the fix near line 1793
            return 200, {
                "ok": True,
                "my_uid": my_uid,
                "my_role": my_role,
                "ft8_rx_enabled": self._ft8_rx_enabled,
                "ft8_rx_owner_uid": self._ft8_rx_owner_uid,
                "clients": clients_info,
            }

        # ── CloudLog / WaveLog API — PER-USER settings ──────────────
        # Every user has their own API keys, URL, and station — saved in
        # the user's profile (users.json), not in the global cfg.
        if p == "/api/cloudlog/config" and method == "GET":
            if not user:
                return 401, {"error": "Brak autoryzacji"}
            u = self.find_user_by_id(user["id"])
            cl = dict((u or {}).get("cloudlog", {}))
            for key in ("apiKeyQso", "apiKeyRadio"):
                if cl.get(key):
                    cl[key] = decrypt_secret(cl[key])
            return 200, cl

        if p == "/api/cloudlog/config" and method == "POST":
            if not user:
                return 401, {"error": "Brak autoryzacji"}
            u = self.find_user_by_id(user["id"])
            if not u:
                return 404, {"error": "Uzytkownik nie istnieje"}
            u["cloudlog"] = {
                "url":          body.get("url", "").strip(),
                "apiKeyQso":    encrypt_secret(body.get("apiKeyQso", "").strip()),
                "apiKeyRadio":  encrypt_secret(body.get("apiKeyRadio", "").strip()),
                "stationId":    int(body.get("stationId", 1)),
                "liveEnabled":  bool(body.get("liveEnabled", False)),
            }
            save_json(USR_F, self.users)
            qso_db.upload_release(u["id"], "cloudlog")
            return 200, {"ok": True}

        if p == "/api/cloudlog/test" and method == "POST":
            if not user:
                return 401, {"error": "Brak autoryzacji"}
            import aiohttp as _aiohttp
            url     = body.get("url", "").rstrip("/")
            api_key = body.get("apiKeyQso", "")
            if not url or not api_key:
                return 400, {"ok": False, "error": "Podaj adres i API Key"}
            # If the user typed an address with /index.php - don't duplicate it
            base = url[:-10].rstrip("/") if url.endswith("/index.php") else url
            try:
                # Cloudlog: API key in the URL, station_info endpoint.
                # (user_info with an X-Auth-Key header DOESN'T EXIST -> 404)
                # Returns the user's list of station profiles.
                async with _aiohttp.ClientSession() as sess:
                    async with sess.get(
                        f"{base}/index.php/api/station_info/{api_key}",
                        timeout=_aiohttp.ClientTimeout(total=8)
                    ) as resp:
                        txt = await resp.text()
                        if resp.status == 200:
                            try:
                                data = await resp.json(content_type=None)
                            except Exception:
                                return 200, {"ok": False,
                                             "error": "Odpowiedz nie jest JSON — "
                                                      "sprawdz adres Cloudloga"}
                            # We expect a list of station profiles
                            if isinstance(data, list) and data:
                                stations = [
                                    {"id": s.get("station_id"),
                                     "name": s.get("station_profile_name", ""),
                                     "callsign": s.get("station_callsign", ""),
                                     "active": bool(s.get("station_active"))}
                                    for s in data
                                ]
                                names = ", ".join(
                                    f"#{s['id']} {s['callsign'] or s['name']}"
                                    for s in stations[:4])
                                return 200, {"ok": True,
                                             "message": f"Połączono. Profile stacji: {names}",
                                             "stations": stations}
                            if isinstance(data, dict) and data.get("status") == "failed":
                                return 200, {"ok": False,
                                             "error": f"Cloudlog: {data.get('reason','błędny klucz')}"}
                            return 200, {"ok": False,
                                         "error": "Brak profili stacji — "
                                                  "utwórz Station Location w Cloudlogu"}
                        elif resp.status in (401, 403):
                            return 200, {"ok": False, "error": "Błędny API Key"}
                        elif resp.status == 404:
                            return 200, {"ok": False,
                                         "error": "404 — sprawdź adres (bez /index.php na końcu), "
                                                  "np. https://log.example.com"}
                        else:
                            return 200, {"ok": False,
                                         "error": f"HTTP {resp.status}: {txt[:60]}"}
            except Exception as e:
                return 200, {"ok": False, "error": str(e)[:80]}

        if p == "/api/cloudlog/radio" and method == "POST":
            # Send the current frequency and mode to CloudLog/WaveLog
            # NOTE: without this, the endpoint took 'url' directly from the
            # body and POSTed it externally with NO authorization at all —
            # the server acting as an open proxy (SSRF) for anyone who hits
            # the server's address, even without a HAMCTRL account.
            # /config and /test already had this check, it was missing here.
            if not user:
                return 401, {"error": "Brak autoryzacji"}
            import aiohttp as _aiohttp
            url       = body.get("url", "").rstrip("/")
            api_key   = body.get("apiKey", "")
            freq      = int(body.get("freq", 0))
            mode      = body.get("mode", "USB")
            station   = int(body.get("stationId", 1))
            if not url or not api_key:
                return 400, {"ok": False, "error": "Brak konfiguracji"}
            base = url[:-10].rstrip("/") if url.endswith("/index.php") else url
            try:
                # Format per the Cloudlog API/Radio documentation:
                # {key, radio, frequency (Hz), mode, timestamp "YYYY/MM/DD HH:MM"}
                # station_id is NOT a field of this endpoint (removed).
                payload = {
                    "key":        api_key,
                    "radio":      "Ham Radio CTRL",
                    "frequency":  str(freq),
                    "mode":       mode,
                    "timestamp":  __import__("datetime").datetime.utcnow().strftime("%Y/%m/%d %H:%M"),
                }
                async with _aiohttp.ClientSession() as sess:
                    async with sess.post(
                        f"{base}/index.php/api/radio",
                        json=payload,
                        headers={"Content-Type": "application/json"},
                        timeout=_aiohttp.ClientTimeout(total=5)
                    ) as resp:
                        return 200, {"ok": resp.status in (200, 201)}
            except Exception as e:
                return 200, {"ok": False, "error": str(e)[:80]}

        if p == "/api/cloudlog/qso" and method == "POST":
            # Send a QSO to CloudLog/WaveLog (ADIF - see qso_to_adif)
            # Same missing-authorization issue as /api/cloudlog/radio above — added.
            if not user:
                return 401, {"error": "Brak autoryzacji"}
            import aiohttp as _aiohttp
            url       = body.get("url", "").rstrip("/")
            api_key   = body.get("apiKey", "")
            station   = body.get("stationId", 1)
            qso       = body.get("qso", {})
            if not url or not api_key or not qso:
                return 400, {"ok": False, "error": "Brak danych QSO lub konfiguracji"}
            base = url[:-10].rstrip("/") if url.endswith("/index.php") else url
            try:
                payload = {
                    "key":                api_key,
                    "station_profile_id": str(station),
                    "type":               "adif",
                    "string":             qso_to_adif(qso),
                }
                async with _aiohttp.ClientSession() as sess:
                    async with sess.post(
                        f"{base}/index.php/api/qso",
                        json=payload,
                        headers={"Content-Type": "application/json",
                                 "Accept": "application/json"},
                        timeout=_aiohttp.ClientTimeout(total=8)
                    ) as resp:
                        txt = await resp.text()
                        if resp.status in (200, 201):
                            try:
                                rdata = await resp.json(content_type=None)
                            except Exception:
                                rdata = {}
                            if isinstance(rdata, dict) and rdata.get("status") == "failed":
                                return 200, {"ok": False,
                                             "error": f"Cloudlog: {rdata.get('reason','?')}"}
                            return 200, {"ok": True}
                        else:
                            return 200, {"ok": False, "error": f"HTTP {resp.status}: {txt[:80]}"}
            except Exception as e:
                return 200, {"ok": False, "error": str(e)[:80]}

        # ── Callbook (QRZ.com / HamQTH.com) — callsign lookup ──────────
        # Each user has their own login credentials (see callbook.py). Done
        # server-side: neither service has CORS, and we don't want passwords in JS.
        if p == "/api/callbook/config" and method == "GET":
            if not user: return 401, {"error": "Brak autoryzacji"}
            u = self.find_user_by_id(user["id"])
            cfg = dict((u or {}).get("callbook", {}))
            for key in ("qrzPassword", "hamqthPassword"):
                if cfg.get(key):
                    cfg[key] = decrypt_secret(cfg[key])
            return 200, cfg

        if p == "/api/callbook/config" and method == "POST":
            if not user: return 401, {"error": "Brak autoryzacji"}
            u = self.find_user_by_id(user["id"])
            if not u: return 404, {"error": "Uzytkownik nie istnieje"}
            u["callbook"] = {
                "qrzUsername":    body.get("qrzUsername", "").strip(),
                "qrzPassword":    encrypt_secret(body.get("qrzPassword", "").strip()),
                "hamqthUsername": body.get("hamqthUsername", "").strip(),
                "hamqthPassword": encrypt_secret(body.get("hamqthPassword", "").strip()),
            }
            save_json(USR_F, self.users)
            return 200, {"ok": True}

        if p == "/api/callbook/test" and method == "POST":
            if not user: return 401, {"error": "Brak autoryzacji"}
            service  = body.get("service", "")
            username = body.get("username", "")
            password = body.get("password", "")
            if service not in ("qrz", "hamqth") or not username or not password:
                return 400, {"ok": False, "error": "Brak danych"}
            res = await callbook.test_connection(service, username, password, uid)
            if not res.get("ok"):
                res["error"] = res.get("error") or "Blad logowania - sprawdz dane"
            return 200, res

        if p == "/api/callbook/lookup" and method == "GET":
            if not user: return 401, {"error": "Brak autoryzacji"}
            call = query.get("call", "")
            if isinstance(call, list): call = call[0] if call else ""
            if not call:
                return 400, {"ok": False, "error": "Brak znaku"}
            u = self.find_user_by_id(uid) or {}
            cb = u.get("callbook", {})
            qrz_creds = ((cb.get("qrzUsername"), decrypt_secret(cb.get("qrzPassword")))
                         if cb.get("qrzUsername") and cb.get("qrzPassword") else None)
            hamqth_creds = ((cb.get("hamqthUsername"), decrypt_secret(cb.get("hamqthPassword")))
                            if cb.get("hamqthUsername") and cb.get("hamqthPassword") else None)
            if not qrz_creds and not hamqth_creds:
                return 200, {"ok": False, "error": "Skonfiguruj QRZ.com lub HamQTH w USTAWIENIACH"}
            res = await callbook.lookup(call, uid, qrz_creds, hamqth_creds)
            if not res:
                return 200, {"ok": False, "error": "Nie znaleziono znaku"}
            return 200, {"ok": True, **res}

        # ── FT8 Timer API ────────────────────────────────────────────────────────
        if p == "/api/ft8timer/global" and method == "GET":
            dur = self.cfg.get("ft8_safety_timer", 6)
            return 200, {"duration_min": dur, "active": True}

        if p == "/api/ft8timer/global" and method == "POST":
            if role != "admin": return 403, {"error": "Tylko admin"}
            dur = max(1, min(60, int(body.get("duration_min", 6))))
            self.cfg["ft8_safety_timer"] = dur
            save_json(CFG_F, self.cfg)
            return 200, {"ok": True, "duration_min": dur}

        # ── QSO Log API ──────────────────────────────────────────────────────────
        is_admin_user = (role == "admin")

        if p == "/api/ft8/alltxt" and method == "GET":
            # Pobranie dziennika ALL.TXT (ft8_all_log.py) - wlasnego; admin
            # moze podac ?user_id= innego operatora.
            target = uid
            if is_admin_user and query.get("user_id"):
                q = query["user_id"]
                target = q[0] if isinstance(q, list) else q
            u_t = self.find_user_by_id(target) or {}
            call = (u_t.get("callsign") or str(target)).replace("/", "_")
            return "export", {
                "body": self._all_log.read(target),
                "content_type": "text/plain",  # bez "; charset" - aiohttp go tu odrzuca (500)
                "filename": f"ALL_{call}_{time.strftime('%Y%m%d')}.TXT",
            }

        if p == "/api/contest" or p.startswith("/api/contest/"):
            try:
                return await self._contest_api(p[len("/api/contest"):].strip("/"), method,
                                               {k: (v[0] if isinstance(v, list) else v) for k, v in query.items()},
                                               body if isinstance(body, dict) else {}, uid, role)
            except ValueError as e:
                return 400, {"ok": False, "error": str(e)}

        if p == "/api/qsolog/worked_before" and method == "GET":
            # Check whether a call has already been worked. Optional: band/mode.
            call = query.get("call", "")
            band = query.get("band", None)
            mode = query.get("mode", None)
            if isinstance(call, list): call = call[0] if call else ""
            if isinstance(band, list): band = band[0] if band else None
            if isinstance(mode, list): mode = mode[0] if mode else None
            result = qso_db.worked_before(uid, call, band, mode)
            return 200, {"ok": True, **result}

        if p == "/api/qsolog/all" and method == "DELETE":
            # FIX (2026-09-03): granular "log" permission (users.json
            # permissions.log, labelled "Log QSO - zapis") was never
            # actually checked anywhere - the QSO log TAB's data-perm="view"
            # just means "visible to every authenticated user, no per-user
            # gate" (it is NOT a real, admin-manageable permission - see
            # auth.js's _REAL_PERM_KEYS), so unchecking "log" for an operator
            # did nothing at all. Applies to every write below
            # (add/edit/delete/bulk-import), not just this one.
            if not self._has_perm(uid, role, "log"):
                return 403, {"error": "Brak uprawnien (log QSO)"}
            target_uid = query.get("user_id") or uid
            if isinstance(target_uid, list): target_uid = target_uid[0]
            # Admin can delete any user's log, a regular user only their own
            if target_uid != uid and not is_admin_user:
                return 403, {"error": "Brak uprawnień"}
            # Deleting thousands of QSOs can take a while - don't block the event loop
            try:
                await self._backup_before("delete")
            except BackupError as _e:
                return 500, {"error": f"Log nie zostal skasowany - nie udalo sie zrobic kopii: {_e}"}
            _log = query.get("log") or ""
            if isinstance(_log, list): _log = _log[0]
            count = await asyncio.to_thread(qso_db.delete_all, target_uid, _log)
            return 200, {"ok": True, "count": count}


        if p == "/api/debug/qso_users" and method == "GET":
            if not is_admin_user: return 403, {}
            conn = qso_db._get_conn()
            rows = conn.execute("SELECT user_id, COUNT(*) as cnt FROM qso GROUP BY user_id").fetchall()
            return 200, {"users": [{"user_id": r[0], "count": r[1]} for r in rows]}

        if p == "/api/qsolog" and method == "GET":
            try:
                # MultiDict — take the first values
                filters = {k: (v[0] if isinstance(v, list) else v)
                           for k, v in query.items()}
                filter_uid = filters.pop("user_id", None) or None
                # The list can return thousands of QSOs - offload to a thread so as not to block
                result = await asyncio.to_thread(
                    qso_db.list_qsos, uid, is_admin=is_admin_user,
                    filter_uid=filter_uid, **filters)
                return 200, result
            except Exception as e:
                import traceback; traceback.print_exc()
                return 500, {"error": str(e)}

        if p == "/api/qsolog/bulk" and method == "POST":
            # Bulk import of many QSOs at once
            if not self._has_perm(uid, role, "log"):
                return 403, {"ok": False, "error": "Brak uprawnien (log QSO)"}
            qsos_list = body.get("qsos", [])
            if not qsos_list:
                return 400, {"ok": False, "error": "Brak QSO"}
            try:
                # STABILITY: an ADIF import with thousands of QSOs takes
                # seconds. Calling it synchronously would FREEZE the event
                # loop - every user would stall, WebSockets would time out.
                # Run it in a thread.
                if len(qsos_list) >= 20:
                    try: await self._backup_before("import", 600)
                    except BackupError as _e: print(f"[backup] before import: {_e}", flush=True)
                result = await asyncio.to_thread(
                    qso_db.add_qsos_bulk, uid, qsos_list)
                return 200, {"ok": True, "inserted": result["inserted"],
                             "skipped": result["skipped"],
                             "duplicates": result.get("duplicates", 0)}
            except Exception as e:
                import traceback; traceback.print_exc()
                return 500, {"ok": False, "error": str(e)}

        if p == "/api/qsolog" and method == "POST":
            # Add a new QSO
            if not self._has_perm(uid, role, "log"):
                return 403, {"ok": False, "error": "Brak uprawnien (log QSO)"}
            try:
                body["source"] = body.get("source", "manual")
                # FIX: my_call (-> ADIF OPERATOR/STATION_CALLSIGN) used to
                # come ONLY from the frontend (S?.callsign, i.e.
                # window.AppState.callsign, set async from /api/auth/me).
                # QSOs logged via the quick-log widget
                # reached CloudLog with NO operator/station callsign at
                # all, even though the user's profile definitely had one
                # set — confirmed by exporting the QSO to ADIF and seeing
                # no STATION_CALLSIGN/OPERATOR tag. Rather than chase the
                # exact frontend timing (some page/reconnect path left
                # AppState.callsign empty while window.CurrentUser was
                # already populated - the two aren't kept in sync the same
                # way), the backend now falls back to the AUTHENTICATED
                # user's own profile callsign whenever the request didn't
                # supply one - this is the actual source of truth anyway.
                if not (body.get("my_call") or "").strip():
                    _u_obj = self.find_user_by_id(uid)
                    body["my_call"] = ((_u_obj or {}).get("callsign")
                                        or user.get("username", ""))
                if (body.get("call") or "").strip() and not (
                        qso_db.valid_date(body.get("qso_date")) and qso_db.valid_time(body.get("time_on"))):
                    raise ValueError("Podaj poprawną datę i godzinę")
                self._contest_fill(uid, body)
                qso = qso_db.add_qso(uid, body)
                if qso.get("duplicate"):        # already there: nothing to send or show again
                    return 200, {"ok": True, "id": qso["id"], "duplicate": True}
                # Push to CloudLog if configured
                self._upload_qso(uid, qso)
                # Live-update the automation mini-log (WSJT-X page) - the
                # same broadcast as on auto-save from the automation (see
                # "QSO SAVED to the log" in _process_auto_qso) - one
                # message type for both save paths (manual and automatic).
                await self._send_user(uid, {"type": "qso_logged", "qso": qso})
                return 200, {"ok": True, "id": qso["id"]}
            except ValueError as e:
                return 400, {"ok": False, "error": str(e)}
            except Exception as e:
                import traceback; traceback.print_exc()
                return 500, {"ok": False, "error": str(e)}

        if p.startswith("/api/deepcw/capture") and method == "POST":
            # Diagnostics: record a dozen or so seconds of audio exactly as
            # it's fed to the model (after resampling and the filter).
            if deepcw_engine is None:
                return 503, {"error": "Silnik DeepCW niedostepny"}
            # Diagnostic recording to disk - not for viewers, and capped so
            # one request can't fill the disk.
            if role == "viewer":
                return 403, {"error": "Brak uprawnien"}
            try:
                _sec = min(max(float(body.get("seconds", 15)), 1.0), 120.0)
            except (TypeError, ValueError):
                _sec = 15.0
            _path = deepcw_engine.start_capture(_sec)
            return 200, {"ok": True, "path": _path, "seconds": _sec}

        if p.startswith("/api/deepcw/capture_file") and method == "GET":
            # Download the recorded file for listening back
            try:
                import pathlib as _pl
                _f = _pl.Path(deepcw_engine._cap_path)
                if not _f.exists():
                    return 404, {"error": "Brak nagrania — najpierw uruchom zapis"}
                return "export", {
                    "body": _f.read_bytes(),
                    "content_type": "audio/wav",
                    "filename": "deepcw_capture.wav",
                }
            except Exception as e:
                return 500, {"error": str(e)}

        if p.startswith("/api/deepcw/download") and method == "POST":
            # Download the ONNX model (~15 MB) from the repository — a
            # network operation that writes to the data directory, so it
            # requires the "server settings" permission (not just the admin role).
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            if deepcw_engine is None:
                return 503, {"error": "Silnik DeepCW niedostepny "
                                      "(brak pakietu onnxruntime)"}
            res = await deepcw_engine.download(broadcast_fn=self.hub.broadcast)
            return (200 if res.get("ok") else 500), res

        if p.startswith("/api/deepcw/engine_status") and method == "GET":
            if deepcw_engine is None:
                return 200, {"hasModel": False, "ready": False,
                             "error": "silnik niedostepny"}
            _st = deepcw_engine.get_status()
            # Whether the decoder is CURRENTLY running on the server (someone has
            # a window open). Lets a freshly-opened/reloaded window sync to the
            # real state instead of always assuming "off" — fixes the mismatch
            # where the server kept decoding but the reopened UI showed nothing.
            _st["running"] = getattr(self, "_cw_task", None) is not None
            _st["viewers"] = len(getattr(self, "_cw_viewers", set()))
            return 200, _st

        if p.startswith("/api/deepcw/known_calls") and method == "GET":
            # Pool of known calls for browser-side HIGHLIGHTING. Fed from
            # FT8 decodes + the QSO log; the frontend adds its own DX
            # cluster spots (each user has their own) and already-worked calls.
            if deepcw_engine is None:
                return 200, {"calls": []}
            try:
                # Add calls from the operator's log (one-off, cheap)
                deepcw_engine.add_known_calls(
                    q["call"] for q in qso_db.worked_calls(uid, is_admin=is_admin_user))
            except Exception:
                pass
            return 200, {"calls": sorted(deepcw_engine._known_calls)}

        if p.startswith("/api/qsolog/calls") and method == "GET":
            # Lightweight list of UNIQUE calls from the log — for marking
            # worked stations in Band Activity. Replaces fetching the full
            # QSO list (capped at 200 entries), which meant older contacts
            # weren't marked as worked.
            try:
                # worked_calls does a SELECT DISTINCT over the whole QSO
                # table — this was blocking the event loop for 100-150ms
                # (found via the looplag detector: the stack pointed at
                # qso_db.worked_calls). The query is offloaded to a thread
                # so SQLite doesn't freeze asyncio (audio, pings).
                # mine=1: only the logged-in operator's own log, also for an
                # admin (new-country badges, newones.js).
                _mine = query.get("mine")
                calls = await asyncio.to_thread(
                    qso_db.worked_calls, uid, is_admin_user and not _mine)
                return 200, {"calls": calls}
            except Exception as e:
                return 500, {"error": str(e)}

        if p == "/api/qsolog/stats" and method == "GET":
            f = {k: (v[0] if isinstance(v, list) else v) for k, v in query.items()}
            f = {k: v for k, v in f.items() if v and k in
                 ("from", "to", "call", "band", "mode", "log", "user_id")}
            filter_uid = f.pop("user_id", None)
            my_grid = (user.get("locator") or self.cfg.get("stationLocator") or LOCATOR or "")
            try:
                return 200, await asyncio.to_thread(
                    qso_db.stats, uid, is_admin_user, filter_uid, my_grid, **f)
            except Exception as e:
                import traceback; traceback.print_exc()
                return 500, {"error": str(e)}

        if p.startswith("/api/qsolog/export") and method == "GET":
            # Export ADIF/CSV/EDI
            # NOTE: query arrives as {key: [value]} (lists). We must
            # extract single values, otherwise fmt=['adi'] != 'adi' and the
            # endpoint returned 400 "Nieznany format". Filters must also be
            # strings, not lists (otherwise export_adif gets the wrong types).
            def _first(v):
                return v[0] if isinstance(v, list) else v
            _raw = {k: _first(v) for k, v in query.items()}
            fmt = _raw.pop("format", "adi")
            # Pass only KNOWN filters into the export - otherwise an
            # unexpected query param (token, cache-buster, user_id vs
            # filter_uid, etc.) flows through **filters into list_qsos and
            # can raise a TypeError -> 500.
            _allowed = {"from", "to", "call", "band", "mode", "log", "filter_uid", "ids"}
            f = {k: v for k, v in _raw.items() if k in _allowed and v}
            # The frontend sends 'user_id' - map it to 'filter_uid' which the backend knows
            if _raw.get("user_id"):
                f["filter_uid"] = _raw["user_id"]
            try:
                if fmt == "adi":
                    content_out = qso_db.export_adif(uid, is_admin=is_admin_user, **f)
                    ct = "application/octet-stream"
                elif fmt == "csv":
                    content_out = qso_db.export_csv(uid, is_admin=is_admin_user, **f)
                    ct = "text/csv"
                else:
                    return 400, {"error": "Nieznany format"}
                # IMPORTANT: we do NOT return an aiohttp Response object
                # here - http_handler does `status, result = await
                # self.api(...)` and unpacks the return value as a tuple
                # (status, result). A Response object isn't a tuple ->
                # ValueError -> 500 (which is why EVERY export used to give
                # a 500, while import worked because it returned a normal
                # tuple). We return a special "export" type that
                # http_handler handles with download headers.
                return "export", {
                    "body": content_out.encode("utf-8"),
                    "content_type": ct,
                    "filename": f"qso_export.{fmt}",
                }
            except Exception as e:
                import traceback
                tb = traceback.format_exc()
                print(f"[export] 500 ERROR fmt={fmt} filters={f}:\n{tb}", flush=True)
                return 500, {"error": str(e)}

        # /api/qsolog/<id>
        qso_id_match = p.startswith("/api/qsolog/") and len(p) > len("/api/qsolog/")
        if qso_id_match:
            qso_id = p[len("/api/qsolog/"):]

            if method == "GET":
                qso = qso_db.get_qso(uid, qso_id, is_admin=is_admin_user)
                if qso: return 200, qso
                return 404, {"error": "QSO nie znalezione"}

            if method == "PUT":
                if not self._has_perm(uid, role, "log"):
                    return 403, {"ok": False, "error": "Brak uprawnien (log QSO)"}
                try:
                    # Same fallback as POST /api/qsolog above - update_qso()
                    # unconditionally overwrites my_call with whatever the
                    # request sends, so an edit from a client with an empty
                    # AppState.callsign would silently WIPE an already-correct
                    # operator field instead of just leaving it as-is.
                    if not (body.get("my_call") or "").strip():
                        _u_obj = self.find_user_by_id(uid)
                        body["my_call"] = ((_u_obj or {}).get("callsign")
                                            or user.get("username", ""))
                    ok = qso_db.update_qso(uid, qso_id, body, is_admin=is_admin_user)
                    return (200, {"ok": True}) if ok else (404, {"error": "QSO nie znalezione"})
                except ValueError as e:
                    return 400, {"ok": False, "error": str(e)}

            if method == "DELETE":
                if not self._has_perm(uid, role, "log"):
                    return 403, {"ok": False, "error": "Brak uprawnien (log QSO)"}
                try:
                    await self._backup_before("delete", 3600)
                except BackupError as _e:
                    return 500, {"error": f"QSO nie zostalo skasowane - nie udalo sie zrobic kopii: {_e}"}
                ok = qso_db.delete_qso(uid, qso_id, is_admin=is_admin_user)
                return (200, {"ok": True}) if ok else (404, {"error": "QSO nie znalezione"})

        if p == "/api/audio/config" and method == "POST":
            # Missing a permission check here was a bug — any logged-in
            # user (even a viewer) could remotely change the whole shared
            # station's audio device and TX Volume (a multiplier also used
            # by the FT8/FT4 encoder, i.e. affecting the real signal on
            # air). Now requires the same "server settings" permission as
            # the rest of this tab.
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            rx = body.get("rxDevice")
            tx = body.get("txDevice")
            br = body.get("bitrate", 24000)
            tv = body.get("txVolume")
            tv_ssb = body.get("txVolumeSsb")
            gain_mode_ssb = body.get("txGainModeSsb")
            if "audio" not in self.cfg: self.cfg["audio"] = {}
            if rx is not None: self.cfg["audio"]["rxDevice"] = rx
            if tx is not None: self.cfg["audio"]["txDevice"] = tx
            if br: self.cfg["audio"]["bitrate"] = int(br)
            if tv is not None:
                if float(tv) != float(self.cfg["audio"].get("txVolume", 4.0)):
                    self.cfg["audio"].pop("txVolumeBand", None)   # the slider applies to all bands again
                self.cfg["audio"]["txVolume"] = float(tv)
                self.audio.cfg = self.cfg["audio"]
            if tv_ssb is not None:
                self.cfg["audio"]["txVolumeSsb"] = float(tv_ssb)
                self.audio.cfg = self.cfg["audio"]
            if gain_mode_ssb in ("manual", "agc"):
                self.cfg["audio"]["txGainModeSsb"] = gain_mode_ssb
                self.audio.cfg = self.cfg["audio"]
            save_json(CFG_F, self.cfg)
            # When Rust is active — send the new devices to ham_audio
            rust = getattr(self, 'rust_audio', None)
            if rust and rust._connected:
                # RESILIENCE TO DIFFERENT CARDS (a product used by many
                # clubs): check whether the selected card EXISTS on the
                # system. When the user picked a card that's now gone
                # (USB unplugged) or a config from a different machine
                # points at a nonexistent card - warn, but don't block
                # (Rust falls back to default_input). Without this, FT8
                # goes silent with no explanation when the configured card doesn't exist.
                try:
                    _devs = await rust.list_devices()
                    _rx_names = [d.get("name","") for d in _devs
                                 if isinstance(d, dict) and d.get("is_input")]
                    _tx_names = [d.get("name","") for d in _devs
                                 if isinstance(d, dict) and not d.get("is_input")]
                    if rx and not any(rx in n or n in rx for n in _rx_names):
                        print(f"[audio] WARNING: RX card '{rx}' doesn't exist on the system "
                              f"(available: {_rx_names}). Rust will use the default.", flush=True)
                        await self.hub.broadcast({"type": "audio_warning",
                            "msg": f"Karta RX '{rx}' niedostepna - uzyto domyslnej"})
                    if tx and not any(tx in n or n in tx for n in _tx_names):
                        print(f"[audio] WARNING: TX card '{tx}' doesn't exist on the system "
                              f"(available: {_tx_names}). Rust will use the default.", flush=True)
                except Exception as _e:
                    print(f"[audio] Can't verify the devices: {_e}", flush=True)
                # HOT-SWAP the device WITHOUT restarting the ham_audio
                # process (requires a Rust build with hot-swap support:
                # audio.rs RX_DEVICE_GEN + main.rs SetRxDevice). Rust
                # reloads just the RX stream on the fly (dropping the old
                # one = clean WASAPI, no phantoms). We do NOT restart the
                # process, so:
                # - no phantom WASAPI devices (the main problem)
                # - FT8 RX does NOT die (the process stays alive, the decoder keeps running)
                # - the browser's Opus decoder does NOT lose sync (continuous stream)
                # - no dead control connection (same process)
                print(f"[audio] Hot-swap devices RX='{rx}' TX='{tx}' (no restart)", flush=True)
                try:
                    if rx is not None:
                        await rust.set_rx_device(rx)
                    if tx is not None:
                        await rust.set_tx_device(tx)
                    if br:
                        await rust._send_ctrl({"cmd": "SetBitrate", "bps": int(br)})
                    print("[audio] Hot-swap OK - Rust reloaded the stream on the fly", flush=True)
                    # ALSO restart the independent Python capture (audio_stream.py's
                    # own PyAudio stream, running in parallel to Rust/cpal) if the RX
                    # device changed - this is the ONLY thing WebRTC RX audio
                    # (webrtc_rx_audio.py, subscribe_rx_pcm) reads from, completely
                    # separate from Rust. Previously only Rust got the new device
                    # here, so a hot-swap silently orphaned WebRTC RX on the OLD
                    # device (still "connecting"/"connected" at the WebRTC level -
                    # ICE/DTLS doesn't care there's no audio - just permanently
                    # silent), while FT8 decode/CI-V kept working fine since those
                    # go through Rust, not this. Symptom: no audio right after a device hot-swap.
                    if rx is not None:
                        try:
                            self.audio.start_rx(device=rx)
                            print(f"[audio] Python RX capture also restarted on '{rx}'", flush=True)
                        except Exception as _e2:
                            print(f"[audio] Python RX capture restart error: {_e2}", flush=True)
                except Exception as _e:
                    print(f"[audio] Hot-swap error: {_e}", flush=True)
                    await self.hub.broadcast({"type": "audio_warning",
                        "msg": "Zmiana karty nie powiodla sie"})
            return 200, {"ok": True, "cfg": self.cfg["audio"]}

        if p == "/api/audio/rx/start" and method == "POST":
            # 2026-11-14: was open to any logged-in user - a viewer could
            # drop the operator's PTT mid-transmission (the safety reset
            # below) or switch the shared RX sound card. The server starts
            # RX audio by itself, so this is a settings action.
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            # Safety: make sure PTT is off before starting audio
            # The IC-7300 can enter TX via DATA VOX when the PC opens the USB audio channel
            if self.rig.ptt:
                print("[audio] SAFETY: resetting PTT before starting RX audio")
                self.rig.ptt = False
                try: await self.rig.set_ptt(False)
                except: pass
                await self.hub.broadcast({"type": "ptt", "ptt": False})
            dev     = body.get("device") or self.cfg.get("audio",{}).get("rxDevice")
            bitrate = body.get("bitrate", 24000)
            ok = self.audio.start_rx(device=dev, bitrate=bitrate)
            if ok: await self.hub.broadcast({"type":"audio_status","rx":True,"device":dev})
            return 200, {"ok":ok,"status":self.audio.get_status()}

        if p == "/api/audio/last_tx" and method == "GET":
            # "How do I sound": the last voice transmission exactly as it
            # went to the radio. Only for whoever holds the TRX (it's
            # their own transmission) or an admin.
            if role != "admin" and not self._user_has_lock(uid):
                return 403, {"error": "Tylko osoba trzymajaca TRX"}
            _wav = self.audio.last_tx_wav() if hasattr(self.audio, "last_tx_wav") else b""
            if not _wav:
                return 404, {"error": "Brak nagrania - najpierw nadaj cos przez PTT"}
            return "export", {"body": _wav, "content_type": "audio/wav",
                              "filename": "ostatnia_relacja.wav"}

        if p == "/api/audio/rx/stop" and method == "POST":
            # Stopping RX audio cuts it for EVERY listener - settings only.
            if not self._has_perm(uid, role, "settings"): return 403, {"error": "Brak uprawnien (ustawienia serwera)"}
            self.audio.stop_rx()
            return 200, {"ok":True}

        return 404, {"error": f"Nieznany endpoint: {method} {p}"}

    # ── WebSocket handler (aiohttp) ────────────────────────────────────────────
    async def ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        # WebSocket with permessage-deflate compression - compresses JSON
        # at the WS frame level. Very good for JSON (3-8x smaller), cost: ~5% CPU.
        # heartbeat=30 - ping/pong every 30s, detects dead connections.
        # compress=9 - zlib max level (best ratio).
        # max_msg_size=8MB - the 4MB default may be too small for waterfall history.
        # NOTE: Opus audio (binary bytes) also goes over this same WS.
        # Compressing already-compressed Opus gives a minimal gain (2-5%)
        # but the cost is small too. The client decides on its own whether
        # to decode (per the permessage-deflate spec).
        # compress=False: WebSocket per-message compression runs synchronously
        # on the event loop for EVERY frame (looplag stack: _send_compressed_
        # frame_sync/compress_sync). Scope + audio + deepcw_text push many
        # frames per second, so even level 1 caused audible audio hitches when
        # the buffer drained. Opus and scope arrays are already compact, so the
        # bandwidth saving was marginal — not worth blocking the loop. Off.
        #
        # SECURITY FIX (found live 2026-09-02 via an unauthenticated probe
        # against the public duckdns deployment): auth used to be checked
        # AFTER ws.prepare() below, with "no/invalid token" silently
        # falling through to role="viewer" instead of being refused. That
        # meant ANY anonymous internet client could open this socket with
        # no token at all and immediately receive the full "init" dump
        # (operator callsign, STATION locator, live freq/mode/PTT, rig
        # audio device names, who else is online) plus every subsequent
        # broadcast (S-meter, waterfall scope frames, rotator position,
        # TX meters) via self.hub.add(ws) below - a live, continuous,
        # unauthenticated surveillance feed of the station, confirmed by
        # directly connecting with no query string at all. Regular WRITE
        # actions were still correctly gated by role checks elsewhere, so
        # this was a confidentiality leak, not a control-takeover - but a
        # real one, and on the public internet, not a lab. Matches how
        # com_bridge_ws_handler already does it correctly (403 before ever
        # upgrading to a WebSocket) - the plain /ws endpoint just never got
        # the same treatment. Auth is now checked and enforced BEFORE
        # ws.prepare() - an invalid/missing token gets a plain HTTP 403,
        # no WebSocket upgrade, no data of any kind sent.
        token = request.rel_url.query.get("token", "")
        user = self._check_pw_ver(jwt_verify(token)) if token else None
        if not user:
            return web.Response(status=403, text="Unauthorized - missing or invalid token")
        role = user.get("role", "viewer")
        uid  = user.get("id", "")
        # FIX: the JWT only ever carries the role from LOGIN time (see the
        # comment at _has_perm) - granting the "admin" GRANULAR permission
        # afterward (Admin panel tab, ADMIN.js "admin" key) made _has_perm()
        # checks pass, but every one of the many plain "role == 'admin'"
        # checks scattered through this file stayed blind to it, since they
        # never looked at permissions at all. Granting someone the admin-panel permission makes them a full admin,
        # not a partial one". Re-reading the live user record here (once,
        # per connection) and promoting role locally is far safer than
        # hunting down every "== admin" check in this file individually.
        u_obj = self.find_user_by_id(uid) or {}
        if role != "admin" and u_obj.get("permissions", {}).get("admin") and not user.get("must_change_password"):
            role = "admin"

        _ws_kwargs = dict(heartbeat=30, compress=False, max_msg_size=8*1024*1024)
        try:
            ws = web.WebSocketResponse(writer_limit=128*1024, **_ws_kwargs)
        except TypeError:
            ws = web.WebSocketResponse(**_ws_kwargs)
        await ws.prepare(request)

        await self.hub.add(ws)

        # Register the user as online
        if user:
            # Client's real IP (X-Forwarded-For only via a local tunnel -
            # same rule as the HTTP login rate limit). Used by the raw
            # rigctl port (hamlib_server.py) to accept control commands from
            # the TRX holder's own address.
            _ws_remote = request.remote or ""
            _ws_xff = request.headers.get("X-Forwarded-For", "")
            _ws_ip = (_ws_xff.split(",")[0].strip()
                      if _ws_xff and _ws_remote in ("127.0.0.1", "::1") else _ws_remote)
            self.online_users[ws] = {
                "ip":       _ws_ip,
                "user_id":  uid,
                "username": user.get("username", ""),
                "callsign": u_obj.get("callsign", user.get("username", "")),
                "locator":  u_obj.get("locator", ""),
                "role":     role,
                "joined_at": time.time(),
            }
            # Notify everyone about the new online user
            _lock_state_join = self._radio_lock_state()
            _lock_state_join.pop("type", None)  # see the comment at init (ws_handler)
            await self.hub.broadcast({
                "type":   "online_update",
                "online": self._online_users_state(),
                **_lock_state_join,
            })

            # Auto-connect the DX Cluster if the user has it enabled
            if self.dxcluster:
                dx_cfg = u_obj.get("dxcluster", {})
                if dx_cfg.get("auto_connect") and dx_cfg.get("host") and dx_cfg.get("login"):
                    # Check whether it's not already connected
                    existing = self.dxcluster.get_client(uid)
                    if not existing or not existing.is_connected():
                        asyncio.ensure_future(self.dxcluster.connect_user(
                            uid, dx_cfg["host"], int(dx_cfg.get("port", 7300)),
                            dx_cfg["login"], decrypt_secret(dx_cfg.get("password", "")), auto=True
                        ))

        try:
            _lock_state = self._radio_lock_state()
            _lock_state.pop("type", None)  # see the comment below — critical fix
            await ws.send_str(json.dumps({
                "type": "init",
                "freq": self.rig.freq, "mode": self.rig.mode,
                "bandwidth": self.rig.bw, "ptt": self.rig.ptt,
                "filterNum": self.rig.filter_num,
                "preamp": self.rig.preamp, "attenuator": self.rig.attenuator,
                "tuner": self.rig.tuner,
                "split": self.rig.split, "freqB": self.rig.freq_b,
                "vfo": getattr(self.rig, "vfo", "VFOA"),
                "callsign": CALLSIGN, "locator": LOCATOR,
                # STATION locator (STATION_LOCATOR from the admin config) —
                # where the antenna physically stands. NOT the logged-in
                # operator's locator: in remote operation each user is
                # somewhere else, but the rotor turns in one place. The
                # azimuth to a correspondent must be computed from the
                # antenna, otherwise a user in a different location would
                # get a bearing computed from the user's own location for
                # an antenna standing somewhere else.
                "stationLocator": (self.cfg.get("stationLocator")
                                   or LOCATOR or "").strip().upper(),
                # OPERATOR locator (from their account) — for FT8 reports/the QSO log
                "operatorLocator": (self.online_users.get(ws, {}).get("locator") or "").strip().upper(),
                "rotators": [r.state() for r in self.rotators],
                "sim": self.rig.sim,
                "connected": self.rig.connected,
                "rigDisconnectedSince": getattr(self.rig, "_disconnected_since", None),
                "rigPowerOn": self._rig_power_on,
                "ovf": getattr(self.rig, "ovf", False),
                "models": self._radio_models(),
                "rigs":   self.cfg.get("rigs", []),
                "modes":  ["USB","LSB","AM","FM","CW","CW-R","RTTY","RTTY-R","USB-D","LSB-D","PKTUSB","PKTLSB"],
                "enabledBands": self.cfg.get("enabledBands", []),
                "enabledModes": self.cfg.get("enabledModes", []),
                "modeFilters":  self.cfg.get("modeFilters", {}),
                # CRITICAL: _radio_lock_state() returns its OWN key
                # "type": "radio_lock_state". Unpacking (**) that dict
                # AFTER "type": "init" in the same dict literal made
                # PYTHON SILENTLY OVERWRITE "type" with "radio_lock_state"
                # — the final message sent to the frontend NEVER had
                # type=="init"! So the 'init' case in ws.js never ran,
                # msg.modes never arrived, and the MODE panel was empty
                # after every fresh connection/refresh. We remove the
                # colliding "type" key from lock_state BEFORE unpacking
                # (see _lock_state.pop("type") above).
                **_lock_state,
                "online": self._online_users_state(),
                "my_uid": uid,
            }))
            # FT8/FT4 automation state (QSO engine) — without this a
            # freshly connected client (new tab, page refresh, reconnect)
            # didn't know the backend's current state and showed the
            # default "IDLE" even though the automation was actually
            # already running a QSO with someone else — the panel showed
            # unrealistic info about what/who we're transmitting to, until
            # the next decode arrived and triggered a broadcast.
            await ws.send_str(json.dumps({
                "type": "auto_seq_status",
                "enabled": self._auto_seq_enabled,
                "state": self._qso_engine.state,
                "partner": self._qso_engine.partner_call,
                "cqCalling": bool(self._cq_calling),
                # FIX: _ft8_operator_present
                # is set False by "ft8_timer_expired" (the Tx Watchdog) and
                # only ever set back True by an explicit "ft8_timer_confirm"
                # from a client. FT8Timer's "expired, waiting for
                # confirmation" state is 100% local JS module state - if the
                # WS reconnects (page reload, network blip, laptop
                # sleep/wake) BEFORE the operator clicks confirm, the
                # frontend comes back with a fresh, un-expired timer showing
                # nothing wrong, while the backend silently ignores every
                # automatic reply forever (manual ft8_start_auto_qso never
                # checked this flag, so clicking a row kept working - hence
                # "works only manually"). Included here so a freshly
                # (re)connected client can immediately re-show the confirm
                # prompt instead of hiding a state the backend never forgot.
                "operatorPresent": self._ft8_operator_present,
            }))
            await ws.send_str(json.dumps({
                "type": "ft8_fake_split_status",
                "enabled": self._fake_split_enabled,
                "targetHz": 1500,
            }))
            # FT8 RX on/off state - same reasoning as auto_seq_status above:
            # a freshly (re)connected client used to default its own RX
            # button/watchdog to "off" regardless of the real backend
            # state (which persists across reconnects and can also be
            # true because a DIFFERENT session turned it on, or false
            # because the idle watchdog auto-stopped it - see
            # _stop_wsjtx_auto). The broadcast this mirrors already
            # existed for every OTHER connected client; this just also
            # covers the client that is (re)connecting right now.
            await ws.send_str(json.dumps({
                "type": "ft8_rx_status",
                "enabled": self._ft8_rx_enabled,
            }))
            for _m in ({"type": "ft8_decode_mode", "mode": self._ft8_decode_mode},
                       {"type": "ft8_tx_period", "period": self._ft8_tx_period},
                       {"type": "ft8_rx_freq", "freqHz": self._ft8_rx_freq_hz},
                       {"type": "ft8_tx_freq", "freqHz": self._ft8_tx_freq_hz, "frozen": self._ft8_tx_frozen}):
                await ws.send_json(_m)
            # Chat history - session-only (self._chat_history is an
            # in-memory ring buffer, see the chat_send handler below), so
            # a freshly (re)connected client needs this snapshot to see
            # anything said before they joined/reloaded - same pattern as
            # the other init-time snapshots above.
            await ws.send_str(json.dumps({
                "type": "chat_init",
                "history": self._chat_history,
            }))
            await ws.send_str(json.dumps(self._rig_ui_state()))
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    data = msg.data
                    if data and len(data) > 1 and data[0] == 0xA2:
                        # SECURITY (2026-11-14): TX audio had no gate at all -
                        # any logged-in client (even a viewer) could push
                        # audio into the radio's TX input and have it mixed
                        # into the operator's transmission. Same rule as
                        # ptt/webrtc_tx_on in _ws_msg: lock holder.
                        if role == "viewer" or not self._user_has_lock(uid):
                            continue
                        if not self.audio.tx_active:
                            dev = self.cfg.get("audio", {}).get("txDevice")
                            self.audio.start_tx(device=dev)
                            print(f"[audio] TX auto-start dev={dev}")
                        await self.audio.feed_tx(data[1:])
                        self.touch_activity(uid)
                    elif data and len(data) > 5 and data[0] == 0xC1:
                        # DeepCW: [0xC1][src_rate 4B LE][PCM float32]
                        # The decoder only runs while the browser is
                        # SENDING audio (the CW panel is open) — closing
                        # the panel = zero CPU.
                        try:
                            import struct as _st
                            _sr = _st.unpack_from("<I", data, 1)[0]
                            _pcm = np.frombuffer(data[5:], dtype=np.float32)
                            if deepcw_engine is not None:
                                await deepcw_engine.feed(
                                    _pcm, _sr, broadcast_fn=self.hub.broadcast)
                        except Exception as _e:
                            print(f"[deepcw] feed error: {_e}", flush=True)
                elif msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                        t = data.get("type","")
                        print(f"[ws] TEXT t={t!r}", flush=True)
                        if t == "audio_start":
                            # Audio goes directly through the Rust WSS — Python doesn't proxy it
                            await ws.send_str(json.dumps({"type":"audio_ready","status":{"running":True,"rust":True}}))
                        elif t == "audio_stop":
                            pass  # audio goes directly over the Rust WS, nothing for Python to release
                        else:
                            # Touch activity on any real operator action — an
                            # EXCLUDE list, not an include list. FIX: this
                            # used to be a hand-picked whitelist of ~12
                            # message types (freq/mode/ptt/rig_slider/...)
                            # that only covered plain radio-control actions.
                            # It never got extended when the FT8 panel grew
                            # its own message types (ft8_qsy, ft8_tx,
                            # ft8_start_auto_qso, ft8_toggle_auto_seq, chat_send,
                            # ...) — so a user actively running the FT8
                            # automation (CQ, answering callers, clicking
                            # bands) never touched last_activity at all.
                            # last_activity then stayed frozen at whatever
                            # _lock_radio() set it to on acquisition, so the
                            # idle watchdog (_radio_lock_watchdog) effectively
                            # measured "time since PRZEJMIJ TRX", not real
                            # idleness. Only
                            # exclude messages that fire on their own
                            # (automatic, not user-driven): 'ping' (client
                            # heartbeat, every 30s) and 'subscribe' (sent
                            # once on connect/reconnect).
                            if t not in ("ping", "subscribe", "ptt_keep", "freq_get"):
                                self.touch_activity(uid)
                            await self._ws_msg(data, ws, role)
                    except Exception as e:
                        print(f"[ws] {e}")
                elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                    break
        except Exception as e:
            print(f"[ws] connection error: {e}", flush=True)
        finally:
            await self.hub.remove(ws)
            # Stop TRACKING (but do NOT close) any WebRTC RX audio sender
            # this client had open. The old code called _rx_sender.close()
            # here, on the theory that a lost connection = the client is
            # gone. WRONG: the control WS ('ws', this connection) and the
            # RX WebRTC media connection are two SEPARATE peer connections
            # - only signaling (webrtc_rx_start/answer/ice) goes over the
            # control WS, the actual audio stream is its own independent
            # WebRTC/UDP path once established. On a real remote link the
            # control WS reconnects on its own periodically (ordinary
            # network jitter, unrelated to whether audio itself is
            # healthy) - closing RX audio every single time this happened
            # meant that audio never started (confirmed in the
            # log: "close() called from ws_handler", not from an actual
            # WebRTC failure - recv() had 1000+ successful calls with zero
            # errors right before being killed). The old WS-based RX audio
            # path never had this problem because it was ALWAYS a fully
            # separate connection to ham_audio.exe, with no such coupling.
            # A genuinely abandoned connection (the browser tab really
            # closed, no reconnect ever comes) still gets cleaned up - its
            # own WebRTCAudioSender.on_state_change transitions to 'failed'
            # once WebRTC's own ICE consent-freshness checks detect the
            # peer is truly gone, and closes itself independently of this
            # bookkeeping dict.
            _rx = self._webrtc_rx_senders.pop(ws, None)
            if _rx and _rx.unanswered:      # its answer can no longer arrive
                asyncio.ensure_future(_rx.close())
            # Remove from the online list and notify the others
            self.online_users.pop(ws, None)
            self.radio_requests.pop(uid, None)
            # Check whether the user has another active WS (e.g. open in
            # another tab/laptop+phone). If YES - don't stop WSJT-X or
            # release the radio (since they're still online).
            still_online = any(u.get("user_id") == uid for u in self.online_users.values())
            # FIX: this used to release the radio / stop FT8 the
            # INSTANT the user's last WS dropped. The control WS drops and
            # reconnects on its own on ordinary network jitter (see the
            # WebRTC comment above - the screenshot showed exactly such a
            # Disconnected -> Connected a second apart), so a 1-second blip
            # took the radio away from an operator who never left. Now the
            # release waits a grace period and is skipped if they're back.
            if uid and not still_online and (
                    self.radio_lock["user_id"] == uid or uid == self._ft8_rx_owner_uid
                    or uid == self._autoqso_uid):
                asyncio.ensure_future(self._release_after_disconnect_grace(uid))
            # CW decoder viewer cleanup: a disconnect (logout, closed tab) must
            # drop this client from the viewer set, exactly like closing the
            # window. If it was the last viewer, stop the decoder so the server
            # doesn't keep decoding (and printing to CMD) with nobody watching —
            # this is the "server keeps decoding after logout" bug.
            if hasattr(self, "_cw_viewers") and ws in self._cw_viewers:
                self._cw_viewers.discard(ws)
                if not self._cw_viewers:
                    _cwt = getattr(self, "_cw_task", None)
                    if _cwt:
                        _cwt.cancel()
                        self._cw_task = None
                    if self.audio:
                        self.audio.cw_rx_enabled = False
                    if deepcw_engine is not None:
                        deepcw_engine.reset()
                    print("[deepcw] decoder disabled (last viewer disconnected)",
                          flush=True)

            _lock_state_disconnect = self._radio_lock_state()
            _lock_state_disconnect.pop("type", None)  # see the comment at init (ws_handler)
            await self.hub.broadcast({
                "type":   "online_update",
                "online": self._online_users_state(),
                **_lock_state_disconnect,
            })
        return ws


    async def _release_after_disconnect_grace(self, uid, grace_s: float = 60.0):
        """Release the radio / stop FT8 for a user whose LAST WS dropped -
        but only if they haven't reconnected within grace_s (see the
        comment at the call site in ws_handler's finally block)."""
        await asyncio.sleep(grace_s)
        if any(u.get("user_id") == uid for u in self.online_users.values()):
            print(f"[radio_lock] uid={uid!r} reconnected within {grace_s:.0f}s "
                  f"- keeping the radio/FT8", flush=True)
            return
        if self.radio_lock["user_id"] == uid:
            print(f"[radio_lock] uid={uid!r} gone for {grace_s:.0f}s - releasing the radio",
                  flush=True)
            self._release_radio("rozlaczenie")  # also stops WSJT-X if they were the owner
            _st = self._radio_lock_state()
            _st.pop("type", None)
            await self.hub.broadcast({"type": "online_update",
                                      "online": self._online_users_state(), **_st})
        elif uid == self._ft8_rx_owner_uid and self._ft8_rx_enabled:
            await self._stop_wsjtx_auto("rozłączenie sesji")
        # Whatever is left of it, also when the TRX was given up before.
        await self._stop_unattended_tx(uid)

    async def com_bridge_ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        """
        WebSocket endpoint /ws/com-bridge - for Windows EXE clients.

        Authorization: Bearer token in the query string (?token=...) OR in
        the Sec-WebSocket-Protocol header as 'bearer,<token>' (WS doesn't
        allow a standard Authorization header).

        After authorization, control is handed to ComBridgeWs.handle_client(),
        which handles the protocol (hello/data/ping/etc).
        """
        # Authorization - token from the query string
        token = request.query.get('token', '')
        if not token:
            # Alternative: Sec-WebSocket-Protocol 'bearer,<token>'
            protos = request.headers.get('Sec-WebSocket-Protocol', '').split(',')
            protos = [p.strip() for p in protos]
            if len(protos) >= 2 and protos[0] == 'bearer':
                token = protos[1]

        user = self._verify_token(token) if token else None
        if not user:
            return web.Response(status=403, text="Unauthorized - missing or invalid token")

        # ── VIEWER HAS NO ACCESS TO THE BRIDGES ─────────────
        # A viewer uses ONLY the web UI (where they can change freq with
        # the lock, but not transmit). External CAT apps (CW Skimmer, HRD,
        # Logger32) via the COM Bridge are reserved for operators and the
        # admin. A viewer trying to connect gets refused - no ports are created for them.
        _role = user.get('role', 'viewer')
        if _role != 'admin':
            _u_obj_bridge = self.find_user_by_id(user.get('id', '')) or {}
            if _u_obj_bridge.get('permissions', {}).get('admin') and not user.get('must_change_password'):
                _role = 'admin'
        if _role == 'viewer':
            print(f"[com_bridge_ws] REFUSED viewer "
                  f"{user.get('username','?')} (id={user.get('id','?')}) - "
                  f"bridges are for operators/admin only", flush=True)
            return web.Response(
                status=403,
                text="COM Bridge access is for operators only. "
                     "As a viewer, use the web panel."
            )

        # Get this user's port config from users.json
        # The JWT payload uses 'id' (consistent with the rest of the code)
        user_id = user.get('id') or user.get('user_id', '')
        user_full = next((u for u in self.users if u.get('id') == user_id), {})
        # FIXED 2 CI-V PORTS FOR ALL USERS.
        # Every user gets exactly 2 CI-V ports (for CW Skimmer + HRD, or
        # any two CAT apps). There's no per-user configuration - the
        # section in the web UI is informational only. CI-V addresses
        # (E1, E2) are assigned automatically in build_assignments.
        com_config = [
            {'service': 'civ', 'baud': 19200},
            {'service': 'civ', 'baud': 19200},
        ]

        # compress=False because permessage-deflate corrupts small CI-V
        # messages (10-byte frames). Traffic is small (~a few hundred
        # B/s), compression is unnecessary and could break communication.
        ws = web.WebSocketResponse(heartbeat=30, compress=False)
        await ws.prepare(request)

        # Delegate to ComBridgeWs - it holds the client state, protocol,
        # rate limiting, validation.
        try:
            await self.com_bridge_ws.handle_client(ws, user, com_config)
        except Exception as e:
            print(f"[com_bridge_ws] handle_client error: {e}")
        finally:
            if not ws.closed:
                await ws.close()
        return ws

    def _verify_token(self, token: str) -> dict:
        """
        Verifies a JWT token and returns the user data, or None.
        Used in com_bridge_ws_handler (since a plain WS has no Bearer header).
        Returns a dict compatible with the rest of the code: {id, callsign, role}.
        """
        if not token:
            return None
        try:
            payload = self._check_pw_ver(jwt_verify(token))
            if not payload:
                return None
            # The JWT payload uses 'id' (see webapp:1300 - jwt_sign({"id": u["id"], ...}))
            uid = payload.get('id') or payload.get('user_id') or payload.get('sub')
            u = next((x for x in self.users if x.get('id') == uid), None)
            if not u:
                return None
            return {
                'id':       u.get('id'),
                'user_id':  u.get('id'),  # alias for compatibility
                'callsign': u.get('callsign', ''),
                # From _check_pw_ver - already the live role, downgraded to
                # viewer while an admin is still on the default password.
                'role':     payload.get('role', 'viewer'),
                'must_change_password': payload.get('must_change_password', False),
            }
        except Exception as e:
            print(f"[com_bridge_ws] token verification error: {e}")
            return None

    async def hamlib_ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        """
        WebSocket endpoint /hamlib — Hamlib TCP tunnel for remote WSJT-X.
        The client (wsjtx_bridge.py) connects here instead of directly to port 4532.
        Hamlib commands arrive as WS text, responses go back as WS text.

        SECURITY FIX (found live 2026-09-02, same audit as ws_handler):
        this endpoint had NO authentication at all - anyone on the internet
        could open it with no token. HamlibSession._can_control() only
        gates WRITE commands (SET_FREQ/SET_MODE/SET_PTT) behind "is
        radio_lock currently held by ANYONE", not "is THIS connection the
        actual lock holder" - so while the legitimate operator is actively
        using the radio (the normal case, not an edge case), an anonymous
        client here could inject real control commands and key the radio,
        confirmed live: the handshake alone succeeds with zero auth
        (deliberately did NOT send an actual Hamlib command in the live
        test - the operator held the lock at the time, so it would have
        actually gone through). Now requires the same ?token= a logged-in
        session already has, and refuses viewer role - matching
        com_bridge_ws_handler's existing, correct pattern for the other
        external-CAT-software bridge.
        """
        token = request.query.get('token', '')
        user = self._verify_token(token) if token else None
        if not user:
            return web.Response(status=403, text="Unauthorized - missing or invalid token")
        _role = user.get('role', 'viewer')
        if _role != 'admin':
            _u_obj_hl = self.find_user_by_id(user.get('id', '')) or {}
            if _u_obj_hl.get('permissions', {}).get('admin') and not user.get('must_change_password'):
                _role = 'admin'
        if _role == 'viewer':
            return web.Response(
                status=403,
                text="Hamlib bridge access is for operators/admin only. "
                     "As a viewer, use the web panel.")

        ws = web.WebSocketResponse(heartbeat=30, compress=9)
        await ws.prepare(request)
        peer = request.remote
        print(f"[hamlib-ws] WSJT-X bridge connected: {peer} (user={user.get('username','?')})")

        from hamlib_server import HamlibSession

        # Build a "virtual" reader/writer for HamlibSession
        # using asyncio queues instead of TCP
        cmd_queue  = asyncio.Queue()
        resp_queue = asyncio.Queue()

        class WSReader:
            async def readline(self):
                line = await cmd_queue.get()
                return (line + '\n').encode()

        class WSWriter:
            def get_extra_info(self, key):
                return peer if key == 'peername' else None
            def write(self, data): pass
            async def drain(self): pass
            def close(self): pass

        # Run HamlibSession in a separate task
        session = HamlibSession(self.rig, self.hub, WSReader(), WSWriter(),
                                "ws-bridge", app=self, authenticated=True)

        async def session_loop():
            try:
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        cmd = msg.data.strip()
                        if not cmd:
                            continue
                        # Process the command and reply over WS
                        response = await session._handle(cmd)
                        await ws.send_str(response)
                    elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                        break
            except Exception as e:
                print(f"[hamlib-ws] Error: {e}")
            finally:
                print(f"[hamlib-ws] Disconnected: {peer}")

        await session_loop()
        return ws



    def _current_rig_id(self) -> str:
        """ID of the currently connected radio in config.json['rigs'] (or '0' if none)."""
        rigs = self.cfg.get("rigs") or []
        model = str(getattr(self.rig, "model", ""))
        for r in rigs:
            if str(r.get("model", "")) == model:
                return str(r.get("id", "0"))
        return str(rigs[0].get("id", "0")) if rigs else "0"

    def _get_enabled_features(self, rig_id: str) -> dict:
        """The admin whitelist for the given radio from config.json (or the default)."""
        rigs = self.cfg.get("rigs") or []
        for r in rigs:
            if str(r.get("id", "")) == str(rig_id):
                ef = r.get("enabledFeatures")
                if ef:
                    return ef
        return default_enabled_features()

    def _get_enabled_dynamic(self, rig_id: str) -> dict:
        """The admin whitelist for dynamic actions/sliders (per dynamic_id)."""
        rigs = self.cfg.get("rigs") or []
        for r in rigs:
            if str(r.get("id", "")) == str(rig_id):
                return r.get("enabledDynamic") or {}
        return {}

    async def _get_rig_features(self, role: str) -> dict:
        """
        GET /api/rig/features
        - admin: full list (static features + dynamic actions/sliders)
                 with capabilities/enabled/effective (for the admin panel)
        - viewer/operator: only effective (static) + allowed dynamic ones
        """
        try:
            capabilities = await self.rig.get_capabilities()
        except Exception as e:
            print(f"[features] get_capabilities error: {e}")
            capabilities = {"actions": [], "sliders": [], "raw_caps": {}}

        # Compatibility: if get_capabilities returned the old format (a flat bool dict)
        if "raw_caps" not in capabilities and "actions" not in capabilities:
            capabilities = {"actions": [], "sliders": [], "raw_caps": capabilities}

        rig_id = self._current_rig_id()
        enabled = self._get_enabled_features(rig_id)
        enabled_dyn = self._get_enabled_dynamic(rig_id)

        if role == "admin":
            return {
                "ok": True,
                "rigId": rig_id,
                "model": getattr(self.rig, "model", ""),
                "sim": self.rig.sim,
                "features": features_for_admin(capabilities, enabled),
                "dynamic": dynamic_for_admin(capabilities, enabled_dyn),
            }
        else:
            eff = effective_features(capabilities, enabled)
            active = [
                {"id": f["id"], "label": f["label"], "icon": f["icon"], "group": f["group"]}
                for f in FEATURES if eff.get(f["id"])
            ]
            dyn = effective_dynamic(capabilities, enabled_dyn)
            return {"ok": True, "rigId": rig_id, "active": active,
                    "actions": dyn["actions"], "sliders": dyn["sliders"]}

    async def _set_rig_features(self, body: dict) -> dict:
        """
        POST /api/rig/features
        body: {rigId?: str, enabledFeatures?: {feature_id: bool},
               enabledDynamic?: {dynamic_id: bool}}
        Admin-only — saves the whitelists to config.json['rigs'][i].
        """
        rig_id = str(body.get("rigId") or self._current_rig_id())
        new_enabled     = body.get("enabledFeatures") or {}
        new_enabled_dyn = body.get("enabledDynamic") or {}

        # Validate the static ones — only known feature_ids
        known_ids = {f["id"] for f in FEATURES}
        new_enabled = {k: bool(v) for k, v in new_enabled.items() if k in known_ids}
        # Dynamic: only validate the type (bool), ids are dynamic so we don't filter them
        new_enabled_dyn = {k: bool(v) for k, v in new_enabled_dyn.items()}

        if not self.cfg.get("rigs"):
            self.cfg["rigs"] = []
        rigs = self.cfg["rigs"]
        found = False
        for r in rigs:
            if str(r.get("id", "")) == rig_id:
                merged = dict(r.get("enabledFeatures") or default_enabled_features())
                merged.update(new_enabled)
                r["enabledFeatures"] = merged

                merged_dyn = dict(r.get("enabledDynamic") or {})
                merged_dyn.update(new_enabled_dyn)
                r["enabledDynamic"] = merged_dyn
                found = True
                break
        if not found and rigs:
            merged = dict(rigs[0].get("enabledFeatures") or default_enabled_features())
            merged.update(new_enabled)
            rigs[0]["enabledFeatures"] = merged

            merged_dyn = dict(rigs[0].get("enabledDynamic") or {})
            merged_dyn.update(new_enabled_dyn)
            rigs[0]["enabledDynamic"] = merged_dyn
            rig_id = str(rigs[0].get("id", "0"))

        save_json(CFG_F, self.cfg)
        print(f"[features] admin saved enabledFeatures for rig={rig_id}: "
              f"{new_enabled} | enabledDynamic: {new_enabled_dyn}")

        # Broadcast the new effective set to all clients (the panel will refresh)
        try:
            capabilities = await self.rig.get_capabilities()
        except Exception:
            capabilities = {"actions": [], "sliders": [], "raw_caps": {}}
        if "raw_caps" not in capabilities and "actions" not in capabilities:
            capabilities = {"actions": [], "sliders": [], "raw_caps": capabilities}

        enabled     = self._get_enabled_features(rig_id)
        enabled_dyn = self._get_enabled_dynamic(rig_id)
        eff = effective_features(capabilities, enabled)
        active = [
            {"id": f["id"], "label": f["label"], "icon": f["icon"], "group": f["group"]}
            for f in FEATURES if eff.get(f["id"])
        ]
        dyn = effective_dynamic(capabilities, enabled_dyn)
        await self.hub.broadcast({"type": "rig_features", "rigId": rig_id,
                                   "active": active,
                                   "actions": dyn["actions"], "sliders": dyn["sliders"]})

        return {"ok": True, "rigId": rig_id,
                "enabledFeatures": self._get_enabled_features(rig_id),
                "enabledDynamic": self._get_enabled_dynamic(rig_id)}

    # ── Contests (rules and scoring: contest.py, storage: qso_db.py) ─────
    def _countries(self):
        """Country lookup, rebuilt when the weekly list changes."""
        have = getattr(self, "_cc", None)
        if not have or have[0] != self._cty.version:
            have = self._cc = (self._cty.version, contest.Countries(cty_update.load(self._cty.path)[1]))
        return have[1]

    @staticmethod
    def _next_serial(rules: dict, qsos: list, band: str, sent: dict | None = None) -> int:
        """Number to send now (0 = this contest has none). sent = highest
        numbers of deleted contacts per band."""
        if not rules["serial"]:
            return 0
        nums = [int(q["stx"]) for q in qsos if str(q["stx"]).isdigit()
                and (rules["serial"] == "all" or q["band"].lower() == band.lower())]
        nums += [n for b, n in (sent or {}).items() if rules["serial"] == "all" or b == band.lower()]
        return max(nums, default=0) + 1

    def _grid_contest(self, uid) -> bool:
        """The operator's open contest exchanges locators and covers this band."""
        try:
            s = qso_db.contest_get(uid) if uid else None
            return bool(s and not s["ended"] and contest.grid_exchange(s["def"]) and "DG" in s["def"]["modes"]
                        and (self._get_band_for_freq(int(self.rig.freq or 0)) or "").lower() in s["def"]["bands"])
        except Exception as e:      # a normal QSO is better than none
            print(f"[contest] {e}", flush=True)
            return False

    def _contest_fill(self, uid, body: dict):
        """A QSO sent for a contest: check whose contest it is and complete it."""
        cid = str(body.get("contest_id") or "")
        if cid == "auto":
            # The open contest, if its rules cover this band and mode
            s = qso_db.contest_get(uid)
            cid = s["id"] if s and not s["ended"] and str(body.get("band") or "").lower() in s["def"]["bands"] \
                and contest.mode_class(body.get("mode")) in s["def"]["modes"] else ""
        if not cid:
            for k in ("contest_id", "contest", "stx", "srx", "exch"):
                body.pop(k, None)
            return
        s = qso_db.contest_get(uid, cid)
        if not s:
            raise ValueError("Nie ma takich zawodow")
        rules = s["def"]
        body["contest_id"] = s["id"]
        body["contest"] = rules["cabrillo"] or rules.get("en") or rules["name"]
        body["my_call"], body["my_gridsquare"] = s["call"], s["grid"]
        ex = body.get("exch") if isinstance(body.get("exch"), dict) else {}
        body["exch"] = {f["k"]: str(ex[f["k"]]).strip().upper()[:20] for f in rules["fields"]
                        if ex.get(f["k"]) and f["k"] not in ("rst", "nr", "loc")}
        if rules["serial"] and not str(body.get("stx") or "").strip():
            body["stx"] = self._next_serial(rules, qso_db.contest_qsos(uid, cid), str(body.get("band") or ""), s["nrs"])

    def _contest_state(self, uid, s: dict, band: str = "", last: int = 50) -> dict:
        qsos = qso_db.contest_qsos(uid, s["id"])
        sc = contest.score(s["def"], qsos, s["call"], s["grid"], self._countries(), s["my"])
        per = sc.pop("per_qso")
        return {**{k: s[k] for k in ("id", "name", "def", "call", "grid", "my", "station", "started", "ended")},
                "score": sc, "next": self._next_serial(s["def"], qsos, band, s["nrs"]),
                "last": [{**{k: q[k] for k in ("id", "call", "band", "mode", "qso_date", "time_on", "rst_sent", "rst_rcvd",
                                               "stx", "srx", "gridsquare", "exch")}, **r,
                          "sent": contest.sent_exchange(s["def"], q, s["my"]), "rcvd": contest.rcvd_exchange(s["def"], q)}
                         for q, r in list(zip(qsos, per))[-last:][::-1]]}

    async def _contest_api(self, what, method, query, body, uid, role):
        def text(k, n=60):
            return re.sub(r"[\x00-\x1f<>]", "", str(body.get(k) or "")).strip()[:n]

        def values(k):
            v = body.get(k)
            return {str(a)[:20]: re.sub(r"[\x00-\x1f<>]", " ", str(b)).strip()[:400]
                    for a, b in list(v.items())[:40]} if isinstance(v, dict) else {}

        if method == "GET" and what == "":
            return 200, {"active": (qso_db.contest_get(uid) or {}).get("id", ""),
                         "contests": qso_db.contest_list(uid),
                         "templates": CONTEST_TEMPLATES, "own": qso_db.tpl_list(uid)}
        if method == "GET":
            s = await asyncio.to_thread(qso_db.contest_get, uid, query.get("id", ""))
            if not s:
                return 404, {"error": "Nie ma takich zawodow"}
            if what == "state":
                return 200, await asyncio.to_thread(self._contest_state, uid, s, query.get("band", ""),
                                                    0 if query.get("all") else 50)
            if what == "check":
                # What a contact with this station would give now
                q = {"call": query.get("call", "").strip().upper(), "band": query.get("band", ""),
                     "mode": query.get("mode", ""), "rst_rcvd": "599", "srx": query.get("nr", ""),
                     "gridsquare": query.get("loc", ""),
                     "exch": {k: query.get(k, "") for k in ("zone", "itu", "state", "text")}}
                qsos = await asyncio.to_thread(qso_db.contest_qsos, uid, s["id"])
                # Zones: as received from this station before, or the usual ones
                fill = contest.zone_guess(s["def"], q["call"], self._countries())
                for x in qsos:
                    if contest.base_call(x["call"]) == contest.base_call(q["call"]):
                        fill.update({k: x["exch"][k] for k in fill if x["exch"].get(k)})
                for k, v in fill.items():
                    q["exch"][k] = q["exch"][k] or v
                r = contest.score(s["def"], qsos + [q], s["call"], s["grid"], self._countries(), s["my"])["per_qso"][-1]
                ent = self._countries().get(q["call"])
                key = contest.dupe_key(s["def"], q)
                before = [{k: x[k] for k in ("band", "mode", "qso_date", "time_on", "stx", "srx", "gridsquare", "exch")}
                          for x in qsos if contest.base_call(x["call"]) == contest.base_call(q["call"])][-5:]
                return 200, {**r, "fill": fill, "dupe": any(contest.dupe_key(s["def"], x) == key for x in qsos),
                             "country": ent[0] if ent else "", "before": before}
            if what == "export":
                qsos = await asyncio.to_thread(qso_db.contest_qsos, uid, s["id"])
                # Entered on one or three bands: only those count for the score
                on, fmt = contest.entry_bands(s["station"]), query.get("format", "")
                sc = contest.score(s["def"], [q for q in qsos if fmt == "edi" or not on or contest.cat_band(q["band"].lower()) in on],
                                   s["call"], s["grid"], self._countries(), s["my"])
                year = (qsos[0]["qso_date"] if qsos else s["started"])[:4]
                name = f"{s['call'].replace('/', '-')}_{contest.file_id(s['def'])}_{year}"
                band = query.get("band", "").lower()
                if fmt == "cbr":
                    out = contest.cabrillo(s["def"], s, qsos, sc, (self._countries().get(s["call"]) or ("",))[0])
                elif fmt == "edi" and contest.BANDS.get(band, ("",))[0]:
                    out, name = contest.edi(s["def"], s, qsos, sc, band), f"{name}_{band}"
                elif fmt == "adi":
                    out = await asyncio.to_thread(qso_db.export_adif, uid, log=s["id"], dir="asc",
                                                  contest=contest.adif_info(s["def"], s, qsos, sc))
                else:
                    return 400, {"error": "Nieznany format"}
                return "export", {"body": out.encode("utf-8"), "content_type": "text/plain", "filename": f"{name}.{fmt}"}

        if method == "POST":
            if not self._has_perm(uid, role, "log"):
                return 403, {"ok": False, "error": "Brak uprawnien (log QSO)"}
            act, cid = body.get("action"), str(body.get("id") or "")
            if act == "start":
                rules = contest.check_def(body.get("def"))
                call, grid = text("call", 15).upper(), text("grid", 10).upper()
                if not re.fullmatch(r"[A-Z0-9/]{3,15}", call):
                    raise ValueError("Podaj swoj znak")
                if grid and not contest.grid_pos(grid):
                    raise ValueError("Niepoprawny lokator")
                last = qso_db.contest_list(uid)      # station data: as in the previous contest
                station = values("station") or (qso_db.contest_get(uid, last[0]["id"])["station"] if last else {})
                for k in ("cat_band", "cat_mode", "cat_overlay", "cat_time", "cat_lines"):    # these differ between contests
                    station.pop(k, None)
                cid = qso_db.contest_add(uid, text("name") or rules["name"], rules, call, grid,
                                         {k.upper(): v.upper() for k, v in values("my").items()}, station)
                return 200, {"ok": True, "id": cid}
            if act == "categories":                  # lines for these station data, nothing is saved
                s = qso_db.contest_get(uid, cid)
                if not s:
                    return 404, {"ok": False, "error": "Nie ma takich zawodow"}
                return 200, {"ok": True, "lines": [f"{k}: {v}" for k, v in contest.categories(
                    s["def"], values("station"), qso_db.contest_qsos(uid, cid)) if v]}
            if act == "set":
                new = {k: text(k) for k in ("name",) if text(k)}
                if isinstance(body.get("station"), dict): new["station"] = values("station")
                if isinstance(body.get("my"), dict):
                    new["my"] = {k.upper(): v.upper() for k, v in values("my").items()}
                if "open" in body: new["open"] = bool(body["open"])
                ok = qso_db.contest_set(uid, cid, **new)
                return (200, {"ok": True}) if ok else (404, {"ok": False, "error": "Nie ma takich zawodow"})
            if act == "delete":
                full = body.get("contacts") is True
                if full:
                    try:
                        await self._backup_before("delete")
                    except BackupError as e:
                        return 500, {"ok": False, "error": f"Log nie zostal skasowany - nie udalo sie zrobic kopii: {e}"}
                n = await asyncio.to_thread(qso_db.contest_delete, uid, cid, full)
                return (200, {"ok": True, "count": n}) if n >= 0 else (400, {"ok": False, "error": "Te zawody maja juz lacznosci - nie mozna ich usunac"})
            if act == "tpl_save":
                rules = contest.check_def(body.get("def"))
                rules["id"] = "my-" + (rules["id"].removeprefix("my-") or secrets.token_hex(4))
                if len(qso_db.tpl_list(uid)) >= 100:
                    raise ValueError("Za duzo wlasnych szablonow")
                qso_db.tpl_save(uid, rules)
                return 200, {"ok": True, "id": rules["id"]}
            if act == "tpl_delete":
                return 200, {"ok": qso_db.tpl_delete(uid, cid)}
        return 400, {"ok": False, "error": "Nieznana akcja"}

    # ── Upload queue to Cloudlog / ClubLog ────────────────
    # Every saved QSO is first noted in the database (qso_db.upload_*) and
    # crossed out only when the service has accepted it, so a network
    # failure or a server restart no longer loses the upload.
    _UPLOAD_WAIT = (60, 300, 900, 3600, 10800)   # s between attempts
    _UPLOAD_GIVE_UP = 7 * 86400

    @staticmethod
    def _upload_state(status: int) -> str:
        """done / rejected (will never be accepted) / login (wrong key or
        password - wait until the user fixes it; ClubLog blocks servers that
        keep retrying after 403) / retry (temporary)."""
        if status in (200, 201): return "done"
        if status in (401, 403): return "login"
        if 400 <= status < 500 and status not in (404, 408, 429): return "rejected"
        return "retry"

    def _upload_qso(self, uid, qso: dict):
        """A QSO was just saved: queue it for the services this operator uses."""
        try:
            u = self.find_user_by_id(uid) or {}
            cl, cb = u.get("cloudlog") or {}, u.get("clublog") or {}
            todo = []
            if cl.get("url") and cl.get("apiKeyQso"): todo.append("cloudlog")
            if (cb.get("email") and cb.get("password") and cb.get("callsign")
                    and self.cfg.get("clublogApiKey")): todo.append("clublog")
            for s in todo:
                qso_db.upload_add(uid, qso["id"], s, time.time())
            if todo:
                self._upload_task = asyncio.ensure_future(self._upload_tick())
        except Exception as e:
            print(f"[upload] queue error: {e}", flush=True)

    async def _upload_loop(self):
        await asyncio.sleep(30)
        while True:
            await self._upload_tick()
            await asyncio.sleep(30)

    async def _upload_tick(self):
        async with self._upload_lock:
            skip = set()
            for row in await asyncio.to_thread(qso_db.upload_due, time.time()):
                uid, service = row["user_id"], row["service"]
                if (uid, service) in skip:
                    continue
                qso = await asyncio.to_thread(qso_db.get_qso, uid, row["qso_id"])
                if not qso:                      # deleted in the meantime
                    await asyncio.to_thread(qso_db.upload_done, row, False)
                    continue
                push = self._cloudlog_push_qso if service == "cloudlog" else self._clublog_push_qso
                state, text = await push(uid, qso)
                name = "Cloudlog" if service == "cloudlog" else "ClubLog"
                if state == "retry" and time.time() - row["created"] > self._UPLOAD_GIVE_UP:
                    state = "rejected"
                if state == "done":
                    await asyncio.to_thread(qso_db.upload_done, row)
                elif state == "rejected":
                    await asyncio.to_thread(qso_db.upload_done, row, False)
                    await self._toast_user(uid, f"⚠ {name}: QSO z {qso.get('call', '?')} nie zostało przyjęte ({text})")
                elif state == "login":
                    skip.add((uid, service))
                    await asyncio.to_thread(qso_db.upload_later, row, qso_db.UPLOAD_HELD)
                    await self._toast_user(uid, f"⚠ {name}: błędne dane logowania — QSO czekają na wysłanie, popraw je w USTAWIENIACH")
                else:
                    skip.add((uid, service))
                    wait = self._UPLOAD_WAIT[min(row["tries"], len(self._UPLOAD_WAIT) - 1)]
                    await asyncio.to_thread(qso_db.upload_later, row, time.time() + wait)

    async def _send_user(self, uid, msg: dict):
        for ws, o in list(self.online_users.items()):
            if o.get("user_id") == uid:
                try: await ws.send_json(msg)
                except Exception: pass

    async def _toast_user(self, uid, text: str, level: str = "warning"):
        for ws, o in list(self.online_users.items()):
            if o.get("user_id") == uid:
                try: await ws.send_json({"type": "toast", "level": level, "msg": text})
                except Exception: pass

    # ── Automatic backup (auto_backup.py) ──────────────────────────────
    async def _backup_loop(self):
        await asyncio.sleep(60)
        while True:
            wait = 600
            try:
                n = await asyncio.to_thread(qso_db.rescue_import)
                if n:
                    print(f"[qso_db] {n} rescued QSO(s) put back in the log", flush=True)
                if await asyncio.to_thread(self._backup.daily_due):
                    before = await asyncio.to_thread(self._backup.list)
                    res = await asyncio.to_thread(self._backup.snapshot, "daily")
                    warn = self._backup.shrink_warning(before, res["qso"])
                    if warn:
                        await self._admin_alert("log", *warn)
            except BackupError as e:
                wait = 3600
                await self._admin_alert("backup", f"Nie udało się zrobić kopii logu QSO: {e}",
                                        f"Could not make a copy of the QSO log: {e.en}")
            except Exception as e:
                print(f"[backup] error: {e}", flush=True)
            await asyncio.sleep(wait)

    async def _merge_log(self, rows: list):
        """Add contacts from a backup to the log - never replacing anything;
        the same duplicate check as ADIF import skips those already there.
        Returns (added, already there, unusable)."""
        by_uid = {}
        for row in rows:
            if isinstance(row, dict) and row.get("user_id"):
                by_uid.setdefault(str(row["user_id"]), []).append(row)
        ins = dup = bad = 0
        for u, r in by_uid.items():
            res = await asyncio.to_thread(qso_db.add_qsos_bulk, u, r)
            ins += res["inserted"]; dup += res["duplicates"]; bad += res["skipped"]
        return ins, dup, bad

    async def _backup_before(self, reason: str, max_age: float = 0):
        """Copy before something that changes the log on a large scale.
        max_age: a copy of the same kind this fresh (s) is good enough."""
        if max_age and time.time() - getattr(self, "_backup_t", {}).get(reason, 0) < max_age:
            return
        await asyncio.to_thread(self._backup.snapshot, reason)
        self._backup_t = {**getattr(self, "_backup_t", {}), reason: time.time()}

    async def _cty_loop(self):
        await asyncio.sleep(120)
        while True:
            wait = 6 * 3600
            try:
                if self._cty.due() and await asyncio.to_thread(self._cty.update):
                    print(f"[cty] new country list {self._cty.version}", flush=True)
            except Exception as e:           # no internet / bad file - the old list stays
                print(f"[cty] update failed, keeping {self._cty.version}: {type(e).__name__} {e}", flush=True)
            await asyncio.sleep(wait)

    # ── Closing on request of the installer ────────────────────────────
    async def _stop_request_loop(self):
        """The installer creates DATA/stop.request: end any transmission,
        close the log and exit, so the update never cuts us off halfway."""
        f = DATA / "stop.request"
        try: f.unlink()                      # left over from an earlier update
        except OSError: pass
        while True:
            await asyncio.sleep(1)
            if f.exists():
                break
        print("[stop] the installer asked to close the program", flush=True)
        try:
            await asyncio.wait_for(self._quiet_down(), 8)
        except Exception as e:
            print(f"[stop] {type(e).__name__}: {e}", flush=True)
        try: await asyncio.wait_for(asyncio.to_thread(qso_db.close), 5)
        except Exception as e: print(f"[stop] log: {type(e).__name__} {e}", flush=True)
        try: f.unlink()
        except OSError: pass
        print("[stop] closed", flush=True)
        __import__("os")._exit(0)

    async def _quiet_down(self):
        self._stop_cq_calling()
        self._autoqso_tx_seq += 1
        self._tune_stop = True
        self._vk_abort = True
        self._digi.halt()
        if self.rig.ptt:
            await self._drop_ptt("aktualizacja serwera")
        await self.hub.broadcast({"type": "toast", "msg": "Serwer jest wyłączany na czas aktualizacji"})
        while self._ft8_tx_lock.locked() or getattr(self.rig, "ptt_off_pending", False):
            await asyncio.sleep(0.2)         # ends with VFO restored and the radio on RX

    async def _clublog_push_qso(self, user_id: str, qso: dict):
        """Real-time upload of one QSO to ClubLog (2026-11-14), if the
        operator filled in their ClubLog account in SETTINGS and the admin
        entered the server's ClubLog API key. ClubLog's realtime.php takes
        one ADIF record per request; the answer (OK / duplicate / error) is
        kept per user and shown in SETTINGS. Returns (state, text) - see
        _upload_state."""
        try:
            u = self.find_user_by_id(user_id) or {}
            cb = u.get("clublog", {}) or {}
            email = (cb.get("email") or "").strip()
            pw = decrypt_secret(cb.get("password", ""))
            call = (cb.get("callsign") or "").strip().upper()
            key = decrypt_secret(self.cfg.get("clublogApiKey", ""))
            if not (email and pw and call and key):
                return "done", ""
            import aiohttp as _aiohttp
            form = {"email": email, "password": pw, "callsign": call,
                    "adif": qso_to_adif(qso), "api": key}
            async with _aiohttp.ClientSession() as sess:
                async with sess.post("https://clublog.org/realtime.php", data=form,
                                     timeout=_aiohttp.ClientTimeout(total=10)) as resp:
                    txt = (await resp.text()).strip()[:120]
                    _ok = resp.status == 200
                    _st = self._upload_state(resp.status)
            _msg = f"{qso.get('call', '?')}: {txt or ('HTTP ' + str(resp.status))}"
            self._clublog_last[user_id] = {"epoch": time.time(), "ok": _ok, "msg": _msg}
            print(f"[clublog] {_msg}", flush=True)
            return _st, txt or f"HTTP {resp.status}"
        except Exception as e:
            self._clublog_last[user_id] = {"epoch": time.time(), "ok": False, "msg": str(e) or type(e).__name__}
            print(f"[clublog] upload error: {type(e).__name__} {e}", flush=True)
            return "retry", str(e)

    async def _cloudlog_push_qso(self, user_id: str, qso: dict):
        """
        Push a QSO to CloudLog/WaveLog if the user has the API configured.

        IMPORTANT: the Cloudlog API accepts a QSO ONLY as an ADIF string in
        the 'string' field (type='adif'). Sending JSON fields (call, band,
        mode...) does NOT WORK - Cloudlog responds 200 but the QSO never
        reaches the log. The profile field is named 'station_profile_id' (not 'station_id').
        """
        try:
            u = self.find_user_by_id(user_id)
            if not u: return "done", ""
            cl = (u or {}).get("cloudlog", {})
            url     = cl.get("url", "").rstrip("/")
            api_key = decrypt_secret(cl.get("apiKeyQso", ""))
            station = cl.get("stationId", 1)
            if not url or not api_key: return "done", ""
            # Don't duplicate /index.php if the user already typed it
            base = url[:-10].rstrip("/") if url.endswith("/index.php") else url

            import aiohttp as _aiohttp
            adif = qso_to_adif(qso)
            payload = {
                "key":               api_key,
                "station_profile_id": str(station),
                "type":              "adif",
                "string":            adif,
            }
            async with _aiohttp.ClientSession() as sess:
                async with sess.post(
                    f"{base}/index.php/api/qso", json=payload,
                    headers={"Content-Type": "application/json",
                             "Accept": "application/json"},
                    timeout=_aiohttp.ClientTimeout(total=8)
                ) as resp:
                    txt = await resp.text()
                    if resp.status in (200, 201):
                        # Cloudlog returns e.g. {"status":"created","adif_count":1}
                        # or {"status":"failed","reason":"..."}
                        try:
                            rdata = await resp.json(content_type=None)
                        except Exception:
                            rdata = {}
                        if isinstance(rdata, dict) and rdata.get("status") == "failed":
                            print(f"[cloudlog] {qso.get('call')}: rejected — "
                                  f"{rdata.get('reason', '?')}", flush=True)
                            return "rejected", str(rdata.get("reason", "?"))[:120]
                        print(f"[cloudlog] {qso.get('call')} sent OK", flush=True)
                        # Save the Cloudlog ID if one was returned
                        cl_id = ""
                        if isinstance(rdata, dict):
                            cl_id = rdata.get("id") or rdata.get("qso_id") or ""
                        if cl_id:
                            try:
                                await asyncio.to_thread(
                                    self._save_cloudlog_id, qso["id"], str(cl_id))
                            except Exception:
                                pass
                        return "done", ""
                    else:
                        print(f"[cloudlog] {qso.get('call')}: HTTP {resp.status} "
                              f"— {txt[:100]}", flush=True)
                        return self._upload_state(resp.status), f"HTTP {resp.status}"
        except Exception as e:
            print(f"[cloudlog] push QSO error: {type(e).__name__} {e}", flush=True)
            return "retry", str(e)

    def _save_cloudlog_id(self, qso_id: str, cloudlog_id: str):
        """Save the Cloudlog ID against the QSO (sync - called via to_thread)."""
        with qso_db._conn_lock:
            conn = qso_db._get_conn()
            conn.execute("UPDATE qso SET cloudlog_id=? WHERE id=?",
                         (cloudlog_id, qso_id))
            conn.commit()

    def _is_band_allowed(self) -> bool:
        """Check whether the radio's current frequency is within an allowed band.
        Uses self._BAND_RANGES (the same table as _get_band_for_freq /
        cross-band split) - this used to have a separate, independently
        maintained dict that drifted apart from _BAND_RANGES for
        160m/60m/6m (different boundaries in two places in the same file
        for the same safety guard).
        """
        freq    = self.rig.freq
        enabled = self.cfg.get("enabledBands", None)
        if not enabled:          # no configuration = all bands allowed
            return True
        for band in enabled:
            lo, hi = self._BAND_RANGES.get(band, (0, 0))
            if lo <= freq <= hi:
                return True
        return False

    # Shared band table for all checks (avoids duplication) - 160m/60m/6m
    # are deliberately NARROWER (the real PL/EU allocation) - this is the
    # table used, among others, by the TX guard (_is_band_allowed), so it's
    # safer to be conservative than to risk transmitting outside the real
    # band allocation.
    #
    # MUST cover EVERY band from any radio profile in rigs/civ_profiles.py
    # (the IC-9100/IC-9700 offer "23cm" in their BANDS) - otherwise the TX
    # guard rejects a band as "not allowed" even though the admin
    # explicitly enabled it and the radio physically has it. 23cm added
    # with the same range as _BAND_23CM in civ_profiles.py (1240-1300 MHz).
    # 13cm NOT added - no current radio profile offers it yet in "bands"
    # (see _BAND_13CM in civ_profiles.py - defined, but unused), so adding
    # it now would be guessing without any real hardware backing it.
    _BAND_RANGES = {
        '160m': (1810000,   2000000),
        '80m':  (3500000,   3800000),
        '60m':  (5351500,   5366500),
        '40m':  (7000000,   7200000),
        '30m':  (10100000,  10150000),
        '20m':  (14000000,  14350000),
        '17m':  (18068000,  18168000),
        '15m':  (21000000,  21450000),
        '12m':  (24890000,  24990000),
        '10m':  (28000000,  29700000),
        '6m':   (50000000,  52000000),
        '4m':   (70000000,  70500000),
        '2m':   (144000000, 146000000),
        '70cm': (430000000, 440000000),
        '23cm': (1240000000,1300000000),
    }

    def _get_band_for_freq(self, hz: int) -> str | None:
        """Return the band name for a frequency, or None if outside all bands."""
        for band, (lo, hi) in self._BAND_RANGES.items():
            if lo <= hz <= hi:
                return band
        return None

    async def _is_split_cross_band(self) -> tuple[bool, str, str]:
        """Check whether split is cross-band (VFO-A and VFO-B in different bands).
        Returns (is_cross_band, band_a, band_b) — is_cross_band=True when
        split is active and the bands differ. band_a/b are band names or 'poza pasmem'.

        This guard protects against damaging the radio/antenna —
        transmitting on a different band than the one the ATU tuned for
        can damage the final amplifier or an antenna with the wrong impedance.
        """
        # DIAGNOSTIC (2026-09-02): the VFO-B swap-read never ran despite split being on in the UI - this pins down exactly
        # what this function sees at call time (split state, driver type,
        # profile flag) instead of guessing further.
        print(f"[rig] _is_split_cross_band: split={getattr(self.rig, 'split', None)!r} "
              f"is_civ={isinstance(self.rig, CivRig)} "
              f"has_vfo_b_read={self.rig.profile.get('has_vfo_b_read', 'N/A') if isinstance(self.rig, CivRig) else 'N/A (not CivRig)'}",
              flush=True)
        if not getattr(self.rig, 'split', False):
            return False, '', ''
        # Capture VFO-A's frequency BEFORE touching anything - FIX
        # (live-seen 2026-09-02): this used to be read AFTER the VFO-B
        # swap-read below, so on a has_vfo_b_read=False radio, self.rig.freq
        # got read back showing VFO-B's frequency instead of VFO-A's
        # (real report: freq_a=14331000 VFO-A / split target 21MHz, but the
        # check logged freq_a=21231000 == freq_b - the swap's own read had
        # already landed in self.rig.freq by the time this ran), making a
        # genuine cross-band split look like "same band" and pass through
        # unblocked. Freezing it here, before the swap ever starts, removes
        # any chance of the swap's own traffic clobbering this value.
        freq_a = self.rig.freq
        # A radio that can't read VFO-B over CI-V at all (has_vfo_b_read=
        # False - e.g. IC-746, command 0x25/0x26 is newer-generation-only
        # and gets NG'd every time) leaves self.rig.freq_b frozen at
        # whatever it was last (its init default, or stale) - comparing
        # against THAT would be trusting a value never actually read from
        # the radio. For these radios do a FRESH read right now, via a
        # brief VFO-A/B swap (civ.py's get_freq_b_fresh - the same fallback
        # Hamlib itself uses for pre-0x25 Icoms) instead of trusting the
        # background-polled value. This only runs right before allowing a
        # split TX, never continuously, and never while self.ptt is
        # already True (civ.py's own guard).
        if isinstance(self.rig, CivRig) and not self.rig.profile.get("has_vfo_b_read", True):
            fresh_fb = None
            if hasattr(self.rig, "get_freq_b_fresh"):
                try:
                    fresh_fb = await self.rig.get_freq_b_fresh()
                except Exception as e:
                    print(f"[rig] get_freq_b_fresh error: {e}", flush=True)
            if fresh_fb is None:
                # Radio didn't cooperate - we genuinely don't know band_b,
                # so refuse to claim "same band" rather than guess.
                return True, 'nieznane (radio nie odczytuje VFO-B)', 'nieznane (radio nie odczytuje VFO-B)'
            self.rig.freq_b = fresh_fb
        freq_b = getattr(self.rig, 'freq_b', freq_a)
        band_a = self._get_band_for_freq(freq_a) or 'poza pasmem'
        band_b = self._get_band_for_freq(freq_b) or 'poza pasmem'
        print(f"[rig] _is_split_cross_band result: freq_a={freq_a} ({band_a}) "
              f"freq_b={freq_b} ({band_b}) cross={band_a != band_b}", flush=True)
        return (band_a != band_b), band_a, band_b

    def _vfo_refused(self, freq=None, freq_b=None, split=None, swap=False) -> bool:
        """Would this VFO change move a transmission in progress to another
        band, or make its split a cross-band one? The checks made before
        keying are worth nothing if the VFO can be moved afterwards. Changes
        within the band, and any change while receiving, are allowed."""
        rig = self.rig
        if not (getattr(rig, "ptt", False) or getattr(self, "_cw_tx_busy", False)):
            return False
        band = lambda hz: self._get_band_for_freq(int(hz))
        a, b, s = rig.freq, getattr(rig, "freq_b", rig.freq), bool(getattr(rig, "split", False))
        now = band(b if s else a)
        if swap:
            a, b = b, a
        a = a if freq is None else freq
        b = b if freq_b is None else freq_b
        s = s if split is None else bool(split)
        return band(b if s else a) != now or (s and band(a) != band(b))

    async def _rig_set(self, ws, call, what: str) -> bool:
        """Run a set command of the radio; the sender is told when it failed."""
        try:
            ok = await call
        except Exception as e:
            print(f"[rig] {what}: {type(e).__name__}: {e}", flush=True)
            ok = False
        if ok is False:
            await ws.send_json({"type": "toast", "msg": f"⚠ Radio nie przyjęło zmiany: {what}", "level": "error"})
        return ok is not False

    @staticmethod
    def _hz(v):
        """A frequency sent by a page as whole Hz, None when it makes no sense."""
        try:
            hz = int(float(v))
        except (TypeError, ValueError, OverflowError):
            return None
        return hz if 100_000 <= hz <= 11_000_000_000 else None

    async def _vfo_guard(self, ws, **change) -> bool:
        """True = the change was refused, and the sender told. The page has
        already drawn the new frequency and ignores the server's one for a
        second after its own change, hence the delay before the true state."""
        if not self._vfo_refused(**change):
            return False
        now = time.time()
        if now - getattr(self, "_vfo_refused_toast_at", 0) > 3.0:
            self._vfo_refused_toast_at = now
            await ws.send_json({"type": "toast", "msg": "⛔ Trwa nadawanie — nie można przejść na inne pasmo", "level": "error"})

        async def true_state():
            await asyncio.sleep(1.2)
            try:
                await ws.send_json({"type": "freq", "freq": self.rig.freq})
                await ws.send_json({"type": "split", "split": bool(self.rig.split), "freqB": self.rig.freq_b})
            except Exception:
                pass        # the page is gone
        old = getattr(self, "_vfo_state_task", None)
        if old:
            old.cancel()
        self._vfo_state_task = asyncio.ensure_future(true_state())
        return True

    def _can_control_radio(self, ws, role: str) -> tuple[bool, str]:
        """Check whether the user may perform a radio-control action.
        Returns (allowed, reason). Only whoever holds radio_lock, an admin
        too. Without the lock they can only WATCH (they see everything live,
        but can't change anything); stopping a transmission is separate, see
        _can_operate_tx.
        """
        # FIX (2026-09-03): found while auditing granular permissions -
        # this never explicitly refused role=="viewer", relying entirely
        # on radio_lock never being held by a viewer. That assumption was
        # false: /api/radio/lock POST didn't block viewer either (fixed
        # alongside this), so a viewer who acquired the lock could pass
        # this check and reach any handler that (unlike freq/mode/ptt/etc)
        # relies solely on _can_control_radio - e.g. ft8_tune/ft8_qsy,
        # which aren't in _ws_msg's _CONTROL_TYPES role-based hard-block.
        if role == "viewer":
            return False, "Widz nie moze sterowac radiem"
        sender = self.online_users.get(ws, {})
        sender_uid = sender.get("user_id", "")
        if not sender_uid:
            return False, "Nie jestes zalogowany"
        if not self.radio_lock["user_id"]:
            return False, "Najpierw przejmij TRX (przycisk 'PRZEJMIJ TRX' w panelu OPERATORZY)"
        if self.radio_lock["user_id"] != sender_uid:
            holder = self.radio_lock["callsign"] or self.radio_lock["username"] or "?"
            return False, f"TRX jest w rekach: {holder}"
        return True, ""

    async def _start_tx_watchdog(self):
        """PTT watchdog - auto-off after a configured time.
        Protects the radio from a stuck PTT (e.g. a closed window mid-TX).
        Configuration: config['tx_watchdog_s'] (default 180s = 3 min).
        Cancelled by the user when PTT turns off normally (see the PTT handler).
        """
        # Cancel the previous watchdog if one exists (e.g. rapid ptt on/off/on)
        if hasattr(self, '_tx_watchdog_task') and self._tx_watchdog_task:
            self._tx_watchdog_task.cancel()

        async def _watchdog():
            timeout = int(self.cfg.get("tx_watchdog_s", 180))
            try:
                # Warnings in the last 30/20/10 seconds
                warn_at = [30, 20, 10]
                elapsed = 0
                while elapsed < timeout and self.rig.ptt:
                    await asyncio.sleep(1)
                    elapsed += 1
                    remaining = timeout - elapsed
                    if remaining in warn_at:
                        await self.hub.broadcast({
                            "type": "toast",
                            "msg": f"⚠ Watchdog TX: {remaining}s do auto-off",
                            "level": "warning"
                        })
                # Timeout — force PTT OFF
                if self.rig.ptt:
                    self.rig.ptt = False
                    if not self.rig.sim:
                        try: await self.rig.set_ptt(False)
                        except: pass
                    await self.hub.broadcast({"type": "ptt", "ptt": False})
                    await self.hub.broadcast({
                        "type": "toast",
                        "msg": f"⛔ Watchdog TX: PTT wylaczony automatycznie po {timeout}s",
                        "level": "error"
                    })
                    print(f"[watchdog] PTT auto-off after {timeout}s")
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"[watchdog] error: {e}")

        self._tx_watchdog_task = asyncio.create_task(_watchdog())

    def _feature_allowed(self, feature_id: str, role: str) -> bool:
        """
        Check whether the given action (feature_id) is allowed for a user
        with the given role. Admin always has access (for testing/config).
        Capabilities are checked from the cache (self._caps_cache) if
        available.

        FIX (found live 2026-09-02 via a permission-test with a real
        operator account): the docstring here USED TO claim this fails
        OPEN (allows) when the cache is empty - the actual code does not,
        it silently treats an empty cache as "this rig supports nothing",
        so every feature_id (including ptt) returns False. Combined with
        several call sites (e.g. the 'ptt' WS handler) treating a False
        result as a SILENT no-op (no toast, no log) - live-confirmed via
        server console: `[ws] TEXT t='ptt'` with nothing after it, twice,
        for an operator who otherwise had every right to transmit - this
        is exactly the "button does nothing, zero feedback" bug pattern.
        `/api/rig/features` (the panel operators actually look at) always
        fetches capabilities FRESH from the radio, so it can show a
        feature as available while this cached check independently, and
        silently, disagrees - self._caps_cache only gets populated by
        _refresh_caps_cache(), called after connect/reconnect, so a gap
        between those events and this check being called (or an exception
        during a refresh) leaves it looking exactly like "genuinely
        unsupported". This is a real, if narrow, safety-adjacent gap: a
        legitimate operator can be left unable to transmit with no
        explanation. Now: an empty cache is logged loudly (not
        VERBOSE-gated) and triggers a background refresh so the NEXT check
        has fresh data - still fails CLOSED for THIS call (a radio-control
        decision defaults to "no" when we're not sure what it supports,
        not "yes"), but self-heals and stops being invisible.
        """
        if role == "admin":
            return True
        caps = getattr(self, "_caps_cache", None)
        if not caps:
            print(f"[features] _feature_allowed({feature_id!r}, {role!r}): "
                  f"_caps_cache is empty - refusing (fail-closed) and "
                  f"kicking off a background refresh", flush=True)
            try:
                asyncio.ensure_future(self._refresh_caps_cache())
            except Exception as e:
                print(f"[features] background _refresh_caps_cache failed to schedule: {e}", flush=True)
            caps = {"actions": [], "sliders": [], "raw_caps": {}}
        enabled = self._get_enabled_features(self._current_rig_id())
        eff = effective_features(caps, enabled)
        return bool(eff.get(feature_id, False))

    async def _refresh_caps_cache(self):
        """Call after connecting/changing the radio — refreshes the
        capabilities cache used by _feature_allowed() (a synchronous function in _ws_msg)."""
        try:
            caps = await self.rig.get_capabilities()
            if "raw_caps" not in caps and "actions" not in caps:
                caps = {"actions": [], "sliders": [], "raw_caps": caps}
            self._caps_cache = caps
        except Exception as e:
            print(f"[features] _refresh_caps_cache error: {e}")
            self._caps_cache = {"actions": [], "sliders": [], "raw_caps": {}}

    def _rig_bcast(self, msg: dict):
        """
        Callback passed to CivRig as broadcast_sync. Intercepts the
        internal 'rig_reconnected' event (e.g. from _reconnect_loop after
        the radio is powered on after the server started) — refreshes
        _caps_cache and sends a fresh /api/rig/features to clients. Other
        message types are passed straight through to hub.broadcast_sync unchanged.
        """
        if msg.get("type") == "rig_reconnected":
            if self.hub._loop and self.hub._loop.is_running():
                asyncio.run_coroutine_threadsafe(self._on_rig_reconnected(), self.hub._loop)
            return
        if msg.get("type") == "rig_power":
            # Switched off or on at the radio itself
            self._rig_power_on = msg["on"]
            if msg["on"]:
                if self.hub._loop and self.hub._loop.is_running():
                    asyncio.run_coroutine_threadsafe(self._verify_radio_awake_and_start_scope(), self.hub._loop)
            else:
                self.hub.broadcast_sync({"type": "power_state", "value": False})
                self.hub.broadcast_sync({"type": "scope_reset"})
            return
        self.hub.broadcast_sync(msg)

    async def _verify_radio_awake_and_start_scope(self):
        """
        After power ON the radio needs a moment before CI-V starts
        responding. We try reading the frequency (up to 5 attempts, 1s
        apart). Only once the radio responds do we start the
        scope/waterfall. Without this the waterfall used to start before
        the radio came alive and ended up in a SIM state.
        """
        radio_alive = False
        for attempt in range(5):
            await asyncio.sleep(1.0)
            try:
                if hasattr(self.rig, "get_freq"):
                    f = await asyncio.wait_for(self.rig.get_freq(), timeout=2.0)
                    if f and f > 0:
                        radio_alive = True
                        print(f"[rig] radio woke up after power ON (attempt {attempt+1}, "
                              f"freq={f})", flush=True)
                        break
            except Exception:
                pass
            print(f"[rig] waiting for the radio to wake up... ({attempt+1}/5)", flush=True)

        if not radio_alive:
            print("[rig] radio NOT responding after power ON - scope stays in SIM. "
                  "Check the 12V power and CI-V Transceive=ON", flush=True)
            # Let the users know the radio didn't come up
            await self.hub.broadcast({
                "type": "toast",
                "msg": "⚠️ Radio nie odpowiada po włączeniu — sprawdź zasilanie",
                "level": "warning"})
            return

        # The radio is alive - resume the scope. After a CI-V power
        # OFF->ON the radio goes through a full boot and "forgets" the
        # scope settings. Sending commands too early has no effect - the
        # radio doesn't accept them until the scope processor comes up
        # (much later than the freq response).
        #
        # STRATEGY: retry _enable_scope every 1.5s and CHECK whether
        # frames have actually started flowing (the _scope_rx_count
        # counter in civ.py increases). Stop once frames flow, or after 6
        # attempts (~10s).
        scope_ok = False
        try:
            # Same capabilities gate as _on_rig_reconnected/server.py's
            # startup connect - power_toggle itself is already hidden for
            # a no-scope CIV_NATIVE_MODELS radio (capabilities["power"]
            # controls the action's very existence), so this is defense in
            # depth, not the primary guard.
            _has_scope = getattr(self.rig, "profile", {}).get("capabilities", {}).get("scope", False)
            if _has_scope and hasattr(self.rig, "scope_start"):
                for scope_try in range(6):
                    # Remember the frame counter before the attempt
                    cnt_before = getattr(self.rig, "_scope_rx_count", 0)
                    # Force scope on fully
                    self.rig.scope_start()
                    await asyncio.sleep(1.5)
                    # Did new frames arrive?
                    cnt_after = getattr(self.rig, "_scope_rx_count", 0)
                    if cnt_after > cnt_before:
                        scope_ok = True
                        print(f"[rig] scope frames flowing after power ON "
                              f"(attempt {scope_try+1}, +{cnt_after-cnt_before} frames)",
                              flush=True)
                        break
                    print(f"[rig] scope not sending frames yet, retrying "
                          f"({scope_try+1}/6)...", flush=True)
                if not scope_ok:
                    print("[rig] WARNING: scope didn't resume after power ON. "
                          "The radio may have left scope mode - check whether "
                          "the waterfall is visible on the radio's SCREEN (SCOPE button).",
                          flush=True)
                    await self.hub.broadcast({
                        "type": "toast",
                        "msg": "⚠️ Waterfall nie wrócił po włączeniu radia — "
                               "sprawdź czy na ekranie radia widać SCOPE",
                        "level": "warning"})
        except Exception as e:
            print(f"[rig] scope_start after power ON error: {e}", flush=True)
        await self._on_rig_reconnected()
        # Confirm to users that the radio is working
        await self.hub.broadcast({"type": "power_state", "value": True})

    async def _on_rig_reconnected(self):
        """
        Refresh the capabilities cache and broadcast rig_features after a
        CivRig (re)connect.

        IMPORTANT: this is called EVERY TIME the radio switches from SIM
        to real (via _reconnect_loop in civ.py). We turn the scope on
        here, because at the time of _initial_rig_connect the radio could
        still have been in SIM - the scope didn't start then. Here we know
        for sure the radio is responding.
        """
        await self._refresh_caps_cache()
        # Auto-enable the scope (waterfall) - the radio is real and
        # responding. Without this the waterfall only shows SIM, since
        # _enable_scope was never called (nothing calls the frontend's startScope()).
        try:
            # hasattr(scope_start) alone isn't enough - EVERY CivRig
            # instance has the method regardless of model, but
            # CIV_NATIVE_MODELS now also covers CI-V radios with no scope
            # hardware at all (e.g. IC-746). Without the capability check,
            # every reconnect on one of those would issue pointless 0x27
            # commands the radio doesn't understand and then nag the user
            # with a "waterfall didn't come back" toast that was never
            # going to succeed.
            _has_scope = getattr(self.rig, "profile", {}).get("capabilities", {}).get("scope", False)
            if not self.rig.sim and _has_scope and hasattr(self.rig, "scope_start"):
                # scope_start writes to the serial port with time.sleep —
                # blocking. Calling it directly in the loop froze asyncio
                # (~100ms, found via looplag). Offloaded to a thread.
                await asyncio.to_thread(self.rig.scope_start)
                print("[rig] scope enabled (real radio, reconnect)", flush=True)
        except Exception as e:
            print(f"[rig] scope_start on reconnect error: {e}", flush=True)
        # Re-apply the saved CW keying config - a fresh connect() always
        # force-disables BK-IN (safety default), and configure_keyer's
        # in-memory state doesn't survive a reconnect either. Without this,
        # DTR/RTS keying silently reverts to doing nothing after every
        # reconnect until the admin re-saves it from Settings.
        try:
            method_cw = self.cfg.get("cwMethod", "dtr")
            if method_cw not in ("dtr", "rts"):
                method_cw = "dtr"
            if not self.rig.sim and hasattr(self.rig, "set_bk_in"):
                await asyncio.to_thread(self.rig.set_bk_in, True)
                if hasattr(self.rig, "configure_keyer"):
                    self.rig.configure_keyer(self.cfg.get("cwDtrPort", ""), self.cfg.get("cwDtrLine", "DTR"))
                print(f"[rig] CW keying restored on reconnect: method={method_cw!r} BK-IN=True", flush=True)
        except Exception as e:
            print(f"[rig] CW keying restore on reconnect error: {e}", flush=True)
        # Force the radio's own MON (CI-V 0x45, "Monitor sidetone TX") OFF
        # on every (re)connect (2026-09-04): an operator could hear their own SSB TX audio come back on RX with HAMCTRL's
        # software MON toggle off. Software MON no longer touches this real
        # radio function at all any more (radiofunctions.js's func_mon is
        # now a purely client-side self-monitor, see [[ssb_mic_agc_2026-09-04]])
        # so nothing else ever manages it - if it was ever left ON (earlier
        # testing, a manual front-panel press), it stays stuck that way
        # forever with no code path to turn it back off. Belt-and-suspenders:
        # the front panel itself showed MONI off when checked live, so this
        # wasn't confirmed as the actual root cause, but it's a harmless,
        # one-line safety net regardless.
        try:
            if not self.rig.sim and hasattr(self.rig, "set_func"):
                await self.rig.set_func("MON", False)
                print("[rig] MON forced OFF on reconnect (defensive)", flush=True)
        except Exception as e:
            print(f"[rig] MON force-off on reconnect error: {e}", flush=True)
        rig_id = self._current_rig_id()
        enabled     = self._get_enabled_features(rig_id)
        enabled_dyn = self._get_enabled_dynamic(rig_id)
        caps = self._caps_cache
        eff = effective_features(caps, enabled)
        active = [
            {"id": f["id"], "label": f["label"], "icon": f["icon"], "group": f["group"]}
            for f in FEATURES if eff.get(f["id"])
        ]
        dyn = effective_dynamic(caps, enabled_dyn)
        await self.hub.broadcast({"type": "rig_features", "rigId": rig_id,
                                   "active": active,
                                   "actions": dyn["actions"], "sliders": dyn["sliders"]})
        print("[rig] reconnect — rig_features sent to clients")

    def _other_tx(self) -> bool:
        """FT8/FT4 (also waiting for its window), TUNE, a recorded message or
        DIGI uses the TX sound card: the end of a microphone must not close it."""
        return bool(self._ft8_tx_lock.locked() or self._tune_active
                    or getattr(self, "_vk_playing", None) or self._digi.tx_on)

    def _webrtc_tx_start(self):
        """Hook called when the WebRTC audio track starts transmitting."""
        print("[webrtc] TX track active")

    def _webrtc_tx_stop(self):
        """Hook called when the WebRTC audio track ends."""
        print("[webrtc] TX track ended")
        if self.audio.tx_active and not self._other_tx():
            self.audio.stop_tx()

    def _aside(self, key, step):
        """Runs an audio negotiation step outside the client's message loop.
        Gathering ICE candidates takes up to 5 s, and until then the loop would
        not read the client's next messages, STOP TX and PTT included. Steps
        with the same key keep their order."""
        jobs = self._rtc_jobs.setdefault(key, [])
        prev = jobs[-1:]

        async def run():
            try:
                if prev:
                    await asyncio.wait(prev)
                await step
            except asyncio.CancelledError:
                step.close()
                raise
            except Exception as e:
                print(f"[webrtc] negotiation: {e}", flush=True)
            finally:
                jobs.remove(asyncio.current_task())
                if not jobs and self._rtc_jobs.get(key) is jobs:
                    del self._rtc_jobs[key]
        jobs.append(asyncio.create_task(run()))

    def _log_rx_webrtc_listeners(self):
        """Logs the current WebRTC RX listener count alongside total process
        CPU%, every time a listener joins/leaves - so a multi-listener
        capacity test (open N browser tabs/devices, watch this line) gives
        a real measured count->CPU curve instead of a guess. Each listener
        is its own aiortc RTCPeerConnection/track (independent Opus encode
        per listener, unlike ham_audio.exe's Rust RX path which encodes
        once and fans the same bytes out to every WS client) - CPU here is
        expected to scale roughly linearly with listener count, this line
        is what actually confirms that instead of assuming it."""
        n = len(self._webrtc_rx_senders)
        try:
            import psutil as _ps
            cpu = f"{_ps.cpu_percent(interval=None):.0f}%"
        except Exception:
            cpu = "?"
        print(f"[webrtc-rx] listeners={n} cpu={cpu}", flush=True)

    async def _cw_decode_loop(self):
        """Feeds the CW decoder raw audio from the card (bypassing Opus).

        Critical for quality: the signal from the browser used to go
        through a lossy codec, which blurs the keying edges (measured
        envelope contrast 6.4x vs the >20x the model needs). Here we take
        PCM straight from the card buffer, the same way as for FT8.
        """
        try:
            while True:
                await asyncio.sleep(0.25)
                if deepcw_engine is None or not self.audio:
                    continue
                got = self.audio.pop_cw_rx_audio()
                if not got:
                    continue
                pcm, src_rate = got
                if pcm is None or len(pcm) == 0:
                    continue
                await deepcw_engine.feed(pcm, src_rate,
                                         broadcast_fn=self.hub.broadcast)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"[deepcw] decoder loop aborted: {e}", flush=True)

    async def _ws_msg(self, msg: dict, ws, role: str = "viewer"):
        t = msg.get("type", "")
        # Used below by the granular per-operator permission checks
        # (_has_perm) added 2026-09-03 - fetched once here instead of
        # separately in each handler (several already re-derived this
        # exact same lookup locally under the name sender_uid).
        uid = self.online_users.get(ws, {}).get("user_id", "")

        # ── Radio Lock: verify the lock for radio-control actions ────────
        # Everybody, an admin too, must be "holding" the radio.
        # Read-only actions (audio/waterfall subscription, fetching state)
        # are always allowed.
        _CONTROL_TYPES = {
            "freq","freqB","mode","ptt","rig_slider","rig_action","vfo","vfo_op",
            "split","preamp","attenuator","tuner","tuner_autotune","ft8_tx",
            # webrtc_offer starts microphone TX (WebRTC -> radio's TX audio
            # input, see webrtc_audio.py) — it had NO gate at all (found
            # while building mobile mic-TX): any logged-in client, including
            # role=viewer and anyone not holding radio_lock, could call it
            # directly and transmit. Adding it here reuses the SAME two
            # checks every other control type already gets below (viewer
            # hard-block + radio_lock-for-everyone-else) with no extra code.
            #
            # webrtc_stop is DELIBERATELY NOT in this set - it WAS here
            # originally (added alongside webrtc_offer above without
            # thinking it through), which is exactly backwards: a STOP
            # action must never be gated by holding the lock, same
            # principle already applied everywhere else (ptt:false, ft8_tune_stop). If an operator's radio_lock
            # expires/gets force-released WHILE their mic is armed, their
            # browser's webrtc_stop (sent on PTT release or tab close)
            # was being silently rejected here before ever reaching the
            # real "elif t == webrtc_stop" handler below - the server-side
            # WebRTC receiver and TX audio pipeline never got torn down,
            # left ingesting live ambient microphone audio indefinitely.
            # Also no longer viewer-blocked, on purpose - a viewer calling
            # webrtc_stop with no active connection is a harmless no-op
            # (self.webrtc.close() on an already-closed/None connection),
            # same "stopping something is never dangerous" reasoning as
            # ptt:false and ft8_tune_stop elsewhere in this file.
            "webrtc_offer",
            # webrtc_tx_on (2026-10-18, "hot PTT" fix): webrtc_offer no
            # longer starts real audio by itself (see its handler below) -
            # this is now the actual "start transmitting mic audio" action,
            # so it needs the exact same gate webrtc_offer carried before.
            # webrtc_tx_off is its stop counterpart and, like webrtc_stop,
            # stays OUT of this set on purpose.
            "webrtc_tx_on",
            # Recorded voice message on air (voice keyer) - same gate as ptt.
            "voice_play",
            # Sliders of the radio (volume, squelch, power, microphone gain...)
            "level",
        }

        # ── VIEWER: HARD WHITELIST ──────────────────
        # A viewer can do ONLY: change frequency, mode, and band (for
        # listening). EVERYTHING else is hard-blocked in the backend
        # REGARDLESS of the permissions the admin granted when creating
        # the user (a new user gets ptt/button rights by default, but for
        # a viewer they're IGNORED here). Buttons stay visible in the UI
        # (so as not to break the layout), but clicking does nothing - the
        # server rejects it.
        #
        # Reason: a viewer used to have access to power_toggle (could turn
        # the radio off!), sliders, and function buttons. Now it can only tune.
        _VIEWER_ALLOWED = {
            "freq", "freqB", "mode",   # tuning + band (band = freq+mode)
            # read-only (view-only) - always OK, don't touch the radio:
            "subscribe", "unsubscribe", "ping", "pong",
            "ft8_rx_enable", "ft4_rx_enable",  # decode-receive only
            "get_state", "get_status",
        }
        if role == "viewer" and t in _CONTROL_TYPES and t not in _VIEWER_ALLOWED:
            await ws.send_json({
                "type": "toast",
                "msg": "⛔ Ta funkcja jest niedostepna dla obserwatora. "
                       "Mozesz zmieniac tylko czestotliwosc, tryb i pasmo. "
                       "Popros admina o role operatora.",
                "level": "error",
            })
            print(f"[viewer-block] rejected '{t}' for a viewer (id="
                  f"{self.online_users.get(ws, {}).get('user_id', '?')})", flush=True)
            return

        # TRANSMIT (TX) actions - forbidden for a viewer EVEN with the
        # lock. (redundant with the whitelist above, but kept as a second layer)
        _TX_TYPES = {"ptt", "ft8_tx", "ft4_tx", "cw", "cw_send", "tune"}
        if t in _TX_TYPES and role == "viewer":
            await ws.send_json({
                "type": "toast",
                "msg": "⛔ Nadawanie niedostepne dla obserwatora (viewer).",
                "level": "error",
            })
            return

        _unkey = t == "ptt" and not msg.get("ptt") and self._may_unkey(uid, role)
        if t in _CONTROL_TYPES and not _unkey:
            # Find the sender's uid via ws in online_users
            sender = self.online_users.get(ws, {})
            sender_uid = sender.get("user_id", "")
            if not self._user_has_lock(sender_uid):
                # Radio free or held by someone else — block TX
                holder = self.radio_lock.get("callsign") or self.radio_lock.get("username") or ""
                msg_err = f"Radio zajete przez {holder} — poproś o dostęp" if holder else "Najpierw przejmij radio (kliknij PRZEJMIJ TRX)"
                await ws.send_str(json.dumps({
                    "type":    "radio_locked",
                    "message": msg_err,
                    "holder":  holder,
                }))
                return

        # Ping — reply pong directly to the sender (RTT measurement)
        # FT8/TX actions that are not in _CONTROL_TYPES above (mostly STOP /
        # automation actions: STOP TX, abort QSO, safety-timer signals).
        # 2026-11-14, per the operator: the radio and EVERYTHING tied to
        # transmitting belongs to whoever holds the TRX - everyone else is
        # an observer until they take it. Before this any logged-in tab
        # could halt the holder's transmission and reset their macros, and
        # a viewer's own expiring safety timer (ft8_timer_expired) locked
        # the holder's automation. Exception: when NOBODY holds the radio,
        # an operator may still stop a leftover transmission.
        _HOLDER_ONLY_TYPES = {
            "ft8_tx_stop", "ft8_tune_stop", "ft8_abort_auto_qso",
            "ft8_toggle_auto_seq", "ft8_timer_expired", "ft8_timer_confirm",
            "wsjtx_tx_start", "wsjtx_tx_stop",
            "voice_stop", "digi_halt",
        }
        # An admin's page that only watches must not send them either.
        _TIMER = ("ft8_timer_expired", "ft8_timer_confirm")
        if t in _TIMER and self.radio_lock.get("user_id") and not self._user_has_lock(uid):
            return
        if t in _HOLDER_ONLY_TYPES and not self._can_operate_tx(uid, role):
            # The safety-timer signals are sent automatically by the page
            # (FT8Timer), not by a click - ignore them silently.
            if t in _TIMER:
                return
            holder = self.radio_lock.get("callsign") or self.radio_lock.get("username") or ""
            await ws.send_str(json.dumps({
                "type":    "radio_locked",
                "message": (f"Radio zajete przez {holder} — tylko on moze sterowac nadawaniem"
                            if holder else "Najpierw przejmij radio (kliknij PRZEJMIJ TRX)"),
                "holder":  holder,
            }))
            return

        if t == "ping":
            await ws.send_json({"type": "pong", "t": msg.get("t", 0)})
            return

        if t == "ptt_keep":
            # Sent every 2 s by the page that keyed PTT - see _tx_guard_tick.
            if not self._ptt_keep(uid, ws):
                await ws.send_json({"type": "ptt", "ptt": bool(self.rig.ptt)})
            return

        if t == "voice_play":
            try:
                _slot = int(msg.get("slot", 0))
            except (TypeError, ValueError):
                return
            if not (1 <= _slot <= self._VK_SLOTS):
                return
            if not self._has_perm(uid, role, "ptt"):
                await ws.send_json({"type": "toast", "msg": "⛔ PTT niedostepny (brak uprawnien)", "level": "error"})
                return
            if not self._is_band_allowed():
                await ws.send_json({"type": "toast", "msg": "⛔ TX zablokowany — pasmo niedozwolone przez admina", "level": "error"})
                return
            if (await self._is_split_cross_band())[0]:
                await ws.send_json({"type": "toast", "msg": "⛔ TX zablokowany — split między pasmami", "level": "error"})
                return
            if getattr(self, "_vk_playing", None):
                return
            if not self._vk_path(uid, _slot).exists():
                await ws.send_json({"type": "toast", "msg": f"Brak nagrania w F{_slot}", "level": "error"})
                return
            asyncio.ensure_future(self._vk_play(uid, _slot))
            return

        if t == "voice_stop":
            self._vk_abort = True
            return

        # ── Operator chat (session-only - see App._chat_history) ───────────
        # Deliberately open to EVERY role, including viewer - this is plain
        # communication between whoever is watching/operating right now,
        # not a radio-control action, so it doesn't go through
        # _CONTROL_TYPES/_has_perm at all.
        if t == "chat_send":
            text = str(msg.get("text", "")).strip()[:_CHAT_MSG_MAX_LEN]
            if not text:
                return
            import datetime as _dt_chat
            sender = self.online_users.get(ws, {})
            chat_msg = {
                "type":      "text",
                "username":  sender.get("username", "?"),
                "callsign":  sender.get("callsign", ""),
                "role":      sender.get("role", role),
                "text":      text,
                "timestamp": _dt_chat.datetime.utcnow().isoformat() + "Z",
            }
            self._chat_history.append(chat_msg)
            if len(self._chat_history) > _CHAT_HISTORY_MAX:
                del self._chat_history[:-_CHAT_HISTORY_MAX]
            await self.hub.broadcast({"type": "chat_message", "message": chat_msg})
            return

        # ── Subscription channels — the client adds/removes channels when switching tabs
        if t == "subscribe":
            channels = msg.get("channels", [])
            if isinstance(channels, list):
                # 'set' replaces the whole channel set (used by setPage),
                # 'add' adds without removing (e.g. for extra features)
                mode = msg.get("mode", "set")
                if mode == "add":
                    await self.hub.subscribe(ws, channels)
                else:
                    await self.hub.set_channels(ws, channels)
                # Diagnostic for the "mobile FT8 tab gets nothing" report -
                # confirms whether the client's channel set actually ends
                # up containing 'ft8' after this call (cheap, one-shot per
                # connect, not in any hot path).
                print(f"[ws] subscribe: requested={channels} mode={mode} -> "
                      f"now={sorted(self.hub._subs.get(ws, set()))}", flush=True)
            return

        if t == "freq":
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            # FIX (2026-09-03, same audit as rotator/cw/webrtc_offer): the
            # granular per-operator "freq" permission was never checked
            # here - only rig capability (_feature_allowed) and radio_lock.
            # Rate-limited like the capability check below (freq fires up
            # to ~20x/s while dragging the VFO).
            if not self._has_perm(uid, role, "freq"):
                _now_pb = time.time()
                if _now_pb - getattr(self, "_freq_blocked_toast_at", 0) > 3.0:
                    self._freq_blocked_toast_at = _now_pb
                    await ws.send_json({"type": "toast", "msg": "⛔ Zmiana czestotliwosci niedostepna (brak uprawnien)", "level": "error"})
                return
            if not self._feature_allowed("freq_set", role):
                print(f"[rig] freq WS: BLOKADA _feature_allowed (role={role})")
                # Rate-limited toast (this message fires up to ~20x/s while
                # dragging the VFO - a naive toast-per-message would spam
                # the operator instead of informing them).
                _now_fb = time.time()
                if _now_fb - getattr(self, "_freq_blocked_toast_at", 0) > 3.0:
                    self._freq_blocked_toast_at = _now_fb
                    await ws.send_json({"type": "toast", "msg": "⛔ Zmiana częstotliwości niedostępna dla tego radia", "level": "error"})
                return
            hz = self._hz(msg.get("freq", self.rig.freq))
            if hz is None or await self._vfo_guard(ws, freq=hz):
                return
            # NOTE (perf): removed the per-freq print — while scrolling
            # the VFO, freq changes ~20x/s, the print was flooding the event loop.
            self.rig.freq = hz
            if not self.rig.sim:
                try:
                    await self.rig.set_freq(hz)
                except Exception as _e:
                    print(f"[rig] set_freq error: {_e}")
            await self.hub.broadcast({"type": "freq", "freq": hz}, skip=ws)

        elif t == "freq_get":
            await ws.send_json({"type": "freq", "freq": self.rig.freq})

        elif t == "mode":
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            if not self._has_perm(uid, role, "mode"):
                await ws.send_json({"type": "toast", "msg": "⛔ Zmiana trybu niedostepna (brak uprawnien)", "level": "error"})
                return
            if not self._feature_allowed("mode_set", role):
                await ws.send_json({"type": "toast", "msg": "⛔ Zmiana trybu niedostępna dla tego radia", "level": "error"})
                return
            mode = msg.get("mode") or self.rig.mode
            if not isinstance(mode, str):
                return
            bw = int(msg.get("bandwidth", self.rig.bw))
            # filterNum: 1/2/3 = FIL1/2/3, selects WHICH filter configured
            # in the radio's menu to use (CI-V 06 <mode> <fil>) — doesn't
            # change the filter's width, only which of the three "slots" is active.
            fil = msg.get("filterNum")
            fil = fil if fil in (1, 2, 3) else 0
            if self.rig.sim:
                self.rig.mode, self.rig.bw = mode, bw
                if fil:
                    self.rig.filter_num = fil
            else:
                await self._rig_set(ws, self.rig.set_mode(mode, bw, fil), mode)
            skip = ws if self.rig.mode == mode else None

            # We do NOT automatically enable BK-IN when switching to CW.
            # BK-IN (CI-V 16 47 01) makes the radio enter continuous TX
            # waiting for a signal from a physical CW key — undesired when
            # sending via CI-V cmd 17. The user can enable BK-IN manually
            # via the Break-In button in the radio features panel.

            await self.hub.broadcast({"type": "mode", "mode": self.rig.mode,
                                       "bandwidth": self.rig.bw,
                                       "filterNum": self.rig.filter_num}, skip=skip)

        elif t == "ft8_qsy":
            # Retune to an FT8/FT4 band from the list in the WSJT-X panel
            # (wj-band-select -> tuneToBand() in wsjtx.js). FIX: the
            # frontend had long been sending this message type ("one
            # atomic ft8_qsy command"), but the backend never had a
            # handler for it — so picking a band from the list did
            # nothing, the frequency never switched. Mode+filter are set
            # BEFORE the frequency (sequentially on the same CI-V
            # connection), as described in the comment in wsjtx.js — this
            # prevents a race between freq/mode sent separately.
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            if not (self._has_perm(uid, role, "freq") and self._has_perm(uid, role, "mode")):
                await ws.send_json({"type": "toast", "msg": "⛔ Zmiana pasma niedostepna (brak uprawnien)", "level": "error"})
                return
            if not (self._feature_allowed("freq_set", role)
                    and self._feature_allowed("mode_set", role)):
                await ws.send_json({"type": "toast", "msg": "⛔ Zmiana pasma niedostępna dla tego radia", "level": "error"})
                return
            # FIX: if an FT8 TX is in flight (PTT keyed) when the band is
            # clicked, the set_freq() write below used to race straight into
            # an actively-transmitting radio. The IC-7300 silently ignores a
            # frequency-set CI-V command while modulating (set_freq() is
            # fire-and-forget, no ACK is even checked) — this is why QSY
            # "sometimes worked, sometimes didn't", correlating exactly with
            # whether the automation happened to be mid-TX at click time, and
            # why stopping the automation first always fixed it. Same abort
            # signal already used for CQ/auto-QSO-start (see ~line 5580/5983)
            # cuts the in-flight TX short; then we wait briefly (bounded, NOT
            # the full _ft8_tx_lock/end-of-period hold in the TX finally: a
            # QSY is leaving this band, so there's no correspondent window
            # left to protect) for PTT to actually drop before retuning.
            if self._ft8_tx_lock.locked():
                self._ft8_tx_abort = True
                self._autoqso_tx_seq += 1      # nothing meant for the old band goes out on the new one
                for _ in range(20):  # up to ~1s
                    if not self.rig.ptt:
                        break
                    await asyncio.sleep(0.05)
                print(f"[ft8] QSY: aborted in-flight TX, ptt={self.rig.ptt} before retune")
            hz = self._hz(msg.get("freq", self.rig.freq))
            if hz is None or await self._vfo_guard(ws, freq=hz):
                return
            # The target band must be allowed (same as for CQ/TX) — checked
            # BEFORE changing the radio's state, otherwise the FT8 band
            # list would bypass the admin's block, which the normal band
            # selector respects.
            enabled = self.cfg.get("enabledBands")
            if enabled and self._get_band_for_freq(hz) not in enabled:
                await ws.send_json({"type": "toast",
                                     "msg": "⛔ QSY zablokowany — pasmo niedozwolone przez admina",
                                     "level": "error"})
                return
            # Digital mode FT8/FT4: always USB (+FIL1 on CI-V) - a project-
            # wide convention. "USB-D" is Icom CI-V terminology (internal
            # DATA/DSP mode) - it isn't a real Hamlib mode token, so rigctld
            # rejects it outright for a RigCAT-driven rig, and some older
            # Icoms have no digital-mode variant at all, only plain USB (the
            # IC-746 is CivRig now too, since 2026-09-02, but its profile's
            # data_mode_supported=False - see civ_profiles.py - for exactly
            # this reason; confirmed by the user 2026-09-01 while it was
            # still RigCAT-driven). The frontend always sends mode:'USB-D'
            # (it can't know which driver/model is active server-side) -
            # override it to plain USB whenever the active rig doesn't
            # actually support DATA mode, instead of trusting it blindly.
            _supports_data_mode = (isinstance(self.rig, CivRig)
                                    and self.rig.profile.get("data_mode_supported", True))
            _wanted_mode = msg.get("mode") or "USB-D"
            if _wanted_mode == "USB-D" and not _supports_data_mode:
                _wanted_mode = "USB"
            if self.rig.sim:
                self.rig.mode, self.rig.filter_num = _wanted_mode, 1
            else:
                await self._rig_set(ws, self.rig.set_mode(_wanted_mode, self.rig.bw, 1), _wanted_mode)
            self.rig.freq = hz
            if not self.rig.sim:
                # FIX: set_freq() is fire-and-forget (no ACK check, by
                # design — see the comment in civ.py, needed for a snappy
                # click-to-tune) AND it sets self.rig.freq optimistically
                # BEFORE even attempting the write. That means nothing in
                # the normal path ever notices when the write silently
                # doesn't land on the radio (seen live: USB CI-V + USB
                # audio share the IC-7300's single USB port, so a busy
                # moment on one can stall the other) — the UI/log looked
                # "successful" while the radio itself stayed on the old
                # freq. A band-select click is a deliberate, infrequent
                # action (unlike drag-tuning), so it can afford a live
                # read-back + a couple of retries to actually confirm the
                # radio moved, instead of firing blind.
                ok = False
                for attempt in range(3):
                    try:
                        await self.rig.set_freq(hz)
                    except Exception as e:
                        print(f"[ft8] ft8_qsy set_freq error (attempt {attempt+1}): {e!r}")
                        continue
                    live = await self.rig.get_freq_live()
                    if live is not None and abs(live - hz) < 10:
                        ok = True
                        break
                    print(f"[ft8] QSY: verify failed (attempt {attempt+1}), "
                          f"wanted {hz}Hz, radio reports {live!r}Hz — retrying")
                    await asyncio.sleep(0.15)
                if not ok:
                    print(f"[ft8] QSY: FAILED to confirm retune to {hz}Hz after 3 attempts")
                    await ws.send_json({"type": "toast",
                                         "msg": f"⛔ QSY nieudany — radio nie potwierdzilo zmiany na {hz/1e6:.3f} MHz (sprobuj ponownie)",
                                         "level": "error"})
                    return
            print(f"[ft8] QSY: {hz/1e6:.6f} MHz {self.rig.mode} FIL{self.rig.filter_num}")
            # Without skip=ws: unlike the regular freq/mode handlers, the
            # frontend's tuneToBand() does NOT update S.freq/S.mode
            # locally — the client that clicked the band also relies on this broadcast.
            await self.hub.broadcast({"type": "mode", "mode": self.rig.mode,
                                       "bandwidth": self.rig.bw,
                                       "filterNum": self.rig.filter_num})
            await self.hub.broadcast({"type": "freq", "freq": hz})

        elif t == "ptt":
            _ptt_recv_t0 = time.time()
            # FIX (found live 2026-09-02, see _feature_allowed's docstring):
            # this used to return silently for BOTH ptt:true and ptt:false
            # whenever _feature_allowed said no (e.g. an empty/stale
            # capabilities cache) - no toast, no log, the operator just saw
            # a PTT button that did nothing. Two changes: (1) only gate the
            # ON case here, same as the band/lock/cross-band checks right
            # below - PTT OFF must never be silently swallowed, or a
            # session that's actually keyed could get stuck transmitting
            # with no way to release it from this path; (2) tell the
            # operator why, instead of nothing.
            if bool(msg.get("ptt")) and not self._has_perm(uid, role, "ptt"):
                await ws.send_json({"type": "toast",
                                     "msg": "⛔ PTT niedostepny (brak uprawnien)",
                                     "level": "error"})
                return
            if bool(msg.get("ptt")) and not self._feature_allowed("ptt", role):
                await ws.send_json({"type": "toast",
                                     "msg": "⛔ PTT niedostępny dla tego radia (sprawdź panel funkcji radia)",
                                     "level": "error"})
                return
            # Block TX on a disallowed band
            if bool(msg.get("ptt")) and not self._is_band_allowed():
                await self.hub.broadcast({"type": "toast", "msg": "⛔ TX zablokowany — pasmo niedozwolone przez admina", "level": "error"})
                return
            # Block TX on a cross-band split — VFO-A and VFO-B on different
            # bands (protects the radio/antenna from transmitting on the wrong band)
            if bool(msg.get("ptt")):
                cross, band_a, band_b = await self._is_split_cross_band()
                if cross:
                    await self.hub.broadcast({"type": "toast",
                        "msg": f"⛔ TX zablokowany — split cross-band ({band_a} RX / {band_b} TX). Wylacz split lub ustaw VFO-B na to samo pasmo.",
                        "level": "error"})
                    return
            if not msg.get("ptt") and time.time() < self._cw_until:
                # PTT ends a CW text too: the keyer would go on keying the line
                try: await self._cw_stop()
                except Exception as e: print(f"[cw] stop error: {e}", flush=True)
            self.rig.ptt = bool(msg.get("ptt"))
            self._ptt_owner = ({"ws": ws, "uid": uid, "keep": None, "gone": None}
                               if self.rig.ptt else None)
            if not self.rig.sim:
                # Note on USB audio on the IC-7300: audio from USB only
                # modulates when the radio is in DATA mode (USB-D) - this
                # is a hardware limitation of the radio (DATA MOD=USB only
                # works in data mode; in plain USB the radio takes audio
                # from MIC). RCForb's "TXd" enters data mode for this
                # reason. We do NOT switch mode automatically, since USB-D
                # has different filters (user's concern). Instead: the user
                # transmits knowingly in USB-D (with the filter set wide in
                # the radio), OR sets DATA OFF MOD=USB in the radio so
                # plain USB also takes audio from USB. Auto-switching is
                # possible via the audio_tx_force_data_mode flag (OFF by
                # default - doesn't touch filters without user consent).
                _audio_tx = bool(getattr(self.audio, "tx_active", False))
                _force = self.cfg.get("audio_tx_force_data_mode", False)
                if (self.rig.ptt and _audio_tx and _force
                        and not getattr(self.rig, "data_mode", False)):
                    try:
                        base = self.rig.mode.replace("-D", "")
                        await self.rig.set_mode(base + "-D")
                        print(f"[ptt] Audio TX -> DATA ({base}-D) [force flag ON]", flush=True)
                        await self.hub.broadcast({"type": "mode", "mode": self.rig.mode})
                    except Exception as e:
                        print(f"[ptt] data mode error: {e}", flush=True)
                # FIX: releasing PTT used to send "1C 00 00" (PTT off)
                # THE INSTANT the button/key was released, regardless of
                # whether the TX audio pipeline still had mic audio queued
                # (WebRTC/network delivery is not instantaneous — there's
                # always some audio "in flight" that hasn't reached the
                # sound card yet). Confirmed via an independent SDR receiver (a real on-air effect, not the
                # local RX-monitor artifact already fixed separately in
                # ws.js): the tail end of speech was getting CLIPPED — the
                # carrier dropped before the last queued audio had actually
                # played, cutting off the end of a word/callsign
                # ("SQ3MZM" -> "...MAJ" instead of "...MIKE"). VOX ruled
                # out live (toggling the VOX function button caused no TX
                # reaction — it isn't what's keying this radio).
                # Fix: on PTT-off, wait (briefly, bounded) for the TX audio
                # queue to actually drain before sending the CI-V PTT-off
                # command — the same "let the tail finish before dropping
                # carrier" idea used elsewhere in this project for FT8 TX.
                if not self.rig.ptt:
                    _q = getattr(self.audio, "_webrtc_pcm_queue", None)
                    if _q is not None:
                        _drain_t0 = time.time()
                        _stable = 0
                        while time.time() - _drain_t0 < 1.5:  # safety cap — never hold PTT hostage
                            if _q.qsize() == 0:
                                _stable += 1
                                if _stable >= 2:  # empty on two consecutive checks (debounce)
                                    break
                            else:
                                _stable = 0
                            await asyncio.sleep(0.02)      # one frame
                        # The queue being empty only means Python handed
                        # the last audio to the sound card - its own output
                        # buffer (40 ms, see audio_stream.py) still has to
                        # play out, or the last syllable is clipped.
                        if getattr(self.audio, "tx_active", False):
                            await asyncio.sleep(0.04)
                        _drain_ms = (time.time() - _drain_t0) * 1000.0
                        if _drain_ms > 20:
                            print(f"[ptt] OFF: waited {_drain_ms:.0f}ms for the TX audio queue to drain "
                                  f"before dropping carrier (qsize={_q.qsize()})", flush=True)
                            _ptt_log_line(f"PTT OFF: waited {_drain_ms:.0f}ms for the TX audio queue "
                                          f"to drain before dropping carrier (qsize={_q.qsize()})")
                _ptt_t0 = time.time()
                _qsize_before = getattr(self.audio, "_webrtc_pcm_queue", None)
                _qsize_before = _qsize_before.qsize() if _qsize_before is not None else "?"
                try: await self.rig.set_ptt(self.rig.ptt)
                except: pass
                if msg.get("ptt") and not self.rig.ptt:
                    self._ptt_owner = None
                    await ws.send_json({"type": "toast", "msg": "⚠ Radio nie potwierdziło nadawania", "level": "error"})
                _ptt_ms = (time.time() - _ptt_t0) * 1000.0
                _pre_civ_ms = (_ptt_t0 - _ptt_recv_t0) * 1000.0  # our own gating/checks, before the CI-V call even starts
                if VERBOSE:
                    print(f"[ptt] {'ON' if self.rig.ptt else 'OFF'}: CI-V exchange took {_ptt_ms:.0f}ms, "
                          f"TX audio queue at request time={_qsize_before} frames "
                          f"(~{(_qsize_before*20) if isinstance(_qsize_before, int) else '?'}ms of unplayed audio)",
                          flush=True)
                _ptt_log_line(
                    f"PTT {'ON' if self.rig.ptt else 'OFF'}: "
                    f"server-side gating/checks={_pre_civ_ms:.0f}ms, "
                    f"CI-V exchange={_ptt_ms:.0f}ms, "
                    f"TX audio queue at request time={_qsize_before} frames "
                    f"(~{(_qsize_before*20) if isinstance(_qsize_before, int) else '?'}ms unplayed), "
                    f"audio.tx_active={getattr(self.audio, 'tx_active', '?')}"
                )
            await self.hub.broadcast({"type": "ptt", "ptt": self.rig.ptt})
            # TX watchdog: start a max-transmit-time timer. Configurable in
            # config.json ("tx_watchdog_s", default 180s = 3 minutes).
            # The watchdog protects against a PTT left on (e.g. the user
            # closed their laptop thinking TX was off, or Chrome froze mid-TX).
            if self.rig.ptt:
                asyncio.ensure_future(self._start_tx_watchdog())
            else:
                # Cancel the watchdog when PTT goes OFF (the user finished TX in time)
                if hasattr(self, '_tx_watchdog_task') and self._tx_watchdog_task:
                    self._tx_watchdog_task.cancel()
                    self._tx_watchdog_task = None

        elif t == "split":
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            # "split" is DELIBERATELY not gated by a per-user permission
            # (2026-09-03, explicit decision) - it's a general radio
            # capability (needed for PTT to work correctly with a
            # split-frequency setup), governed ONLY by the per-rig static
            # feature whitelist below (KONFIGURACJA -> FUNKCJE RADIA),
            # same as it works for every other operator. An earlier
            # version of this fix added a per-user "split" permission
            # check here - reverted per that decision.
            if not self._feature_allowed("split", role):
                await ws.send_json({"type": "toast", "msg": "⛔ Split niedostępny dla tego radia", "level": "error"})
                return
            on = bool(msg.get("split"))
            hz = self._hz(msg.get("freqB")) or self.rig.freq_b
            if await self._vfo_guard(ws, split=on, freq_b=hz):
                return
            if self.rig.sim:
                self.rig.split, self.rig.freq_b = on, hz
            else:
                if on and hz != self.rig.freq_b:      # the radio gets the VFO B seen on the page
                    await self._rig_set(ws, self.rig.set_freq_b(hz), "VFO B")
                await self._rig_set(ws, self.rig.set_split(on), "SPLIT")
            await self.hub.broadcast({"type": "split", "split": self.rig.split,
                                       "freqB": self.rig.freq_b})

        elif t == "freqB":
            # Set the VFO-B frequency without switching the active VFO
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            if not self._has_perm(uid, role, "freq"):
                await ws.send_json({"type": "toast", "msg": "⛔ Zmiana VFO-B niedostepna (brak uprawnien)", "level": "error"})
                return
            if not self._feature_allowed("freq_set", role):
                await ws.send_json({"type": "toast", "msg": "⛔ Zmiana VFO-B niedostępna dla tego radia", "level": "error"})
                return
            hz = self._hz(msg.get("freqB", self.rig.freq_b))
            if hz is None or await self._vfo_guard(ws, freq_b=hz):
                return
            self.rig.freq_b = hz
            if not self.rig.sim and hasattr(self.rig, 'set_freq_b'):
                try:
                    await self.rig.set_freq_b(hz)
                except Exception as _e:
                    print(f"[rig] set_freq_b error: {_e}")
            await self.hub.broadcast({"type": "freqB", "freqB": hz}, skip=ws)

        elif t == "vfo":
            # {type:'vfo', vfo:'VFOA'|'VFOB'} -> CI-V 07 00/01 (select the active VFO)
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            if not self._has_perm(uid, role, "freq"):
                await ws.send_json({"type": "toast", "msg": "⛔ Wybor VFO niedostepny (brak uprawnien)", "level": "error"})
                return
            if not self._feature_allowed("freq_set", role):
                await ws.send_json({"type": "toast", "msg": "⛔ Wybór VFO niedostępny dla tego radia", "level": "error"})
                return
            vfo = "VFOB" if str(msg.get("vfo", "VFOA")).upper() in ("VFOB", "B") else "VFOA"
            if vfo != getattr(self.rig, "vfo", "VFOA") and await self._vfo_guard(ws, swap=True):
                return
            if self.rig.sim:
                self.rig.vfo = vfo
            else:
                await self._rig_set(ws, self.rig.set_vfo(vfo), vfo)
            # To EVERYONE (no skip): the vfo state syncs the buttons on
            # every client, including the sender (idempotent).
            await self.hub.broadcast({"type": "vfo", "vfo": self.rig.vfo})

        elif t == "vfo_op":
            # {type:'vfo_op', op:'swap'|'equalize'}
            #   swap     -> CI-V 07 B0 (A<->B)
            #   equalize -> CI-V 07 A0 (A->B, copies freq/mode from A to B)
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            if not self._has_perm(uid, role, "freq"):
                await ws.send_json({"type": "toast", "msg": "⛔ Operacja VFO niedostepna (brak uprawnien)", "level": "error"})
                return
            if not self._feature_allowed("freq_set", role):
                await ws.send_json({"type": "toast", "msg": "⛔ Operacja VFO niedostępna dla tego radia", "level": "error"})
                return
            op = msg.get("op", "")
            if op not in ("swap", "equalize"):
                return
            if await self._vfo_guard(ws, **({"swap": True} if op == "swap" else {"freq_b": self.rig.freq})):
                return
            await self._rig_set(ws, self.rig.vfo_swap() if op == "swap" else self.rig.vfo_equalize(),
                                "A/B" if op == "swap" else "A=B")

            # After the operation, freq A is freshly read from the radio
            # (07 A0/B0 changes both VFO values) — in sim/fallback,
            # vfo_swap/vfo_equalize already updated self.rig.freq/freq_b locally.
            await self.hub.broadcast({"type": "freq", "freq": self.rig.freq})
            await self.hub.broadcast({"type": "freqB", "freqB": self.rig.freq_b})

        elif t == "preamp":
            # {type:'preamp', value: 0|1|2} -> CI-V 16 02 (0=OFF,1=P.AMP1,2=P.AMP2)
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            if not self._feature_allowed("mode_set", role):
                await ws.send_json({"type": "toast", "msg": "⛔ Preamp niedostępny dla tego radia", "level": "error"})
                return
            val = int(msg.get("value", 0))
            if val not in (0, 1, 2):
                return
            if not self.rig.sim:
                await self._rig_set(ws, self.rig.set_preamp(val), "P.AMP")
            else:
                self.rig.preamp = val
            await self.hub.broadcast({"type": "preamp", "value": self.rig.preamp})

        elif t == "attenuator":
            # {type:'attenuator', value: bool} -> CI-V 11 (00=OFF, 20=ON 20dB)
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            if not self._feature_allowed("mode_set", role):
                await ws.send_json({"type": "toast", "msg": "⛔ Attenuator niedostępny dla tego radia", "level": "error"})
                return
            val = bool(msg.get("value", False))
            if not self.rig.sim:
                await self._rig_set(ws, self.rig.set_attenuator(val), "ATT")
            else:
                self.rig.attenuator = val
            await self.hub.broadcast({"type": "attenuator", "value": self.rig.attenuator})

        elif t == "tuner":
            # {type:'tuner', value: bool} -> CI-V 1C 01 <00|01> (Tuner OFF/ON)
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            # No per-user permission (2026-09-03, same decision as "split" -
            # TUNER is a general radio capability, admin-controlled ONLY via
            # the per-rig static feature whitelist below, not per-operator).
            # Previously piggybacked on "mode_set" (a rig-capability check
            # that has nothing to do with tuner) - now checks its own
            # dedicated "tuner" feature (features.py).
            if not self._feature_allowed("tuner", role):
                await ws.send_json({"type": "toast", "msg": "⛔ Tuner niedostępny dla tego radia", "level": "error"})
                return
            val = bool(msg.get("value", False))
            if not self.rig.sim:
                await self._rig_set(ws, self.rig.set_tuner(val), "TUNER")
            else:
                self.rig.tuner = val
            await self.hub.broadcast({"type": "tuner", "value": self.rig.tuner})

        elif t == "tuner_autotune":
            # {type:'tuner_autotune'} -> CI-V 1C 01 01 + 1C 01 02 (START of
            # the auto-tuning cycle). A one-shot action — generates a short
            # low-power TX signal.
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            # No per-user permission (2026-09-03, same decision as "split"/
            # "tuner" above) - governed only by the per-rig static feature
            # whitelist. Previously piggybacked on "ptt" (it does trigger a
            # short TX, but that doesn't mean it should share PTT's
            # permission - a rig without RigCAT autotune support, or one
            # the admin wants to keep off, is now its own toggle).
            if not self._feature_allowed("autotune", role):
                await ws.send_json({"type": "toast", "msg": "⛔ Autotune niedostępny dla tego radia", "level": "error"})
                return
            if not self._is_band_allowed():
                await ws.send_json({"type": "toast", "msg": "⛔ TX zablokowany — pasmo niedozwolone przez admina", "level": "error"})
                return
            if (await self._is_split_cross_band())[0]:
                await ws.send_json({"type": "toast", "msg": "⛔ TX zablokowany — split między pasmami", "level": "error"})
                return
            if not self.rig.sim:
                try:
                    await self.rig.start_tuner_autotune()
                except Exception as e:
                    print(f"[rig] start_tuner_autotune error: {e}")
                    await ws.send_json({"type": "toast", "msg": f"⛔ {e}", "level": "error"})
                    return
            else:
                self.rig.tuner = True
            await self.hub.broadcast({"type": "tuner", "value": self.rig.tuner})
            await self.hub.broadcast({"type": "toast", "message": "Tuner: autotune w trakcie..."})

        elif t == "level":
            # The UI sends: {type:'level', param:'AF', value:50}
            lvl = msg.get("param") or msg.get("level", "RFPOWER")
            val = int(msg.get("value", 0))
            if lvl == "RFPOWER" and not self._feature_allowed("tx_power", role):
                # Rate-limited (this can fire rapidly while dragging a slider)
                _now_lb = time.time()
                if _now_lb - getattr(self, "_level_blocked_toast_at", 0) > 3.0:
                    self._level_blocked_toast_at = _now_lb
                    await ws.send_json({"type": "toast", "msg": "⛔ Regulacja mocy TX niedostępna dla tego radia", "level": "error"})
                return
            # Save in state
            if lvl == "AF":      self.rig.af_gain  = val
            if lvl == "RFPOWER": self.rig.rf_power = val
            if lvl == "SQL":     self.rig.squelch  = val
            if not self.rig.sim:
                if not await self._rig_set(ws, self.rig.set_level(lvl, val), str(lvl)):
                    return
            # Broadcast to other clients
            await self.hub.broadcast({"type":"level","param":lvl,"value":val}, skip=ws)

        elif t == "wsjtx_tx_start":
            # WSJT-X starts transmitting — notify the client's browser
            # so it starts the TX microphone (getUserMedia -> Opus -> WS)
            await self.hub.broadcast({"type": "wsjtx_tx_start"}, skip=ws)

        elif t == "wsjtx_tx_stop":
            # WSJT-X finishes transmitting — stop the TX microphone in the browser
            await self.hub.broadcast({"type": "wsjtx_tx_stop"}, skip=ws)

        elif t == "ft8_tx":
            # Our own FT8 transmitter: PTT ON -> generate+stream audio -> PTT OFF.
            # msg: {call_to, call_de, report (grid/report/RRR/73/...), rFlag?,
            #       audioFreq? — optional TX audio freq override (Hz)}
            call_to = (msg.get("callTo") or "").strip().upper()
            call_de = (msg.get("callDe") or "").strip().upper()
            report  = (msg.get("report") or "").strip()
            r_flag  = bool(msg.get("rFlag", False))
            audio_freq_override = msg.get("audioFreq")  # None albo Hz
            # Hound runs its OWN independent state machine client-side
            # (wsjtx.js's _hound.*) and must never touch self._qso_engine -
            # FIX (live-seen 2026-09-02): Hound's Tx1 ("FOXCALL MYCALL
            # MYGRID") looks structurally identical to a normal manual
            # grid-call to the generic logic below, which used to
            # auto-start a REGULAR tracked QSO with the Fox's callsign
            # (is_grid matched MYGRID). When the Fox later sent a plain
            # (non-combined) RR73, the main engine independently saw it as
            # its OWN partner's sign-off and replied with an extra, spec-
            # violating "73" on top of Hound's own correct, silent
            # completion (see [[ft8_timer_hound_ui_fixes_2026-09-02]]).
            is_hound = bool(msg.get("isHound", False))
            if not call_to or not call_de or not report:
                await ws.send_json({"type": "ft8_tx_error", "error": "Brak callTo/callDe/report"})
                return
            # Only the operator holding the radio, with the PTT permission
            _sender_uid = uid
            can, why = self._can_control_radio(ws, role)
            if can and not self._has_perm(uid, role, "ptt"):
                can, why = False, "FT8 TX niedostepny (brak uprawnien PTT)"
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            # The same message is on the air right now (a second press)
            if not is_hound and self._ft8_on_air == (call_to, report, r_flag):
                return
            # Track WHO last initiated FT8 TX - needed (a) to auto-save
            # finished QSOs to the right log, (b) as a safety net in
            # _ft8_tx_sequence_inner (the automation's continuation must
            # stop if the radio was taken over by someone else in the
            # meantime). Updated on EVERY call, not just CQ - previously a
            # manual call to a station (without CQ) left this field
            # untouched/stale.
            if _sender_uid:
                self._autoqso_uid = _sender_uid
            await self._auto_start_here()
            if call_to == "CQ":
                self._auto_skip.clear()
            else:
                self._auto_skip.discard(qso_engine.base_call(call_to))
            # If audioFreq was given — override the TX freq BEFORE encoding.
            # Used by Hound mode, which transmits on different frequencies
            # (CQ call >1000Hz, then R+RPT in the Fox's 300-540 Hz slot). We
            # don't respect self._ft8_tx_frozen here since Hound mode knows
            # what it's doing - we don't want freeze to block it.
            if audio_freq_override is not None:
                try:
                    new_freq = int(audio_freq_override)
                    if 100 <= new_freq <= 5000:  # sensowny zakres audio FT8
                        self._ft8_tx_freq_hz = new_freq
                        await self.hub.broadcast({"type": "ft8_tx_freq",
                                                   "freqHz": self._ft8_tx_freq_hz,
                                                   "frozen": self._ft8_tx_frozen})
                except (ValueError, TypeError):
                    pass  # silently ignore a bad audioFreq
            # OUR period is the opposite of the one that station transmits in,
            # whatever message goes first. While the automation works with
            # another station, its period stays and this message carries its own.
            is_grid = (len(report) in (4, 6) and report.upper() != "RR73" and
                       report[:2].isalpha() and report[2:4].isdigit())
            other_qso = (self._qso_engine.is_active() and
                         self._qso_engine.partner_call != call_to)
            tx_period = None
            if call_to != "CQ":
                tx_period = self._period_for_call(call_to)
                if tx_period and self._ft8_tx_period != tx_period and (is_grid or is_hound or not other_qso):
                    self._ft8_tx_period = tx_period
                    print(f"[ft8] Period for {call_to}: {tx_period}")
                    await self.hub.broadcast({"type": "ft8_tx_period", "period": tx_period})
            # If the automation is on and we're sending a grid (Tx2) or a
            # CQ to a specific station — automatically put the engine into
            # CALLING state so the automation can react to the reply without needing a double-click
            if self._auto_seq_enabled and call_to != "CQ" and not is_hound:
                # FIX:
                # this path (manually typing/sending a grid to a NAMED
                # station, without ever calling CQ or clicking a decoded
                # row first) never synced the engine's my_call/my_grid to
                # the operator's actual profile - unlike the "CQ" branch
                # below (~line 5721) and ft8_start_auto_qso (~line 6093),
                # which both do. self._qso_engine.my_call was left at
                # whatever it was constructed with (a stale default), so
                # EVERY incoming reply's "is this addressed to us"
                # comparison silently failed - the automation was
                # transmitting as the operator's real callsign (taken from
                # elsewhere) but listening for a DIFFERENT one. Total
                # silence on replies, with no error, so the automation did not react to the reply. Same sync logic as
                # the other two call sites.
                _ui = self.online_users.get(ws, {})
                _ucall = (_ui.get("callsign") or "").strip().upper()
                _uuid = _ui.get("user_id")
                if _ucall:
                    _uobj = self.find_user_by_id(_uuid) or {}
                    _ugrid = (_uobj.get("locator") or LOCATOR).strip().upper()[:4]
                    if (self._qso_engine.my_call != _ucall or
                            self._qso_engine.my_grid != _ugrid):
                        self._qso_engine.my_call = _ucall
                        self._qso_engine.my_grid = _ugrid
                        print(f"[autoqso] Manual-call operator sync: {_ucall} / {_ugrid}")
                # If we're calling a specific station while the CQ loop is
                # running - stop the CQ. Otherwise CQ and the station call
                # fight over TX (the same conflict as CQ with a stale QSO).
                # Calling a station takes priority.
                if self._cq_calling:
                    print(f"[cq] Stopping CQ - the user is calling a specific station {call_to}")
                    self._stop_cq_calling()
                print(f"[autoqso] ft8_tx check: auto_seq={self._auto_seq_enabled} call_to={call_to} report={report!r} is_grid={is_grid} state={self._qso_engine.state}")
                if is_grid and (other_qso or not self._qso_engine.is_active()):
                    if other_qso:
                        print(f"[autoqso] {call_to} called instead of {self._qso_engine.partner_call}")
                    self._qso_engine.abort_qso()
                    self._qso_engine.grid_exchange = self._grid_contest(_uuid)
                    self._qso_engine.start_qso(call_to)
                    print(f"[autoqso] Manual TX grid -> auto-start QSO with {call_to}")
                    # The period set above holds for the whole QSO; when the
                    # station has not been heard yet, its first reply sets it.
                    self._qso_period_locked = tx_period is not None
                    await self.hub.broadcast({"type": "auto_qso_status",
                                               "state": self._qso_engine.state,
                                               "partner": self._qso_engine.partner_call})
            # ── CQ: periodic calling (not a one-shot) ──────────────────────
            # When the user calls CQ, we start a loop that repeats CQ every
            # full period (2 windows) until someone answers or the
            # user/timer stops it. That's how real WSJT-X behaves - we
            # don't know if someone will answer the 1st or the 4th CQ.
            if call_to == "CQ":
                # CRITICAL: starting a CQ must clear an unfinished QSO.
                # Without this, if you previously called a station
                # (start_qso -> ST_CALLING state, partner_call set) and
                # didn't finish the QSO, the state machine stays in the old
                # state. Then a CONFLICT appears: the CQ loop is running,
                # but the engine still tries to finish the old QSO per the
                # old state -> the automation "goes haywire", backend and
                # UI drift apart. Resetting the state before CQ fixes this.
                if self._qso_engine.state != qso_engine.ST_IDLE:
                    print(f"[cq] Resetting an unfinished QSO ({self._qso_engine.state}, "
                          f"partner={self._qso_engine.partner_call}) before CQ")
                    self._qso_engine.abort_qso()
                    self._autoqso_tx_seq += 1  # see the comment at REST /api/ft8/halt
                # FIX. Every OTHER path
                # that ends a QSO (auto-complete at line ~8253, give-up at
                # 7860/8019, manual abort at 6639/7009/3677, manual call to
                # a station at 6955) already unlocks _qso_period_locked -
                # starting a fresh CQ was the one path that didn't. If the
                # PREVIOUS QSO had locked the period (e.g. to 2), that stale
                # lock survived into the new CQ, so when someone answers,
                # _send_auto_tx's "if not _qso_period_locked" guard (see
                # _period_from_epoch) skips recomputing the period from
                # THIS caller's actual recvEpoch and keeps the old, now
                # WRONG parity - our reply then waits for the next
                # occurrence of that wrong period, one full period late.
                self._qso_period_locked = False
                # Also abort any in-flight TX sequencer
                if self._ft8_tx_lock.locked():
                    self._ft8_tx_abort = True
                # CRITICAL: set the OPERATOR's callsign in the engine
                # BEFORE calling CQ. The engine starts with
                # my_call=CALLSIGN from the config (a placeholder XX0XXX /
                # club callsign); the operator's callsign used to be set
                # ONLY when clicking a station (ft8_start_auto_qso).
                # Without this, replies to our CQ ("XX0XXX XXX ...") were
                # rejected in on_decode as "not for us" (call_to !=
                # my_call) -> the automation was DEAF to callers.
                _ui = self.online_users.get(ws, {})
                _ucall = (_ui.get("callsign") or "").strip().upper() or \
                         (call_de or "").upper()
                _uuid = _ui.get("user_id")
                if _uuid:
                    self._autoqso_uid = _uuid  # for auto-saving the QSO on completion
                if _ucall:
                    _uobj = self.find_user_by_id(_uuid) or {}
                    _ugrid = (_uobj.get("locator") or LOCATOR).strip().upper()[:4]
                    if (self._qso_engine.my_call != _ucall or
                            self._qso_engine.my_grid != _ugrid):
                        self._qso_engine.my_call = _ucall
                        self._qso_engine.my_grid = _ugrid
                        print(f"[cq] CQ operator: {_ucall} / {_ugrid}")
                self._cq_call_de = call_de
                self._cq_report = report
                if not self._cq_calling:
                    self._cq_calling = True
                    if self._cq_task and not self._cq_task.done():
                        self._cq_task.cancel()
                    self._cq_task = asyncio.create_task(self._cq_calling_loop())
                    print(f"[cq] Started periodic CQ calling: {call_de} {report}")
                else:
                    print(f"[cq] CQ already active - updating the content")
                # Broadcast the reset state to the UI (so the frontend doesn't stay with the old one)
                await self.hub.broadcast({"type": "auto_qso_status",
                                           "state": self._qso_engine.state,
                                           "partner": None})
                return
            # FIX. should_retransmit()'s whole timer is driven by
            # self._qso_engine.last_tx_at, but record_tx_sent() (the only
            # thing that sets it) used to be called ONLY from _send_auto_tx
            # - the AUTOMATIC reply path. A manually-triggered transmission
            # like this one never told the engine "we just transmitted", so
            # should_retransmit() saw last_tx_at=None forever and the retry
            # timer never armed for a QSO that was manually started. Any
            # actual transmission - manual or automatic - should count.
            if self._qso_engine.is_active() and self._qso_engine.partner_call == call_to:
                self._qso_engine.record_tx_sent()
                # FIX. record_tx_sent() above
                # fixes WHEN the retry timer fires, but _check_retry_or_giveup
                # resends self._last_auto_tx_action - which used to be set
                # ONLY inside _send_auto_tx (the automatic reply path). A
                # macro (F1-F6) sent manually here never went through
                # _send_auto_tx, so the retry timer had no idea WHAT to
                # repeat - it kept resending whatever the LAST automatic
                # reply happened to be (stale, or nothing at all), not the
                # macro the operator actually just chose. Every manual send
                # now updates it too, so a manually-picked macro gets
                # retried with its own content, same as an automatic one.
                if re.fullmatch(r"R?[+-]\d{1,2}", report):
                    self._qso_engine.record_sent_report(report.lstrip("R"))     # this one goes to the log
                    await self.hub.broadcast({"type": "auto_qso_status", "state": self._qso_engine.state,
                                              "partner": call_to, "rstSent": report.lstrip("R")})
                self._last_auto_tx_action = {'call_to': call_to, 'call_de': call_de,
                                              'report_or_grid': report, 'r_flag': r_flag}
            # The latest message wins: a number from the same counter as the
            # automation, so one still waiting for its window is dropped.
            asyncio.create_task(self._ft8_tx_sequence(call_to, call_de, report, r_flag,
                                                      tx_seq=self._reserve_tx_seq(), period=tx_period))

        elif t == "digi_open":
            self._digi.open(ws)
            await self.hub.subscribe(ws, ["digi"])
            await ws.send_json(self._digi.state())
            await ws.send_json({"type": "digi_text", "text": self._digi.text, "snapshot": True})

        elif t == "digi_close":
            self._digi.close(ws)
            await self.hub.unsubscribe(ws, ["digi"])

        elif t == "digi_set":
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            if not self._digi.tx_on:
                self._digi.set(msg)
            if "mode" in msg and (self._cq_calling or self._qso_engine.is_active()):
                await ws.send_json({"type": "toast", "level": "warn",
                                    "msg": "Automat FT8/FT4 nadal pracuje w tle — zatrzymasz go przyciskiem STOP TX w oknie FT8"})
            await self._digi.send_state()
            # A mode picked in the window needs the modulation from the computer
            if "mode" in msg and not self._digi.data_ok() and not self.rig.ptt:
                await self._ws_msg({"type": "ft8_qsy", "freq": self.rig.freq, "mode": "USB-D"}, ws, role)

        elif t == "digi_send":
            can, why = self._can_control_radio(ws, role)
            if can and not self._has_perm(uid, role, "ptt"):
                can, why = False, "PTT niedostepny (brak uprawnien)"
            if can and not self._is_band_allowed():
                can, why = False, "TX zablokowany — pasmo niedozwolone przez admina"
            if can and (await self._is_split_cross_band())[0]:
                can, why = False, "TX zablokowany — split między pasmami"
            if can:
                why = await self._digi.send(ws, uid, msg.get("text", ""))
            if why:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})

        elif t == "digi_split":
            can, why = self._can_control_radio(ws, role)
            if can and not self._feature_allowed("split", role):
                can, why = False, "Split niedostępny dla tego radia"
            if can and not (self._has_perm(uid, role, "freq") and self._feature_allowed("freq_set", role)):
                can, why = False, "Zmiana VFO-B niedostepna (brak uprawnien)"
            if can:
                try:
                    why = await self._digi.split(bool(msg.get("on")))
                except Exception as e:
                    print(f"[digi] split: {e!r}", flush=True)
                    why = "Radio nie potwierdziło ustawienia VFO B"
            if why:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})

        elif t == "digi_halt":
            self._digi.halt()

        elif t == "ft8_tx_stop":
            # Stop TX from the frontend (HALT button, safety timer expiry).
            # Stops periodic CQ and the current transmission.
            print("[ft8] ft8_tx_stop - stopping TX and CQ")
            if msg.get("hound"):
                # Hound has ended: only its own message still waiting is dropped
                if not self._qso_engine.is_active() and not self._cq_calling:
                    self._autoqso_tx_seq += 1
                    self._ft8_tx_abort = True
                return
            self._digi.halt()
            self._skip_partner()
            self._ft8_tx_abort = True
            self._autoqso_tx_seq += 1  # see the comment at REST /api/ft8/halt
            self._tune_stop = True
            self._stop_cq_calling()
            # ALSO stop the QSO automation engine, not just the physical TX
            # — without this, HALT only interrupted the current audio
            # transmission, but the engine (self._qso_engine) stayed in its
            # state (e.g. mid-conversation with a partner) and on the NEXT
            # decode from that station (or its own retransmit from the
            # timer) would schedule a NEW transmission on its own —
            # symptom: "I hit HALT and the automation still pushes out a
            # transmission from memory after a while".
            if self._qso_engine.is_active():
                print(f"[autoqso] HALT: aborting QSO with {self._qso_engine.partner_call}")
                self._qso_engine.abort_qso()
                self._qso_period_locked = False
                await self.hub.broadcast({"type": "auto_qso_status",
                                           "state": self._qso_engine.state,
                                           "partner": None})
            try:
                if not self.rig.sim:
                    await self.rig.set_ptt(False)
                self.rig.ptt = False
                await self.hub.broadcast({"type": "ptt", "ptt": False})
            except Exception:
                pass

        elif t in ("ft8_tune", "digi_level"):
            # Transmit a steady 1500Hz tone for X seconds, for ATU/antenna tuning.
            # The user can abort by sending ft8_tune_stop.
            # Note: cross-band split and radio_lock are checked.
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            if not self._has_perm(uid, role, "ptt"):
                await ws.send_json({"type": "toast", "msg": "⛔ TUNE niedostepny (brak uprawnien)", "level": "error"})
                return
            # The level found applies to every operator, like the slider in
            # the configuration, so it needs the same permission.
            if t == "digi_level" and not self._has_perm(uid, role, "settings"):
                await ws.send_json({"type": "toast", "msg": "⛔ Poziom nadawania ustawia administrator", "level": "error"})
                return
            cross, band_a, band_b = await self._is_split_cross_band()
            if cross:
                await ws.send_json({"type": "toast",
                    "msg": f"⛔ TUNE zablokowany — split cross-band ({band_a} RX / {band_b} TX)",
                    "level": "error"})
                return
            duration = float(msg.get("duration", 10.0))
            duration = max(1.0, min(30.0, duration))
            tone_hz = float(msg.get("tone", 1500.0))
            if not self._is_band_allowed():
                await ws.send_json({"type": "toast", "msg": "⛔ TX zablokowany — pasmo niedozwolone przez admina", "level": "error"})
                return
            self._tune_task = asyncio.ensure_future(
                self._find_level(ws) if t == "digi_level" else self._start_tune(duration, tone_hz, ws))

        elif t == "ft8_tune_stop":
            self._tune_stop = True

        elif t == "cw_rx_enable":
            # CW decoder — "each in their own window" model. The engine is
            # global (one model, one task), but multiple operators may open the
            # decoder at once. We track VIEWERS: the task runs while at least one
            # operator has the window open, and stops when the last one closes it
            # or disconnects. This gives everyone the live text, computes it only
            # once, and never burns CPU when nobody is watching.
            _en = bool(msg.get("enabled", True))
            if not hasattr(self, "_cw_viewers"):
                self._cw_viewers = set()
            if _en:
                self._cw_viewers.add(ws)
            else:
                self._cw_viewers.discard(ws)
            _want = len(self._cw_viewers) > 0
            if self.audio:
                self.audio.cw_rx_enabled = _want
            if _want and not getattr(self, "_cw_task", None):
                self._cw_task = asyncio.create_task(self._cw_decode_loop())
                print(f"[deepcw] decoder ENABLED (viewers: {len(self._cw_viewers)})",
                      flush=True)
            elif not _want:
                _t = getattr(self, "_cw_task", None)
                if _t:
                    _t.cancel()
                    self._cw_task = None
                if deepcw_engine is not None:
                    deepcw_engine.reset()
                print("[deepcw] decoder disabled (no viewers)", flush=True)
            # If a new viewer joined an already-running decoder, send them the
            # current state so their window opens in sync (no rozjazd).
            if _en and _want:
                try:
                    await ws.send_str(json.dumps({"type": "cw_rx_state",
                                                  "enabled": True}))
                except Exception:
                    pass

        elif t == "ft8_rx_enable":
            # Turns the shared RX decoder on/off (for ALL clients, see the
            # broadcast below) - without this gate, any viewer could
            # remotely kill decoding for everyone, including the operator
            # holding the TRX.
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            enabled = bool(msg.get("enabled", True))
            mode = self._ft8_decode_mode  # "FT8" or "FT4"
            # Record who enabled it (for auto-stop on disconnect / releasing
            # the radio). uid is fetched from online_users since _ws_msg
            # doesn't have it as a parameter.
            sender_uid = self.online_users.get(ws, {}).get("user_id", "")
            if enabled:
                self._ft8_rx_owner_uid = sender_uid
                print(f"[ft8rx] ENABLED ({mode}) by uid={sender_uid}", flush=True)
            else:
                self._ft8_rx_owner_uid = None
                print(f"[ft8rx] disabled ({mode})", flush=True)
            self._ft8_rx_enabled = enabled
            # Forward to Rust — ham_audio.exe starts/stops the decode loop
            if self.rust_audio:
                await self.rust_audio.ft8_enable_rx(enabled, mode)
            await self.hub.broadcast({"type": "ft8_rx_status", "enabled": enabled})
            await self.hub.broadcast({"type": "wsjtx_status", "running": enabled,
                                       "decoding": enabled, "transmit": False})

        elif t == "ft8_set_tx_freq":
            # Set the target TX frequency (e.g. dragging the TX marker on
            # the waterfall). Respects freeze and split mode (min
            # frequency). This is the TX parameter (where transmission will
            # actually go), unlike ft8_set_rx_freq (deliberately without a
            # gate - see the comment there) - this requires holding the radio.
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            if self._ft8_tx_frozen and not msg.get("manual"):
                # Frozen — ignore AUTOMATIC change requests, reply with the
                # current state. A manual change (operator dragging the TX
                # marker / typing the TX field, manual=True) is allowed even
                # when frozen: Hold only stops TX from following the
                # correspondent, it shouldn't lock the operator out.
                await ws.send_json({"type": "ft8_tx_freq", "freqHz": self._ft8_tx_freq_hz,
                                     "frozen": True})
                return
            freq = msg.get("freqHz")
            try:
                freq = float(freq)
            except (TypeError, ValueError):
                return
            if self._ft8_split_enabled and freq < self._ft8_split_min_hz:
                freq = self._ft8_split_min_hz
            freq = max(200.0, min(2900.0, freq))
            self._ft8_tx_freq_hz = freq
            await self.hub.broadcast({"type": "ft8_tx_freq", "freqHz": freq,
                                       "frozen": self._ft8_tx_frozen})

        elif t == "ft8_set_rx_freq":
            # Set the RX marker (Rx Frequency panel) — completely
            # independent of TX, no split/lock logic (you can listen
            # anywhere in the band). DELIBERATELY without _can_control_radio -
            # this is only where we're LISTENING, it doesn't affect TX or
            # other clients in a way that would require owning the radio.
            freq = msg.get("freqHz")
            try:
                freq = float(freq)
            except (TypeError, ValueError):
                return
            freq = max(200.0, min(2900.0, freq))
            self._ft8_rx_freq_hz = freq
            await self.hub.broadcast({"type": "ft8_rx_freq", "freqHz": freq})

        elif t == "ft8_set_both_freq":
            # A left click on the waterfall (away from existing markers)
            # sets BOTH markers (RX and TX) at once to the same new
            # position. Each can then be dragged separately
            # (ft8_set_tx_freq / ft8_set_rx_freq). Unlike plain
            # ft8_set_rx_freq - this click typically means "I'm picking
            # this station to call", i.e. it actually targets TX, so
            # (unlike just moving the RX marker) it requires holding the radio.
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            freq = msg.get("freqHz")
            try:
                freq = float(freq)
            except (TypeError, ValueError):
                return
            freq = max(200.0, min(2900.0, freq))
            self._ft8_rx_freq_hz = freq
            if not self._ft8_tx_frozen:
                tx_freq = freq
                if self._ft8_split_enabled and tx_freq < self._ft8_split_min_hz:
                    tx_freq = self._ft8_split_min_hz
                self._ft8_tx_freq_hz = tx_freq
            await self.hub.broadcast({"type": "ft8_rx_freq", "freqHz": self._ft8_rx_freq_hz})
            await self.hub.broadcast({"type": "ft8_tx_freq", "freqHz": self._ft8_tx_freq_hz,
                                       "frozen": self._ft8_tx_frozen})

        elif t == "ft8_rx_eq_tx":
            # "RX=TX" button: moves the RX marker to the current TX position.
            # DELIBERATELY without _can_control_radio - just the RX marker,
            # see the comment at ft8_set_rx_freq.
            self._ft8_rx_freq_hz = self._ft8_tx_freq_hz
            print(f"[ft8] RX=TX -> {self._ft8_rx_freq_hz:.0f}Hz")
            await self.hub.broadcast({"type": "ft8_rx_freq", "freqHz": self._ft8_rx_freq_hz})

        elif t == "ft8_tx_eq_rx":
            # "TX=RX" button: the reverse of the above - moves the TX
            # marker to the current RX position. Respects freeze (Hold Tx
            # Freq) and split mode (min frequency) the same way as manually
            # dragging the TX marker (ft8_set_tx_freq above). TX marker ->
            # requires holding the radio, same as ft8_set_tx_freq.
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            if self._ft8_tx_frozen:
                await ws.send_json({"type": "ft8_tx_freq", "freqHz": self._ft8_tx_freq_hz,
                                     "frozen": True})
                return
            freq = self._ft8_rx_freq_hz
            if self._ft8_split_enabled and freq < self._ft8_split_min_hz:
                freq = self._ft8_split_min_hz
            freq = max(200.0, min(2900.0, freq))
            self._ft8_tx_freq_hz = freq
            print(f"[ft8] TX=RX -> {freq:.0f}Hz")
            await self.hub.broadcast({"type": "ft8_tx_freq", "freqHz": freq,
                                       "frozen": self._ft8_tx_frozen})

        elif t == "ft8_toggle_tx_freeze":
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            self._ft8_tx_frozen = bool(msg.get("frozen", not self._ft8_tx_frozen))
            print(f"[ft8] TX {'FROZEN' if self._ft8_tx_frozen else 'unfrozen'} @ {self._ft8_tx_freq_hz:.0f}Hz"
                  + (" — RX will automatically follow calls addressed to us" if self._ft8_tx_frozen else ""))
            await self.hub.broadcast({"type": "ft8_tx_freq", "freqHz": self._ft8_tx_freq_hz,
                                       "frozen": self._ft8_tx_frozen})

        elif t == "ft8_toggle_split":
            # Reserved mechanism (see the comment at self._ft8_split_enabled
            # in __init__) - currently no caller in the frontend, but since
            # it controls the TX frequency threshold, it gets the same gate
            # as the rest of the TX parameters in this block for consistency.
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            self._ft8_split_enabled = bool(msg.get("enabled", not self._ft8_split_enabled))
            min_hz = msg.get("minHz")
            if min_hz is not None:
                try:
                    self._ft8_split_min_hz = max(200.0, min(2900.0, float(min_hz)))
                except (TypeError, ValueError):
                    pass
            # If split is enabled and the current TX freq is below the threshold, raise it
            if self._ft8_split_enabled and self._ft8_tx_freq_hz < self._ft8_split_min_hz:
                self._ft8_tx_freq_hz = self._ft8_split_min_hz
            print(f"[ft8] SPLIT {'enabled' if self._ft8_split_enabled else 'disabled'} (min={self._ft8_split_min_hz:.0f}Hz)")
            await self.hub.broadcast({"type": "ft8_split_status",
                                       "enabled": self._ft8_split_enabled,
                                       "minHz": self._ft8_split_min_hz})
            await self.hub.broadcast({"type": "ft8_tx_freq", "freqHz": self._ft8_tx_freq_hz,
                                       "frozen": self._ft8_tx_frozen})

        # ── QSO automation (full FT8 automation) ──────────────────────────────
        elif t == "ft8_toggle_auto_seq":
            # NOTE: the automation is ALWAYS active since we removed the
            # toggle from the UI. We only get this message for JS/WS
            # handshake compatibility — we ignore the 'enabled' content and always return true.
            self._auto_seq_enabled = True
            await self.hub.broadcast({"type": "auto_seq_status",
                                       "enabled": True,
                                       "state": self._qso_engine.state,
                                       "partner": self._qso_engine.partner_call,
                                       "operatorPresent": self._ft8_operator_present})

        elif t == "ft8_timer_expired":
            # The FT8 safety timer (WSJT-X's "Tx Watchdog") expired on the
            # frontend (FT8Timer._stopTX() in wsjtx.js) - the frontend
            # already called WSJTX.haltTx() (aborts the CURRENT
            # transmission), but without THIS flag the automation would
            # catch the next caller again in a moment, which made the
            # whole timer useless (it was supposed to guard the max
            # transmit time, but only aborted at
            # most one send). _process_auto_qso checks this flag right at
            # the start and ignores everything until ft8_timer_confirm arrives.
            self._ft8_operator_present = False
            print("[autoqso] Safety timer expired — automation locked until confirmed")

        elif t == "ft8_timer_confirm":
            self._ft8_operator_present = True
            self._auto_skip.clear()         # the timer ended that contact, not the operator
            print("[autoqso] Operator confirmed presence — automation unlocked")

        elif t == "ft8_start_auto_qso":
            call_de = (msg.get("callDe") or "").strip().upper()
            if not call_de or call_de == "CQ":
                return
            if not self._auto_seq_enabled:
                await ws.send_json({"type": "auto_qso_error",
                                     "error": "Wlacz najpierw Auto-Sequencing"})
                return
            # Update the QSO engine's callsign/grid to the currently logged-in user
            user_info = self.online_users.get(ws, {})
            user_call = user_info.get("callsign", "").strip().upper()
            user_uid  = user_info.get("user_id")
            # Only the operator holding the radio, with the PTT permission
            can, why = self._can_control_radio(ws, role)
            if can and not self._has_perm(uid, role, "ptt"):
                can, why = False, "FT8 TX niedostepny (brak uprawnien PTT)"
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            # Remember the operator's uid - needed to AUTO-SAVE the QSO to
            # their log when it completes (qso_complete).
            self._autoqso_uid = user_uid
            await self._auto_start_here()
            self._auto_skip.discard(qso_engine.base_call(call_de))
            if user_call:
                u_obj = self.find_user_by_id(user_uid) or {}
                user_grid = (u_obj.get("locator") or LOCATOR).strip().upper()[:4]
                if self._qso_engine.my_call != user_call or self._qso_engine.my_grid != user_grid:
                    self._qso_engine.my_call = user_call
                    self._qso_engine.my_grid = user_grid
                    print(f"[autoqso] User: {user_call} / {user_grid}")
            print(f"[autoqso] Manual start of an automatic QSO with {call_de}")
            # Ignore if TX is already scheduled/running for this partner
            if (self._ft8_tx_lock.locked() and
                    self._qso_engine.partner_call == call_de):
                print(f"[autoqso] TX already running for {call_de} — ignoring the duplicate")
                return
            # Abort the previous TX if it's a different station
            if self._ft8_tx_lock.locked():
                self._ft8_tx_abort = True
            # Unlock the period — otherwise _send_auto_tx inherits the
            # period frozen by the PREVIOUS station and never switches to
            # the right one for THIS freshly picked station. Every OTHER
            # path that ends a QSO (auto-complete, give-up, manual abort)
            # already did this — this manual start was missing it, despite
            # being the most common operator path.
            self._qso_period_locked = False
            # If the frontend passed the decoded TEXT (the station is
            # answering us), parse it and pass it as initial_decode - then
            # the engine skips ahead to the right step (report) instead of
            # sending Tx1/grid from scratch. This fixes: "I call a station,
            # it answers later, I click RX, but a grid gets sent instead of a report".
            _msg = (msg.get("message") or "").strip()
            _initial = None
            if _msg:
                try:
                    _initial = qso_engine.parse_message(_msg)
                except Exception as _e:
                    print(f"[autoqso] can't parse '{_msg}': {_e}")
                    _initial = None
            # partner_decode is used to lock the period based on the EXACT
            # RECEIVE timestamp of the clicked decode (recvEpoch, see
            # _period_from_epoch) - the frontend got it together with this
            # decode in the original broadcast and sends it back
            # UNCHANGED, so it's computed from the receive moment, NOT the
            # "now" clock at the time the click is processed. This way the
            # rest of the QSO lands in the correct windows regardless of
            # how long the operator waited before clicking the station in the list.
            _recv_epoch = msg.get("recvEpoch")
            _partner_decode = ({"recvEpoch": _recv_epoch, "snr": msg.get("snr", 0)}
                                if _recv_epoch is not None else None)
            self._qso_engine.grid_exchange = self._grid_contest(user_uid)
            start_result = self._qso_engine.start_qso(call_de, initial_decode=_initial)
            await self.hub.broadcast({"type": "auto_qso_status",
                                       "state": self._qso_engine.state,
                                       "partner": self._qso_engine.partner_call})
            if start_result and start_result.get("action") == "reply":
                # The clicked decode was already the partner's reply (not a
                # CQ) - the engine skipped Tx1, send the right step right away.
                _seq = self._reserve_tx_seq()
                if start_result.get("qso_complete"):
                    self._final_tx_seq = _seq
                await self._dispatch_auto_reply(start_result, _partner_decode or {}, tx_seq=_seq)
                if start_result.get("qso_complete"):
                    await self._log_completed_auto_qso(_partner_decode or {})
            else:
                asyncio.create_task(self._send_auto_tx(
                    self._qso_engine.next_tx_action(), partner_decode=_partner_decode,
                    tx_seq=self._reserve_tx_seq()))

        elif t == "ft8_abort_auto_qso":
            # Manual "skip" — the operator doesn't want to wait for the
            # automatic retransmit-limit exhaustion (should_give_up in
            # qso_engine.py), just drops the current station immediately
            # and goes back to answering whoever calls next (no queue).
            print(f"[autoqso] Manual abort of the QSO with {self._qso_engine.partner_call}")
            self._skip_partner()
            self._qso_engine.abort_qso()
            self._autoqso_tx_seq += 1  # see the comment at REST /api/ft8/halt
            self._ft8_tx_abort = True
            # _qso_period_locked=False does NOT hard-set a wrong period —
            # the period for the next station will be freshly detected
            # from its FIRST real reply anyway (_dispatch_auto_reply passes
            # a fresh partner_decode to _send_auto_tx), so the entire next
            # contact lands in the correct windows, instead of a "frozen"
            # period left over from the previous station.
            self._qso_period_locked = False
            await self.hub.broadcast({"type": "auto_qso_status",
                                       "state": self._qso_engine.state,
                                       "partner": None})

        elif t == "ft8_set_tx_period":
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            period = int(msg.get("period", 1))
            if period not in (1, 2):
                return
            self._ft8_tx_period = period
            print(f"[ft8] Transmit period set to: {period}")
            await self.hub.broadcast({"type": "ft8_tx_period", "period": period})

        elif t == "ft8_toggle_fake_split":
            # Enable/disable Fake Split (see _apply_fake_split_before_tx).
            # State remembered in the config — survives a server restart.
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            self._fake_split_enabled = bool(msg.get("enabled", not self._fake_split_enabled))
            self.cfg.setdefault("ft8", {})["fakeSplit"] = self._fake_split_enabled
            save_json(CFG_F, self.cfg)
            print(f"[ft8] Fake Split {'ENABLED' if self._fake_split_enabled else 'disabled'}")
            await self.hub.broadcast({"type": "ft8_fake_split_status",
                                       "enabled": self._fake_split_enabled,
                                       "targetHz": 1500})

        elif t == "ft8_set_decode_mode":
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            mode = msg.get("mode", "FT8")
            if mode not in ("FT8", "FT4"):
                return
            if mode != self._ft8_decode_mode:
                self._call_last_heard = {}      # the windows have another length now
            self._ft8_decode_mode = mode
            print(f"[ft8] Decode mode set to: {mode}")
            # Forward to Rust — change the decode mode
            if self.rust_audio:
                await self.rust_audio.ft8_enable_rx(self._ft8_rx_enabled, mode)
            await self.hub.broadcast({"type": "ft8_decode_mode", "mode": mode})

        # ── WebRTC signaling (offer/answer/ICE) ────────────────────────────
        elif t == "webrtc_offer":
            # SECURITY FIX (found live 2026-09-02, same audit as ws_handler/
            # hamlib_ws_handler): this handler had NO permission check at
            # all - any authenticated user, including a viewer or an
            # operator NOT holding radio_lock, could send a webrtc_offer
            # and start streaming real microphone audio into the radio's
            # TX path, bypassing every check the 'ptt' handler has (this
            # doesn't even go through it - webrtc_offer starts TX audio
            # directly). Same gate as manual PTT: only the operator
            # actually holding the radio (or admin) may do this. This was
            # flagged as a known gap in an old planning note for the
            # mobile-audio work but was never actually wired in - found
            # again independently via a fresh permission audit.
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            # FIX (2026-09-03): mic TX also has to respect the granular
            # "ptt" permission, same as the manual PTT handler - this path
            # transmits real audio and never went through 'ptt' at all.
            if not self._has_perm(uid, role, "ptt"):
                await ws.send_json({"type": "toast", "msg": "⛔ Mikrofon TX niedostepny (brak uprawnien PTT)", "level": "error"})
                return
            if not self.webrtc:
                await ws.send_json({"type": "webrtc_error", "error": "WebRTC niedostepne na serwerze"})
                return
            # NOTE (2026-10-18, "hot PTT" latency fix): webrtc_offer now only
            # negotiates the connection itself (an empty sendonly transceiver,
            # see ws.js's _ensureWarmPc) - it's sent ONCE per session/lock,
            # not per PTT press anymore, and carries no real audio yet. Opening
            # the TX playback device here (like the old per-press code used
            # to) would leave it open for the whole warm-connection lifetime
            # instead of just the actual transmit window - that job moved to
            # webrtc_tx_on/webrtc_tx_off below, which DO fire once per press
            # and keep the exact same open/close cadence the radio side had
            # before this change.
            self._mic_ws = ws
            async def negotiate():
                answer = await self.webrtc.handle_offer(msg.get("sdp"), msg.get("sdpType","offer"))
                await ws.send_json({"type": "webrtc_answer", "sdp": answer["sdp"], "sdpType": answer["type"]})
            self._aside(ws, negotiate())

        elif t == "webrtc_ice":
            if self.webrtc and self._mic_mine(ws, uid):
                self._aside(ws, self.webrtc.add_ice_candidate(msg.get("candidate", {})))

        elif t == "webrtc_tx_on":
            # The real "start transmitting mic audio" trigger, now that
            # webrtc_offer itself no longer implies it (see note above) -
            # gated the same way webrtc_offer used to be (_CONTROL_TYPES +
            # the "ptt" permission), re-checked on EVERY press since this
            # fires once per PTT press, same security property as before.
            can, why = self._can_control_radio(ws, role)
            if not can:
                await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
                return
            if not self._has_perm(uid, role, "ptt"):
                await ws.send_json({"type": "toast", "msg": "⛔ Mikrofon TX niedostepny (brak uprawnien PTT)", "level": "error"})
                return
            self._mic_ws = ws
            if not self.audio.tx_active:
                dev = self.cfg.get("audio", {}).get("txDevice")
                self.audio.start_tx(device=dev)
                print(f"[audio] TX start (hot WebRTC) dev={dev}")

        elif t == "webrtc_tx_off":
            # Mirrors webrtc_stop's reasoning (DELIBERATELY not gated by
            # radio_lock/_CONTROL_TYPES, not viewer-blocked) - a stop action
            # must never be rejected because the lock expired mid-transmit,
            # or the TX audio device stays open "ingesting live ambient
            # microphone audio indefinitely" (see the webrtc_stop comment
            # in _CONTROL_TYPES below for the live incident this refers to).
            # Only for the page whose microphone it is - see _mic_mine.
            if self.audio.tx_active and self._mic_mine(ws, uid) and not self._other_tx():
                self.audio.stop_tx(wait=False)

        elif t == "webrtc_stop":
            # Full teardown of the warm connection itself (lock released,
            # logout, tab close) - NOT sent per PTT press anymore.
            for _job in self._rtc_jobs.pop(ws, []):
                _job.cancel()
            if not self._mic_mine(ws, uid):
                return
            self._mic_ws = None
            if self.webrtc:
                await self.webrtc.close()
            if self.audio.tx_active and not self._other_tx():
                self.audio.stop_tx()

        elif t == "tx_audio_timing":
            # Client-measured time from "WebRTC offer sent" to "connection
            # actually reached 'connected'" (see _txMic.start() in ws.js) -
            # logged alongside the server-side PTT/CI-V timing in the same
            # file so the two can be correlated by timestamp. Answers the
            # live follow-up question to the PTT reordering fix: does PTT
            # now key the radio before or after WebRTC audio can actually flow.
            if "pttToAudioMs" in msg:
                # Per PTT press (2026-11-14): how long from pressing PTT
                # until the mic audio was attached, and whether the mic was
                # already open in readiness (TRX held) or opened right now.
                try:
                    _ms = int(msg.get("pttToAudioMs", -1))
                except (TypeError, ValueError):
                    _ms = -1
                _ptt_log_line(
                    f"PTT -> audio: {_ms}ms "
                    f"({'mic ready' if msg.get('micReady') else 'mic opened on press'})"
                )
            else:
                _ptt_log_line(
                    f"TX audio (WebRTC) connect wait: {msg.get('connectWaitMs', '?')}ms, "
                    f"final state={msg.get('finalState', '?')}"
                )

        # ── WebRTC RX audio (webrtc_rx_audio.py) - the RX audio path,
        # opposite direction from webrtc_offer above (server offers,
        # browser answers). No radio_lock/viewer gate: listening isn't
        # exclusive - any number of clients can each hold their own
        # sender at once (see _log_rx_webrtc_listeners below for
        # capacity testing while stressing this with multiple listeners). ──
        elif t == "webrtc_rx_start":
            if not _WEBRTC:
                await ws.send_json({"type": "webrtc_rx_error", "error": "WebRTC niedostepne na serwerze"})
                return
            old = self._webrtc_rx_senders.pop(ws, None)
            if old:
                await old.close()
            def _on_sender_failed(_ws=ws):
                # Only remove if this ws's CURRENT entry is still the
                # sender that just failed - a reconnect may have already
                # replaced it with a newer one by the time this fires.
                if self._webrtc_rx_senders.get(_ws) is sender:
                    self._webrtc_rx_senders.pop(_ws, None)
                    self._log_rx_webrtc_listeners()
            sender = WebRTCAudioSender(self.audio, on_failed=_on_sender_failed)
            self._webrtc_rx_senders[ws] = sender
            async def offer_audio():
                offer = await sender.create_offer()
                await ws.send_json({"type": "webrtc_rx_offer", "sdp": offer["sdp"], "sdpType": offer["type"]})
                self._log_rx_webrtc_listeners()
            self._aside(sender, offer_audio())

        elif t == "webrtc_rx_answer":
            sender = self._webrtc_rx_senders.get(ws)
            if sender:
                await sender.set_answer(msg.get("sdp"), msg.get("sdpType", "answer"))

        elif t == "webrtc_rx_ice":
            sender = self._webrtc_rx_senders.get(ws)
            if sender:
                await sender.add_ice_candidate(msg.get("candidate", {}))

        elif t == "webrtc_rx_stop":
            sender = self._webrtc_rx_senders.pop(ws, None)
            if sender:
                await sender.close()
            self._log_rx_webrtc_listeners()

        # ── Dynamic actions/sliders (from dump_caps: VFO A/B, functions, levels) ──
        elif t == "rig_action":
            await self._handle_rig_action(msg, ws, role)

        elif t == "rig_slider":
            await self._handle_rig_slider(msg, ws, role)

    async def _dynamic_allowed(self, dynamic_id: str, role: str, kind: str) -> bool:
        """Check the whitelist for a dynamic element (action/slider) by id.
        Admin is always allowed. Enabled by default (enabled_dynamic.get(id, True))."""
        if role == "admin":
            return True
        # KEYSPD (WPM) is allowed for all users
        if dynamic_id == "level_keyspd":
            return True
        rig_id = self._current_rig_id()
        enabled_dyn = self._get_enabled_dynamic(rig_id)
        if not enabled_dyn.get(dynamic_id, True):
            return False
        # Check that the element actually exists in the current capabilities
        caps = getattr(self, "_caps_cache", None) or {"actions": [], "sliders": []}
        items = caps.get("actions" if kind == "action" else "sliders", [])
        return any(i["id"] == dynamic_id for i in items)

    async def _cq_calling_loop(self):
        """
        Periodic CQ-calling loop. Transmits CQ, waits until the end of the
        full period (2 windows of 15s = 30s for FT8), checks whether we're
        still calling, repeats.

        Stops when:
          - self._cq_calling = False (user stop / timer / someone answered)
          - the engine entered an active QSO (someone answered our CQ)
          - PTT taken by something else / abort

        A reply to our CQ is detected in _process_auto_qso (on_decode) —
        when a station answers, we call _stop_cq_calling and the engine takes over the QSO.
        """
        # STABILITY: the try is INSIDE the while - a single error (e.g. the
        # radio momentarily not responding) doesn't kill the loop. A
        # consecutive-error counter guards against spinning forever during
        # a persistent failure.
        _consecutive_errors = 0
        _MAX_ERRORS = 5
        try:
            while self._cq_calling:
                try:
                    # If the engine has an active QSO - someone answered, stop calling
                    if self._qso_engine.is_active():
                        print("[cq] QSO active - stopping CQ calling")
                        break
                    call_de = self._cq_call_de
                    report = self._cq_report
                    if not call_de:
                        break
                    # Remember the CQ text (to recognize a reply in on_decode)
                    self._auto_cq_text = f"CQ {call_de} {report}".strip()
                    # Transmit one CQ (via the shared path - respects window/PTT/lock)
                    await self._ft8_tx_sequence("CQ", call_de, report, False)
                    _consecutive_errors = 0  # success - reset the counter
                    # Refused for a reason that will not go away by itself
                    # (the operator has been told): do not ask again and again.
                    _holder = self.radio_lock["user_id"]
                    if (not self._is_band_allowed() or (await self._is_split_cross_band())[0]
                            or (_holder and self._autoqso_uid and _holder != self._autoqso_uid)):
                        print("[cq] not allowed here - stopping CQ calling")
                        break
                    # _ft8_tx_sequence ends near the end of the period.
                    # Check whether we're still calling (a stop/reply may
                    # have arrived in the meantime).
                    if not self._cq_calling:
                        break
                    if self._qso_engine.is_active():
                        print("[cq] QSO active after CQ - stopping calling")
                        break
                    # Short pause so we don't immediately re-enter the same window.
                    await asyncio.sleep(0.5)
                except asyncio.CancelledError:
                    raise  # let the cancellation propagate upward
                except Exception as e:
                    _consecutive_errors += 1
                    print(f"[cq] CQ cycle error ({_consecutive_errors}/{_MAX_ERRORS}): {e}",
                          flush=True)
                    if _consecutive_errors >= _MAX_ERRORS:
                        print("[cq] too many consecutive errors - stopping CQ calling",
                              flush=True)
                        try:
                            await self.hub.broadcast({
                                "type": "toast",
                                "msg": "⛔ CQ zatrzymane - radio nie odpowiada",
                                "level": "error"})
                        except Exception:
                            pass
                        break
                    # Backoff before the next attempt
                    await asyncio.sleep(2.0)
        except asyncio.CancelledError:
            print("[cq] CQ loop cancelled")
        except Exception as e:
            print(f"[cq] CQ loop error: {e}")
        finally:
            # A stopped loop ends only with its period; a new CQ may already run
            if self._cq_task is None or self._cq_task is asyncio.current_task():
                if self._cq_task is not None:
                    self._cq_calling = False
                    self._auto_cq_text = None
                self._cq_task = None

    def _stop_cq_calling(self):
        """Stop periodic CQ calling (user stop / reply / timer).
        Also sets _ft8_tx_abort to abort the CURRENT audio transmission,
        and cancels the loop task. Without _ft8_tx_abort, the current
        _ft8_tx_sequence would finish transmitting to the end despite CQ being stopped."""
        if self._cq_calling:
            print("[cq] Stopping periodic CQ calling")
        self._cq_calling = False
        self._auto_cq_text = None
        # Abort the current transmission (if a CQ is currently going out)
        self._ft8_tx_abort = True
        if self._cq_task and not self._cq_task.done():
            self._cq_task.cancel()
        self._cq_task = None

    @staticmethod
    def _compute_fake_split(dial_hz: float, desired_audio_hz: float) -> dict:
        """Computes Fake Split: how much to shift the VFO (dial) so the TX
        audio lands near the center of the SSB filter (~1500Hz) while
        preserving the invariant on-air-freq = dial + audio (must be
        identical before and after). The calculation does not
        touch the radio;
        the VFO is moved by _apply_fake_split_before_tx.

        Returns a dict: on_air_hz, split_needed, new_dial_hz, new_audio_hz,
        restore_dial_hz (= dial_hz, what to restore to after transmitting)."""
        TARGET_AUDIO_HZ = 1500.0
        AUDIO_MIN_HZ, AUDIO_MAX_HZ = 300.0, 2700.0
        VFO_STEP_HZ = 500.0  # block shifts — the radio can't keep up with continuous tuning

        on_air_hz = dial_hz + desired_audio_hz
        if AUDIO_MIN_HZ <= desired_audio_hz <= AUDIO_MAX_HZ and 600.0 <= desired_audio_hz <= 2400.0:
            # Audio is already far enough from the filter edge — split is unnecessary.
            return {"on_air_hz": on_air_hz, "split_needed": False,
                    "new_dial_hz": dial_hz, "new_audio_hz": desired_audio_hz,
                    "restore_dial_hz": dial_hz}

        raw_shift = desired_audio_hz - TARGET_AUDIO_HZ
        vfo_shift = round(raw_shift / VFO_STEP_HZ) * VFO_STEP_HZ
        new_dial_hz = dial_hz + vfo_shift
        new_audio_hz = on_air_hz - new_dial_hz  # complement to preserve the invariant
        return {"on_air_hz": on_air_hz, "split_needed": True,
                "new_dial_hz": new_dial_hz, "new_audio_hz": new_audio_hz,
                "restore_dial_hz": dial_hz}

    def _fake_split_plan(self):
        """The shift this transmission needs (see _compute_fake_split), or None."""
        if not self._fake_split_enabled:
            return None
        split = self._compute_fake_split(self.rig.freq, self._ft8_tx_freq_hz)
        return split if split["split_needed"] else None

    async def _apply_fake_split_before_tx(self, split: dict) -> bool:
        """Moves the VFO by the planned shift. Called a moment before PTT, so
        that the whole receive window is heard on the right frequency; the
        audio was generated for the shifted VFO. False: the radio refused,
        and nothing may be sent."""
        dial = int(self.rig.freq)
        new = int(dial + split["new_dial_hz"] - split["restore_dial_hz"])
        self._fake_split_state = {"dial_hz": dial}
        try:
            if not self.rig.sim and await self.rig.set_freq(new) is False:
                raise IOError(new)
        except Exception as e:
            print(f"[ft8] Fake Split set_freq error: {e!r}")
            return False
        self.rig.freq = new
        print(f"[ft8] Fake Split: VFO {dial} -> {new}Hz, audio -> {split['new_audio_hz']:.0f}Hz")
        await self.hub.broadcast({"type": "freq", "freq": new})
        return True

    async def _restore_fake_split_after_tx(self):
        """Puts the VFO back; does nothing when it was not moved. Called
        unconditionally in the finally: after every TX."""
        state = self._fake_split_state
        if not state:
            return
        self._fake_split_state = None
        self.rig.freq = state["dial_hz"]
        if not self.rig.sim:
            try:
                await self.rig.set_freq(state["dial_hz"])
            except Exception as e:
                print(f"[ft8] Fake Split restore set_freq error: {e!r}")
        print(f"[ft8] Fake Split: VFO restored -> {state['dial_hz']}Hz")
        await self.hub.broadcast({"type": "freq", "freq": state["dial_hz"]})

    async def _ft8_tx_sequence(self, call_to: str, call_de: str, report: str, r_flag: bool = False, auto_respond: bool = False, tx_seq: int = None, period: int = None):
        """
        A mutex wrapper around _ft8_tx_sequence_inner — prevents two
        transmissions from running in parallel (e.g. the automation +
        a manual click, or two automatic replies from the same RX window).
        If the lock is already held, this message WAITS in the
        asyncio.Lock queue (FIFO), instead of colliding with the ongoing
        PTT — which in practice means a send attempt during another
        transmission is simply DELAYED to the next free window (since
        _ft8_tx_sequence_inner waits for the next 15s window anyway, so in
        the end nothing is lost, it just possibly shifts by one cycle).
        """
        try:
            async with self._ft8_tx_lock:
                await self._ft8_tx_sequence_inner(call_to, call_de, report, r_flag, auto_respond=auto_respond, tx_seq=tx_seq, period=period)
        finally:
            if tx_seq is not None and tx_seq == self._final_tx_seq:
                self._final_tx_seq = None

    async def _ft8_tx_sequence_inner(self, call_to: str, call_de: str, report: str, r_flag: bool = False, auto_respond: bool = False, tx_seq: int = None, period: int = None):
        """
        The full FT8 transmit sequence: encode -> wait for the 15s UTC
        window -> PTT ON -> stream audio (20ms chunks via feed_tx_pcm) ->
        PTT OFF. Run as a separate task (asyncio.create_task), doesn't block the WS loop.
        """
        # Radio lock, a safety net for automation ALREADY IN PROGRESS
        # (retransmits, QSO continuation) - these calls
        # don't have a single WS "sender" to check, so we compare against
        # the remembered _autoqso_uid (the operator who actually started
        # this QSO/CQ - see "ft8_tx"/"ft8_start_auto_qso" above, where the
        # real "does the sender hold the lock" check already blocked an
        # unauthorized START of a transmission). If the radio was taken
        # over by SOMEONE ELSE in the meantime (not released - that's
        # fine, simply not holding the lock doesn't block), stop the
        # automation instead of transmitting unsupervised by the operator who started it.
        if (self.radio_lock["user_id"] and self._autoqso_uid and
                self.radio_lock["user_id"] != self._autoqso_uid):
            print(f"[ft8] TX held back — radio taken over by another operator "
                  f"({self.radio_lock.get('callsign') or self.radio_lock.get('username')})")
            return
        # FIX. _ws_msg's activity-touch (see its own big comment
        # on this same bug class) only fires on a WS message FROM the
        # browser - once FT8 automation is running unattended (the whole
        # point of it), the operator may not click anything for well over
        # 20 minutes while the automation keeps transmitting/replying the
        # entire time. An automated TX actually going out IS activity, just
        # not operator-click activity - touch it here too, for whichever
        # operator the automation is running for.
        if auto_respond and self._autoqso_uid:
            self.touch_activity(self._autoqso_uid)
        # Block TX on a disallowed band
        if not self._is_band_allowed():
            await self.hub.broadcast({"type": "toast", "msg": "⛔ FT8 TX zablokowany — pasmo niedozwolone przez admina", "level": "error"})
            return
        # Block FT8/FT4 on a cross-band split (protects the radio)
        cross, band_a, band_b = await self._is_split_cross_band()
        if cross:
            await self.hub.broadcast({"type": "toast",
                "msg": f"⛔ FT8/FT4 TX zablokowany — split cross-band ({band_a} RX / {band_b} TX). Wylacz split.",
                "level": "error"})
            return
        band_checked = self._auto_band[0] if self._auto_band else self._get_band_for_freq(int(self.rig.freq))
        # Don't clear the abort flag if periodic CQ was just stopped
        # (stop/timer) — otherwise this transmission would ignore the stop
        # request and keep transmitting.
        if not (call_to == "CQ" and not self._cq_calling):
            self._ft8_tx_abort = False
        else:
            print("[cq] CQ sequence skipped - CQ stopped")
            return
        # Whether PTT was actually turned on in THIS attempt — distinguishes
        # from an early return (e.g. a stale tx_seq, an abort before PTT, an
        # audio start_tx error). Confirmed live: a "-07" retransmit was
        # correctly rejected as stale (a stale tx_seq) BEFORE PTT, but the
        # finally: block still did "hold the mutex until the end of the
        # period" (up to a 15s sleep) as if something had actually been
        # transmitting — which blocked the real "73" (waiting in the queue
        # for the same _ft8_tx_lock) until the NEXT period. Effect observed
        # live: the correspondent didn't get 73 in time and repeated RRR.
        ptt_was_on = False
        try:
            # EARLY stale-tx_seq check — same condition as the one right
            # before PTT below, but run BEFORE any PCM generation and
            # BEFORE the "ft8_tx_status: waiting" broadcast. Without this,
            # a task queued behind the mutex (e.g. a retry like "-15"
            # scheduled just before the real "73") only discovers it's
            # stale AFTER waiting out the full TX window — but the
            # "waiting" broadcast already went out with THIS action's text
            # moments earlier, so the operator sees a "will transmit -15"
            # popup for a message that was already superseded and would
            # never actually go on air. Observed live twice (ON9DC, F4EIK):
            # the backend correctly skipped the stale retry both times, but
            # the misleading popup made it look like the automation "went
            # crazy" and wanted to resend after the QSO was already logged.
            if call_to != "CQ" and tx_seq is not None:
                if tx_seq != self._autoqso_tx_seq:
                    print(f"[autoqso] TX '{call_to} {call_de} {report}' stale "
                          f"(tx_seq={tx_seq}, current={self._autoqso_tx_seq}) — skipping early")
                    return
            is_ft4 = (self._ft8_decode_mode == "FT4")
            # SYNC txVolume BEFORE TX: audio.cfg is a reference that can
            # drift apart from the main config (re-login, reload) -> audio
            # took the old/default value instead of the saved one -> high
            # ALC despite the UI and config showing 2. Here we FORCE audio
            # to use the current txVolume from config.json right before transmitting.
            if "audio" in self.cfg:
                self.audio.cfg = self.cfg["audio"]
                _tv_now = self.cfg["audio"].get("txVolume", 4.0)
                print(f"[audio] txVolume synced before TX = {_tv_now}x", flush=True)
            # Truncate the grid to 4 characters (FT8/FT4 doesn't support a 6-char locator)
            if len(report) == 6 and report[:2].isalpha() and report[2:4].isdigit():
                report = report[:4]
                print(f"[ft8] Grid truncated to 4 characters: {report}")
            import time as _tx_time
            # Fake Split: the audio is made for the shifted VFO, the VFO itself
            # moves only a moment before PTT (below).
            split = self._fake_split_plan()
            audio_hz = split["new_audio_hz"] if split else self._ft8_tx_freq_hz
            # Use the pre-generated PCM if it matches (call_to/call_de/report)
            cache = self._pre_pcm_cache
            if (cache and cache[0] == call_to and cache[1] == call_de and
                    cache[2] == report and
                    cache[6:] == (r_flag, audio_hz, is_ft4)):
                # cache: (call_to, call_de, report, pcm, dur, ldpc_valid, r_flag, freq, is_ft4)
                pcm_bytes = cache[3]
                duration = cache[4]
                _cached_ldpc = cache[5] if len(cache) > 5 else None
                debug = {"ldpc_valid": _cached_ldpc}
                self._pre_pcm_cache = None
                print(f"[ft8] PCM from cache ({duration:.2f}s, ldpc_valid={_cached_ldpc})")
            elif is_ft4:
                pcm_bytes, debug, duration = await asyncio.get_running_loop().run_in_executor(
                    None, lambda: ft4_encoder.generate_tx_pcm48k_ft4(
                        call_to, call_de, report, r_flag, base_freq_hz=audio_hz))
            else:
                pcm_bytes, debug, duration = await asyncio.get_running_loop().run_in_executor(
                    None, lambda: ft8_encoder.generate_tx_pcm48k(
                        call_to, call_de, report, r_flag, base_freq_hz=audio_hz))
            # BUILD VERSION MARKER - confirms which code version is in the
            # EXE. CHANGED on every significant fix. If you see an OLD
            # marker after rebuilding the EXE = PyInstaller packaged the wrong webapp.py.
            print(f"[build] webapp.py wersja {BUILD_MARKER}, ldpc_valid={debug.get('ldpc_valid')}", flush=True)
            if not debug.get("ldpc_valid"):
                print(f"[{'ft4' if is_ft4 else 'ft8'}] WARNING: ldpc_valid=False for '{call_to} {call_de} {report}' — sending anyway")

            # The text shown in the UI (TX status, macro highlight) MUST
            # include the "R" prefix when r_flag=True, otherwise the
            # frontend can't visually distinguish "R+report" (an
            # acknowledgment) from a plain first report — this was the
            # root cause of a bug where the wrong macro button got
            # highlighted for replies like "R-18".
            # A locator is a separate word: "R KO02".
            display_report = (f"R {report}" if report[:1].isalpha() else f"R{report}") if r_flag else report
            display_text = f"{call_to} {call_de} {display_report}"

            # Make sure audio TX playback is running (self.audio.start_tx,
            # same call as the WebRTC path above) — done BEFORE waiting for
            # the window, so we don't waste time at the critical moment
            # the transmission starts.
            if not self.audio.tx_active:
                dev = self.cfg.get("audio", {}).get("txDevice")
                ok = self.audio.start_tx(device=dev)
                print(f"[ft8] audio start_tx: {'OK' if ok else 'ERROR'} dev={dev}")
                if not ok:
                    await self.hub.broadcast({"type": "ft8_tx_status", "status": "error",
                                               "error": "Nie udalo sie uruchomic audio TX"})
                    return

            # ── Sync to the right UTC window per the selected transmit
            # period and mode (FT8: 15s xx:00/30 or xx:15/45; FT4: 7.5s) ──
            window_s = ft4_encoder.FT4_SLOT_TIME if is_ft4 else 15.0
            import time as _time
            now = _time.time()
            pos_in_window = now % window_s

            # Determine the start of the next window of our period (1 or 2)
            # Period 1: windows 0, 2, 4... (even windows) — xx:00/30 for FT8
            # Period 2: windows 1, 3, 5... (odd windows) — xx:15/45 for FT8
            # If "now" falls INSIDE our own window, we may still transmit at
            # once: the message stays on the clock and only its beginning is
            # missing, which the error correction restores. Measured with
            # WSJT-X as the receiver: FT8 without the first 4 s is read down to
            # -17 dB, FT4 without the first 1.5 s down to -11 dB and without 2 s
            # at -6 dB. (Sent whole but late, it is not read at all from 3 s in
            # FT8 and 1.5 s in FT4: the receiver does not look that far.)
            # Later than that, we wait for our next window; the one in between
            # belongs to the partner, who would not hear us while transmitting.
            late_cap_s = 2.0 if is_ft4 else 4.0
            tx_period = period or self._ft8_tx_period
            full_period_s = window_s * 2
            offset = 0.0 if tx_period == 1 else window_s
            pos_in_full = now % full_period_s
            if pos_in_full < offset:
                # We're in the partner's window, BEFORE our window starts
                wait_s = offset - pos_in_full
            elif pos_in_full < offset + window_s:
                pos_in_our_window = pos_in_full - offset
                if pos_in_our_window <= late_cap_s:
                    wait_s = 0.0
                    window_start = now - pos_in_our_window
                else:
                    wait_s = full_period_s - pos_in_our_window
            else:
                # We're already in the partner's window AFTER ours — wait
                # for the next occurrence of our parity
                wait_s = full_period_s - pos_in_full + offset
            if wait_s > 0:
                window_start = now + wait_s
            print(f"[ft8] TX period={tx_period} auto={auto_respond}, "
                  f"position={pos_in_window:.1f}s, dur={duration:.1f}s, waiting {wait_s:.2f}s")
            await self.hub.broadcast({"type": "ft8_tx_status", "status": "waiting",
                                       "text": display_text,
                                       "waitSeconds": round(wait_s, 2)})
            print(f"[ft8] Waiting {wait_s:.2f}s for the 15s UTC window...")
            # Sleep in short chunks, so abort also works while waiting.
            # CRITICAL: the target is computed as an ABSOLUTE clock
            # timestamp (_time.time() + wait_s), NOT as a sum of nominal
            # steps (waited += step). asyncio.sleep(0.1) guarantees at
            # least 0.1s, but under a loaded event loop (TX audio playback
            # and txmeter polling every ~100ms run concurrently in the
            # background) it actually always takes a bit longer. Over
            # dozens of iterations (e.g. 147 for a 14.69s wait) this small
            # per-iteration overrun accumulated to ~1s of drift — measured
            # live: the DT of a CQ call came out +1.0s instead of near 0.
            # Computing against a FIXED target self-corrects (each
            # iteration measures the real remaining distance), so the drift doesn't accumulate.
            target_time = _time.time() + wait_s
            while True:
                remaining = target_time - _time.time()
                if (split and not self._fake_split_state and remaining <= 0.25 and not self.rig.ptt
                        and not self._ft8_tx_abort and (tx_seq is None or tx_seq == self._autoqso_tx_seq)):
                    if not await self._apply_fake_split_before_tx(split):
                        self._cq_calling = False        # the CQ loop would ask again and again
                        await self.hub.broadcast({"type": "toast", "level": "error",
                                                  "msg": "⚠ Radio nie przyjęło zmiany: Fake Split"})
                        return
                    continue
                if remaining <= 0:
                    break
                if self._ft8_tx_abort:
                    print("[ft8] TX aborted while waiting for the window")
                    await self.hub.broadcast({"type": "ft8_tx_status", "status": "done"})
                    return
                if call_to != "CQ" and tx_seq is not None and tx_seq != self._autoqso_tx_seq:
                    print(f"[ft8] '{display_text}' replaced by a newer message")
                    return
                await asyncio.sleep(min(0.1, remaining))

            await self.hub.broadcast({"type": "ft8_tx_status", "status": "starting",
                                       "text": display_text})

            if self._ft8_tx_abort:
                print("[ft8] TX cancelled before PTT (abort)")
                await self.hub.broadcast({"type": "ft8_tx_status", "status": "done"})
                return

            # A final freshness check RIGHT BEFORE PTT (not at the
            # scheduling stage) — the automation schedules a send as a
            # separate task (asyncio.create_task) that waits for the right
            # window (up to ~15-30s, see above). During that time a NEWER
            # action MAY get scheduled (e.g. the partner answered before
            # this old one reached PTT). Observed live: a retransmit of
            # report "+08" (no reply - repeating) and the final "73" (the
            # partner had actually already replied RR73 IN THE MEANTIME)
            # were scheduled almost simultaneously from the same batch of
            # decodes — "73" managed to transmit and LOG the QSO, while the
            # stale "+08" still went out AFTER the fact.
            #
            # The FIRST version of this guard (partner_call==call_to AND
            # is_active()) was WRONG in a different way: the final "73"
            # itself puts the engine into DONE state (is_active()==False)
            # as a DIRECT consequence of generating THIS VERY action — so
            # it blocked exactly the message that legitimately ends the QSO
            # (observed live: "partner got RR73, the automation never
            # confirmed 73"). So the engine's state at any given moment
            # says nothing about whether THIS SPECIFIC scheduled action is
            # still current or already stale — because the engine
            # "finishes" itself as a natural side effect of SENDING this
            # very action.
            #
            # The correct criterion: a sequence number (_autoqso_tx_seq,
            # see _send_auto_tx) assigned at the moment this action was
            # SCHEDULED. If ANY newer automatic action has been scheduled
            # since then (regardless of what state that left the engine
            # in), this one is by definition stale. Doesn't apply to CQ
            # (periodic CQ has no number). A manual message takes its number
            # from the same counter: whichever was chosen last goes out.
            if call_to != "CQ" and tx_seq is not None:
                if tx_seq != self._autoqso_tx_seq:
                    print(f"[autoqso] TX '{call_to} {call_de} {report}' stale "
                          f"(tx_seq={tx_seq}, current={self._autoqso_tx_seq}) — skipping")
                    await self.hub.broadcast({"type": "ft8_tx_status", "status": "done"})
                    return

            # The checks above are up to 30 s old: the VFO may have been moved or
            # split switched on since then, also on the radio itself.
            band_now = self._get_band_for_freq(int(self.rig.freq))
            split_band = (self._get_band_for_freq(int(self.rig.freq_b))
                          if getattr(self.rig, "split", False) else band_now)
            if band_now != band_checked or split_band != band_now or not self._is_band_allowed():
                print(f"[ft8] TX cancelled: band {band_checked} -> {band_now}, split {split_band}")
                await self.hub.broadcast({"type": "toast", "level": "warn",
                                          "msg": "Pasmo zmienione — nadawanie FT8/FT4 odwołane"})
                return

            # Somebody is speaking or sending CW: this message waits for its turn
            if self.rig.ptt:
                print(f"[ft8] '{display_text}' skipped: already transmitting")
                if _tx_time.time() - getattr(self, "_ft8_busy_toast_at", 0) > 10:
                    self._ft8_busy_toast_at = _tx_time.time()
                    await self.hub.broadcast({"type": "toast", "level": "warn",
                                              "msg": "Trwa nadawanie — komunikat FT8/FT4 pominięty"})
                return

            if split and not self._fake_split_state:
                return      # the audio is meant for the shifted VFO only
            import time as _ttt
            _t0 = _ttt.time()
            _pos = _t0 % (ft4_encoder.FT4_SLOT_TIME if is_ft4 else 15.0)
            print(f"[ft8] before PTT: position in window={_pos:.3f}s")
            ptt_was_on = True       # also when keying fails: the finally below unkeys
            await self.rig.set_ptt(True)
            self._ft8_on_air = (call_to, report, r_flag)
            # The retry timer counts windows from the one BEFORE our
            # transmission, also when it was ordered late or long before.
            if self._qso_engine.is_active() and self._qso_engine.partner_call == call_to:
                self._qso_engine.last_tx_at = window_start - 1.0
            print(f"[ft8] PTT ON took: {(_ttt.time()-_t0)*1000:.0f}ms")
            await self.hub.broadcast({"type": "ptt", "ptt": True})
            print(f"[ft8] TX START: '{call_to} {call_de} {report}' ({duration:.2f}s) DT={_pos:.2f}s")

            # Our own transmission as a 'wsjtx_decode' entry (is_tx=True) —
            # without this, the RX window (Band Activity) never saw OUR
            # messages interleaved chronologically with received ones
            # during a QSO, only decodes received from Rust (which know
            # nothing about our TX).
            await self.hub.broadcast({
                "type": "wsjtx_decode",
                "timeStr": _ttt.strftime("%H%M%S", _ttt.gmtime(_t0)),
                "snr": 0, "deltaTime": 0.0,
                "deltaFreq": int(self._ft8_tx_freq_hz),
                "message": display_text,
                "call_to": call_to, "call_de": call_de,
                "report_or_grid": display_report,
                "mode": self._ft8_decode_mode,
                "is_tx": True,
            })
            self._all_log.write(
                self.radio_lock.get("user_id"), False, self.rig.freq,
                self._ft8_decode_mode, 0, 0.0, int(audio_hz),
                display_text, "", _t0)

            # TX DIAGNOSTICS: check audio state before sending
            print(f"[ft8] TX audio state: tx_active={self.audio.tx_active} "
                  f"tx_stream={self.audio._tx_stream is not None} "
                  f"pcm_bytes_len={len(pcm_bytes)} "
                  f"chunks={len(pcm_bytes)//1920} "
                  f"txVolume={self.audio.cfg.get('txVolume', 4.0) if hasattr(self.audio, 'cfg') else '?'} "
                  f"txDevice={self.cfg.get('audio', {}).get('txDevice', '?')}")

            # Send ALL chunks to the PCM queue at once.
            # bulk_tx=True disables the anti-lag drop in the TX loop -
            # without this the drop discarded 239/248 frames ("backlog") and
            # a 4.94s signal was left as 160ms of buzz -> zero power/ALC,
            # FT8 never made it on air.
            late_s = _ttt.time() - window_start
            if late_s > 0.3:
                pcm_bytes = self._cut_start(pcm_bytes, late_s)
                duration = len(pcm_bytes) / 96000
                print(f"[ft8] Late by {late_s:.2f}s: sending the remaining {duration:.2f}s")
            self.audio.bulk_tx = True
            chunks_sent = 0
            for chunk in ft8_encoder.chunk_pcm_bytes(pcm_bytes, chunk_samples=960):
                if self._ft8_tx_abort:
                    print("[ft8] TX aborted — clearing PCM queue")
                    # Clear the PCM queue so it doesn't keep transmitting
                    try:
                        while not self.audio._webrtc_pcm_queue.empty():
                            self.audio._webrtc_pcm_queue.get_nowait()
                    except Exception:
                        pass
                    break
                self.audio.feed_tx_pcm(chunk)
                chunks_sent += 1
            print(f"[ft8] sent {chunks_sent} PCM chunks to the queue "
                  f"(queue_size={self.audio._webrtc_pcm_queue.qsize()})")

            # Wait for the PCM to finish playing (duration + margin)
            elapsed = 0.0
            while elapsed < duration + 0.3:
                if self._ft8_tx_abort:
                    print("[ft8] TX aborted during playback")
                    try:
                        while not self.audio._webrtc_pcm_queue.empty():
                            self.audio._webrtc_pcm_queue.get_nowait()
                    except Exception:
                        pass
                    break
                await asyncio.sleep(0.1)
                elapsed += 0.1

        except Exception as e:
            print(f"[ft8] ERROR while transmitting: {e}")
            await self.hub.broadcast({"type": "ft8_tx_status", "status": "error", "error": str(e)})
        finally:
            self._ft8_on_air = None
            if ptt_was_on:      # a cancelled message must not unkey a voice transmission
                self.audio.bulk_tx = False  # restore anti-lag for WebRTC voice
                try:
                    await self.rig.set_ptt(False)
                    await self.hub.broadcast({"type": "ptt", "ptt": False})
                except Exception as e:
                    print(f"[ft8] ERROR while turning off PTT: {e}")
            # Fake Split: VFO moves back right after PTT OFF (no-op if
            # split wasn't applied for this transmission).
            await self._restore_fake_split_after_tx()
            await self.hub.broadcast({"type": "ft8_tx_status", "status": "done"})
            print("[ft8] TX END" if ptt_was_on else "[ft8] TX skipped (no PTT)")
            # Hold the mutex until the end of the current period (PTT
            # already OFF) so the next task doesn't step into the
            # correspondent's period — ONLY if PTT actually fired. On an
            # early return (stale tx_seq, abort before PTT, audio error)
            # nothing went on air, so there's nothing to "wait out" —
            # release the mutex IMMEDIATELY, so the next, still-current send
            # (e.g. the final "73") doesn't get stuck waiting on the lock
            # until the next period (see the comment at ptt_was_on).
            if ptt_was_on:
                import time as _time
                _window_s = ft4_encoder.FT4_SLOT_TIME if self._ft8_decode_mode == "FT4" else 15.0
                _remaining = _window_s - (_time.time() % _window_s)
                if 0.5 < _remaining < _window_s - 0.5:
                    print(f"[ft8] Waiting {_remaining:.1f}s until end of period (PTT OFF)")
                    await asyncio.sleep(_remaining)

    @staticmethod
    def _format_report(snr_db: float) -> str:
        """Formats a measured SNR (dB) as a standard FT8 report with a
        forced sign, e.g. -12, +05. The FT8 protocol range is -30..+49 —
        clamp extreme measurements to this range, since the encoder raises
        ValueError outside it."""
        snr_int = max(-30, min(49, int(round(snr_db))))
        return f"{snr_int:+03d}"

    async def _process_tx_freeze_rx_follow(self, m: dict):
        """
        Automatically follows the RX/TX markers to the station we're having a QSO with.

        WSJT-X standard: if you click CQ on freq X, call on X, and the
        station also replies from X, TX/RX stay on X. But if the station
        moves to a different freq in a later message (because it found a
        less crowded spot), TX/RX should follow it so the QSO doesn't break.

        Logic:
          - Is the message ADDRESSED TO US (call_to == self._qso_engine.my_call)? Yes/no
          - Does the new freq differ from the current one? Yes/no
          - RX ALWAYS moves to the new freq (RX freeze doesn't exist)
          - TX moves ONLY if there's no "Hold TX" (self._ft8_tx_frozen)
            - Hence the method's earlier name, _process_tx_freeze_rx_follow,
              referred to a specific case — now it does more broadly.

        Called for EVERY received decode (in _ft8_rx_loop), regardless of
        auto_seq_enabled. Because this station-tracking convenience works
        even under fully manual operation.
        """
        try:
            parsed = qso_engine.parse_message(m["message"])
            # Compare against the operator's actual live callsign
            # (self._qso_engine.my_call), not the static config CALLSIGN
            # constant. my_call is updated dynamically on CQ start / station
            # click; CALLSIGN stays the config default (placeholder/club
            # call) for the whole process lifetime. Using the wrong one here
            # meant this method's call_to match almost never fired for the
            # operator's real callsign, so the RX/TX frequency markers never
            # followed a correspondent even though QSO automation (which
            # already used my_call) completed normally.
            if parsed is None or parsed.get("call_to") != self._qso_engine.my_call:
                return
            # During a contact only the partner moves them, not another caller
            if (self._qso_engine.is_active() and qso_engine.base_call(parsed.get("call_de") or "")
                    != qso_engine.base_call(self._qso_engine.partner_call or "")):
                return
            new_freq = float(m.get("freq_hz", m.get("deltaFreq", self._ft8_rx_freq_hz)))

            # RX always follows the station transmitting to us
            if abs(new_freq - self._ft8_rx_freq_hz) >= 1.0:
                self._ft8_rx_freq_hz = new_freq
                await self.hub.broadcast({"type": "ft8_rx_freq", "freqHz": self._ft8_rx_freq_hz})

            # TX follows only if there's no Hold TX (user hasn't frozen TX)
            if not self._ft8_tx_frozen:
                if abs(new_freq - self._ft8_tx_freq_hz) >= 1.0:
                    self._ft8_tx_freq_hz = new_freq
                    await self.hub.broadcast({"type": "ft8_tx_freq",
                                               "freqHz": self._ft8_tx_freq_hz,
                                               "frozen": False})
        except Exception as e:
            print(f"[ft8] auto-follow ERROR: {e}")

    async def _sync_ap_hints(self):
        """Push the current (own call, partner, queue) to the Rust decoder
        as AP (a priori) decode hints - see RustAudioBridge.set_ap_hints
        and ham_audio's decode::ap module. Called once per completed
        FT8/FT4 decode cycle (_ft8_rx_loop's decode_stats handler) rather
        than from every individual state-change site - hints only need to
        be fresh by the next cycle, and this way there's exactly one place
        to keep in sync, not ~15.

        own_call comes from radio_lock (whoever currently holds the
        radio), NOT self._qso_engine.my_call - that engine is the
        AUTOMATION state machine, and my_call is only ever set from the
        two places that arm auto-answer/CQ (see the comments at those two
        assignment sites). A fully manual QSO (macros sent by hand,
        automation never engaged) never touches my_call at
        all, so it would stay at its startup placeholder forever - meaning
        AP's highest-value hypothesis ("addressed to MY call") would
        either never fire or fire against the WRONG callsign.
        radio_lock["callsign"] is set the moment ANYONE claims the radio
        (PRZEJMIJ TRX), independent of automation, so AP helps manual QSOs
        too, not just the automated ones. partner_call still comes from
        the QSO engine, since a fully manual QSO has no tracked "partner"
        concept there at all - the own-call hypothesis (the main value)
        still applies regardless."""
        if not self.rust_audio:
            return
        own_call = self.radio_lock.get("callsign") or ""
        if not own_call:
            return  # nobody holds the radio - no QSO in progress, nothing for AP to help with
        try:
            # queue-based AP hints are deferred on the Rust side anyway
            # (#[allow(dead_code)] in ap.rs, build_hypotheses doesn't use
            # them) - and the engine no longer HAS a queue (removed
            # 2026-08-26), so always pass an empty list here.
            partner = self._qso_engine.partner_call
            await self.rust_audio.set_ap_hints(
                own_call,
                partner,
                [],
                self._ft8_rx_freq_hz if partner else None,
            )
        except Exception as e:
            print(f"[ap] hint sync error: {e}", flush=True)

    async def _check_retry_or_giveup(self):
        """Bounded retry/give-up timer for 'no reply this period'.

        Shared by two callers (extracted 2026-08-24): the original
        'result is None' case (a decode arrived but wasn't relevant to our
        QSO) and 'partner_busy' (the partner is transmitting to someone
        else THIS period). Both mean the same thing to the timer -
        "no progress on our exchange this period" - so both should be
        governed by the same bounded retry count instead of duplicating
        this logic with a risk of the two copies drifting apart later.
        """
        _window_s = ft4_encoder.FT4_SLOT_TIME if self._ft8_decode_mode == "FT4" else 15.0
        _retry_period_s = 2 * _window_s
        _max_retries = 4
        # DIAGNOSTIC.
        # This function only runs when SOME decode triggers it (see the
        # docstring/callers) - there's no real clock - so a gap in these
        # lines directly shows whether the check simply wasn't being
        # called during the gap (no qualifying decode arrived) vs. was
        # being called but declined to retry for some other reason (see
        # the missing-last_auto_tx_action branch below). Logged only once
        # we're past half the retry window to avoid flooding the log on
        # every single irrelevant decode right after a fresh transmission.
        if self._qso_engine.is_active() and self._qso_engine.last_tx_at:
            _elapsed = time.time() - self._qso_engine.last_tx_at
            if _elapsed >= _retry_period_s * 0.5:
                print(f"[autoqso] retry-check: partner={self._qso_engine.partner_call} "
                      f"elapsed={_elapsed:.1f}s/{_retry_period_s:.0f}s "
                      f"retry_count={self._qso_engine.retry_count}/{_max_retries} "
                      f"last_action={'set' if self._last_auto_tx_action else 'MISSING'}")
        # FIX (2026-10-20): should_retransmit_slot (slot-grid
        # count), not should_retransmit (continuous elapsed duration) - see
        # its docstring in qso_engine.py for why the continuous version can
        # drift a retry by a whole slot depending on exactly when a
        # triggering decode happens to arrive.
        if self._qso_engine.should_retransmit_slot(_window_s):
            if self._qso_engine.should_give_up(_max_retries):
                print(f"[autoqso] {self._qso_engine.partner_call} not "
                      f"responding after {_max_retries} tries — abandoning QSO")
                self._qso_engine.abort_qso()
                self._qso_period_locked = False
                self._autoqso_tx_seq += 1  # see comment at REST /api/ft8/halt
                await self.hub.broadcast({"type": "auto_qso_status",
                                           "state": "IDLE", "partner": None})
                # No queue (removed 2026-08-26) - we're just free now and
                # will answer whoever calls next.
            elif self._last_auto_tx_action:
                self._qso_engine.note_retry()
                # FIX (2026-08-25): record_tx_sent() here too, SYNCHRONOUSLY,
                # not just inside the create_task'd _send_auto_tx below.
                # Rust streams a whole batch of decodes after each 15s
                # window; when no WS client is connected, hub.broadcast()
                # returns instantly with no await (line ~311), so
                # _ft8_rx_loop can process several unrelated decodes back to
                # back with NO real yield to the event loop in between. The
                # create_task'd resend wouldn't get to run (and update
                # last_tx_at) until that whole burst drains - so EVERY
                # decode in the burst saw should_retransmit() still True and
                # called note_retry() again, burning the 4-try budget in far
                # fewer than 4 real 30s periods.
                # Resetting last_tx_at here closes that window.
                self._qso_engine.record_tx_sent()
                print(f"[autoqso] No reply from "
                      f"{self._qso_engine.partner_call} — retrying "
                      f"(attempt {self._qso_engine.retry_count}/{_max_retries}): "
                      f"{self._last_auto_tx_action['call_to']} "
                      f"{self._last_auto_tx_action['call_de']} "
                      f"{self._last_auto_tx_action.get('report_or_grid')}")
                asyncio.create_task(self._send_auto_tx(
                    self._last_auto_tx_action, tx_seq=self._reserve_tx_seq()))
            else:
                # DIAGNOSTIC (2026-08-27): should_retransmit() said it's time,
                # but there's nothing to resend - self._last_auto_tx_action
                # is only set inside _send_auto_tx, so this fires if a retry
                # window is hit before the FIRST message of the QSO ever
                # finished sending. Silent before this print - a retry
                # decision that produces literally no action and no log line
                # would look EXACTLY like "the check never ran" from the
                # outside, which is why this branch needed its own line to
                # tell the two apart.
                print(f"[autoqso] retry-check: should_retransmit=True for "
                      f"{self._qso_engine.partner_call} but _last_auto_tx_action "
                      f"is not set yet - nothing to resend, skipping")

    async def _process_auto_qso(self, m: dict):
        """
        Processes a SINGLE decoded FT8 message (m, from decode_window)
        through the QSO automation engine. Called ONLY when self._auto_seq_enabled.

        Step by step:
          1. parse_message() -> if None (unrecognized format), do nothing.
          2. engine.on_decode(parsed) -> an action dict or None.
          3. If the action is 'reply' with needs_measured_report=True,
             substitute the real measured SNR (m['snr_db']) as report_or_grid.
          4. Schedule the send (asyncio.create_task on _ft8_tx_sequence) —
             the same, proven path as manual TX (waits for the 15s window).
          5. If the action is 'new_caller' (someone answered our CQ while
             we were IDLE) -> immediately start_qso with this station
             (passing parsed as initial_decode, to correctly skip our own
             Tx1 when the partner already sent grid/report together with
             the reply). No queue: a caller while we're busy is ignored.
          6. If qso_complete=True in the action -> schedule logging the QSO
             AFTER sending our final message (not before — the partner
             needs to get the confirmation), then go back to IDLE.
        """
        try:
            # isDxpedition (type 0.1, see unpack_type0_1 in unpack.rs): a Fox
            # (or an MSHV station in "Multi Answering" mode, which uses
            # THIS SAME message format even in regular QSOs) combines RR73
            # for one Hound and a report for another in a single
            # transmission. call_to/call_de here are NOT the addressee/
            # sender in the usual sense - parse_message()'s ordinary text
            # parsing would lose that (or parse nonsense, e.g. "RR73" as a
            # callsign). A dedicated translator is used instead.
            if m.get("isDxpedition"):
                # Diagnostic. The generic per-decode print
                # below is disabled for perf (20-40 decodes/sec), but
                # type-0.1/multistream decodes are rare - printing every
                # ONE of these costs nothing and is the only way to see
                # what the Rust decoder actually extracted (call_to/
                # call_de/senderCall/report) BEFORE parse_dxpedition_message
                # runs, instead of guessing whether the miss is in
                # decoding, parsing, or callsign matching.
                print(f"[autoqso] DXpedition/multistream decode: "
                      f"call_to={m.get('call_to')!r} call_de={m.get('call_de')!r} "
                      f"senderCall={m.get('senderCall')!r} report={m.get('report_or_grid')!r} "
                      f"my_call={self._qso_engine.my_call!r}")
                parsed = qso_engine.parse_dxpedition_message(
                    m.get("call_to"), m.get("call_de"), m.get("senderCall"),
                    m.get("report_or_grid"), self._qso_engine.my_call)
                print(f"[autoqso] DXpedition/multistream parsed -> {parsed!r}")
            else:
                parsed = qso_engine.parse_message(m["message"])
                # Same diagnostic, standard-format side: any raw decode
                # whose sender is our CURRENT partner (bounded to one
                # callsign, not the full band - safe to always print).
                # Confirms whether RI1FJL-style stations sometimes answer
                # in plain (non-multistream) format too, and whether our
                # own parser recognizes it.
                _partner = (self._qso_engine.partner_call or "").upper()
                if _partner and str(m.get("call_de", "")).upper() == _partner:
                    print(f"[autoqso] standard decode from partner {_partner}: "
                          f"{m.get('message')!r} -> parsed={parsed!r}")
            # NOTE (perf): removed the per-decode print — it logged EVERY
            # FT8/FT4 decode (20-40/sec on a busy band), and each print is a
            # blocking syscall clogging the event loop.
            # Uncomment when debugging autoQSO:
            # print(f"[autoqso] DECODE: msg={m['message']!r} mode={m.get('mode')} parsed={parsed} engine_state={self._qso_engine.state} partner={self._qso_engine.partner_call}")
            if parsed is None:
                return
            # Ignore our own signal (echo from USB audio) — call_de is US
            if parsed.get('call_de', '').upper() == self._qso_engine.my_call.upper():
                return

            # The FT8 safety timer expired and the operator hasn't
            # confirmed presence yet (see "ft8_timer_expired"/
            # "ft8_timer_confirm" in _ws_msg) - COMPLETELY ignore the
            # decode for automation purposes (don't start, don't
            # retransmit, don't even reply to a partner mid-QSO). haltTx()
            # on the frontend has already stopped the current transmission
            # before sending this signal; this flag ensures NOTHING new
            # starts until the operator responds.
            if not self._ft8_operator_present:
                return

            result = self._qso_engine.on_decode(parsed)
            if result is None:
                # Real WSJT-X/JTDX resend whatever message matches the
                # current QSO state on EVERY TX period (process_Auto /
                # genStdMsgs in mainwindow.cpp) - if the partner hasn't
                # replied, the SAME message goes out again automatically,
                # because the state didn't advance. Our engine is
                # event-driven (reacts only to a new incoming decode), so
                # it needs this explicit check instead: one lost
                # transmission (routine under QSB) used to mean total
                # silence until a 60s give-up. It now retransmits the last
                # sent message and only gives up after a bounded retry
                # count - JTDX has the same optional feature (default
                # off, 3-5 tries when enabled); ours is always on because
                # the automation runs unattended and must free up for the
                # next caller.
                if not m.get("early"):      # the partner may still be decoded in this window
                    await self._check_retry_or_giveup()
                return

            if result.get("action") == "give_up":
                # The partner kept transmitting (repeating their grid, or
                # repeating their own unconfirmed raw report) but never
                # actually confirmed our report - the engine already
                # called abort_qso() internally (see
                # QsoEngine._give_up_stuck_report /
                # MAX_REPORT_REPEATS), we just do the same bookkeeping as
                # the silence-based give-up in _check_retry_or_giveup so
                # the UI/stale-TX guard stay consistent.
                print(f"[autoqso] {result.get('call_de')} keeps replying but "
                      f"never confirmed our report after "
                      f"{qso_engine.MAX_REPORT_REPEATS} tries — abandoning QSO")
                self._qso_period_locked = False
                self._autoqso_tx_seq += 1  # see comment at REST /api/ft8/halt
                await self.hub.broadcast({"type": "auto_qso_status",
                                           "state": "IDLE", "partner": None})
                return

            if result.get("action") == "new_caller":
                call_de = result["call_de"]
                if qso_engine.base_call(call_de) in self._auto_skip:
                    return
                # Rather than starting the QSO immediately on
                # the first 'new_caller' seen, collect candidates for a
                # short window and let _decide_best_caller choose.
                # on_decode() is pure here (doesn't mutate engine state for
                # 'new_caller' - only start_qso does), so it's safe to see
                # this action repeatedly for different candidates without
                # committing to any of them yet.
                snr = m.get("snr_db", m.get("snr", 0))
                uid = getattr(self, "_autoqso_uid", None)
                worked = False
                try:
                    if uid:
                        worked = bool(qso_db.worked_before(uid, call_de).get("worked"))
                except Exception as e:
                    print(f"[autoqso] worked_before lookup failed for {call_de}: {e}")
                self._cq_candidates[call_de] = {
                    "call_de": call_de, "snr": snr, "worked_before": worked,
                    "parsed": parsed, "m": m,
                }
                print(f"[autoqso] {call_de} replied to CQ (snr={snr}, worked_before={worked}) "
                      f"- candidate {len(self._cq_candidates)}/? this window")
                if self._cq_decision_task is None or self._cq_decision_task.done():
                    self._cq_decision_task = asyncio.create_task(self._decide_best_caller())
                return

            if result.get("action") == "partner_busy":
                # FIX: this used to
                # abort_qso() INSTANTLY the moment the partner replied to
                # ANYONE else, on the assumption that a normal 1:1 station
                # can only run one exchange at a time, so that's proof
                # they moved on. True for a normal station - WRONG for an
                # MSHV multistream station, which legitimately interleaves
                # replies to several callers within the same pileup and
                # comes back to us a few periods later. Instantly
                # abandoning made the automation give up on real DXpeditions
                # after the very first sighting of them answering someone
                # else, forcing the operator to work the whole QSO by
                # hand. Now routed through the SAME bounded retry/give-up
                # timer as "no reply this period" (_check_retry_or_giveup)
                # instead of an instant abort - a normal station that
                # really has moved on still gets abandoned, just after up
                # to 4 retry periods instead of on the first sighting.
                print(f"[autoqso] {result['call_de']} transmitting to another "
                      f"station this period — waiting (retry/give-up timer applies)")
                await self._check_retry_or_giveup()
                return

            if result.get("action") == "reply":
                _seq = self._reserve_tx_seq()
                if result.get("qso_complete"):
                    self._final_tx_seq = _seq
                await self._dispatch_auto_reply(result, m, tx_seq=_seq)

                if result.get("qso_complete"):
                    await self._log_completed_auto_qso(m)
                else:
                    await self.hub.broadcast({"type": "auto_qso_status",
                                               "state": self._qso_engine.state,
                                               "partner": self._qso_engine.partner_call})
        except Exception as e:
            print(f"[autoqso] automation processing ERROR: {e}")

    async def _log_completed_auto_qso(self, m: dict):
        """
        Auto-saves a just-completed QSO to the operator's log and
        broadcasts the completion. Extracted (2026-09-03) so it can be
        called from BOTH places a QSO can reach qso_complete=True: the
        normal in-progress exchange (the "reply" action handler in
        _process_auto_qso, on_decode called directly) AND a QSO that
        completes on its VERY FIRST decode via start_qso's initial_decode
        (the "new_caller" handler) - before this extraction, that second
        path never called this logging code at all, so a QSO completing
        immediately on its first exchange (more likely now, since the
        RRR->RR73 shortcut makes an R+report complete right away instead
        of needing a follow-up round) was transmitted correctly but
        silently never written to the log.
        """
        print(f"[autoqso] QSO with {self._qso_engine.partner_call} completed (73)")
        # Send the FULL QSO data to pre-fill the logging form
        # BEFORE abort_qso() (which resets partner_call/grid/
        # reports back to None) — the user must confirm it
        # themselves ("+ LOG QSO" button), the automation does
        # NOT write directly to the log.
        # NOTE: the "R" prefix (e.g. "R-15") is an FT8 protocol
        # marker ("acknowledging + here's my report"), NOT part
        # of the actual signal report value — strip it before
        # putting it in the log field, to keep the standard
        # ADIF format.
        rst_rcvd = self._qso_engine.partner_report_recv or ""
        if rst_rcvd.startswith("R"):
            rst_rcvd = rst_rcvd[1:]
        rst_sent = self._qso_engine.partner_report_sent or ""
        if not rst_sent:
            # FIX: if our own
            # silence give-up timer (_check_retry_or_giveup) already
            # abandoned this QSO and the partner's delayed confirmation
            # then arrived and resumed it as a fresh "new caller" (see
            # the new_caller branch above and MAX_REPORT_REPEATS /
            # should_give_up), THIS engine instance never actually
            # recorded sending them a report - even though a real one
            # clearly went out over the air (they're confirming it right
            # now). A permanently blank RST Sent is worse than a
            # best-effort value: fall back to the current decode's own
            # measured SNR, the same source _dispatch_auto_reply uses for
            # needs_measured_report.
            rst_sent = self._format_report(m.get("snr_db", m.get("snr", 0)))
        elif rst_sent.startswith("R"):
            rst_sent = rst_sent[1:]
        # AUTO-SAVE the QSO to the operator's log (design
        # decision: the automation saves it itself, the operator
        # can edit it afterward in MY QSO LOG — instead of
        # manual confirmation, which at a club station running
        # unattended used to get skipped and QSOs were lost).
        try:
            from datetime import datetime as _dtx, timezone as _tzx
            # FIX:
            # this used to log qso_date/time_on as the moment
            # the QSO COMPLETED (right after sending our final
            # 73), not when it STARTED. WSJT-X/JTDX freeze
            # TIME_ON near the start of the exchange instead
            # (per WSJT-X dev discussion: "received grid
            # messages and reports will set start time... if
            # start time is not already set" - i.e. at Tx2/Tx3,
            # the first REAL two-way exchange, not the first
            # call attempt).
            #
            # FOLLOW-UP FIX:
            # the first version of this fix used
            # self._qso_engine.started_at, which is set the
            # moment WE start CALLING a station (start_qso()) -
            # on a busy/weak station that takes several retries
            # to even hear us, that's several minutes BEFORE any
            # real contact, and got logged as the QSO's start.
            # first_contact_at is set instead the first time the
            # PARTNER actually responds (see on_decode()) -
            # matches WSJT-X's Tx2/Tx3 anchor, not our own
            # possibly-long calling/retry period. Falls back to
            # started_at (e.g. a QSO ended before any reply ever
            # arrived - shouldn't normally reach this qso_complete
            # branch at all, but stay defensive) and finally to
            # "now" if even that's missing.
            _start_epoch = (self._qso_engine.first_contact_at or
                             self._qso_engine.started_at or
                             _dtx.now(_tzx.utc).timestamp())
            _start_dt = _dtx.fromtimestamp(_start_epoch, _tzx.utc)
            # time_off: the actual completion moment (right
            # after sending our final 73) - distinct from
            # time_on on purpose, per ADIF (TIME_ON/TIME_OFF
            # are separate fields) and WSJT-X's own Log QSO
            # window (separate start/end date-time). Previously
            # this wasn't passed at all, so qso_db.add_qso()
            # silently defaulted it to time_on - not a
            # deliberate "we don't need it", just an oversight.
            # (qso_db has no separate qso_date_off column, so a
            # QSO that happened to straddle UTC midnight would
            # log an end time earlier than the start time -
            # accepted: FT8/FT4 exchanges take seconds to a few
            # minutes, this can't realistically happen.)
            _end_dt = _dtx.now(_tzx.utc)
            _uid = getattr(self, "_autoqso_uid", None)
            _freq_hz = int(getattr(self.rig, "freq", 0) or 0)
            _band = self._get_band_for_freq(_freq_hz) or ""
            # Grid: from the QSO if the partner sent it;
            # otherwise from the decode cache (their earlier CQ with a grid).
            _grid = (self._qso_engine.partner_grid or
                     getattr(self, "_call_grid_cache", {}).get(
                         (self._qso_engine.partner_call or "").upper(), ""))
            if _uid:
                _new = {
                    "call": self._qso_engine.partner_call,
                    "qso_date": _start_dt.strftime("%Y%m%d"),
                    "time_on": _start_dt.strftime("%H%M%S"),
                    "time_off": _end_dt.strftime("%H%M%S"),
                    "band": _band,
                    "mode": self._ft8_decode_mode,
                    "freq": f"{_freq_hz/1e6:.6f}" if _freq_hz else "",
                    "rst_sent": rst_sent,
                    "rst_rcvd": rst_rcvd,
                    "gridsquare": _grid or "",
                    "my_call": self._qso_engine.my_call or "",
                    "my_gridsquare": self._qso_engine.my_grid or "",
                    "source": "auto", "contest_id": "auto",
                }
                try:
                    self._contest_fill(_uid, _new)
                except Exception as e:      # the contact matters more
                    _new.pop("contest_id", None)
                    print(f"[contest] QSO logged outside the contest: {e}", flush=True)
                try:
                    _saved = qso_db.add_qso(_uid, _new)
                except Exception:
                    # Never lose a contact: kept in a text file and put into
                    # the log later (_backup_loop -> qso_db.rescue_import)
                    qso_db.rescue_qso(_uid, _new)
                    await self._toast_user(_uid, f"⚠ Nie udało się zapisać QSO z {_new['call']} do bazy — "
                                                 f"zachowane w pliku, serwer dopisze je do logu", "error")
                    raise
                _again = _saved.get("duplicate")
                if not _again:
                    print(f"[autoqso] QSO SAVED to log: "
                          f"{self._qso_engine.partner_call} {_band} "
                          f"{self._ft8_decode_mode}")
                    await self._send_user(_uid, {"type": "qso_logged", "qso": _saved})
                # FIX: push to CloudLog. Manual "+ LOG QSO"
                # (POST /api/qsolog, ~line 3864) has always done
                # this, but this auto-save path (the automation
                # writing the QSO itself on "73") never did —
                # QSOs made via auto-answer never reached
                # CloudLog, only ones added by hand.
                if not _again:
                    self._upload_qso(_uid, _saved)
            else:
                print("[autoqso] WARNING: no operator uid - "
                      "QSO NOT auto-saved", flush=True)
        except Exception as _e:
            print(f"[autoqso] QSO auto-save ERROR: {_e}", flush=True)
        await self.hub.broadcast({"type": "auto_qso_complete",
                                   "dxCall": self._qso_engine.partner_call,
                                   "dxGrid": self._qso_engine.partner_grid or "",
                                   "rstSent": rst_sent,
                                   "rstRcvd": rst_rcvd,
                                   "mode": self._ft8_decode_mode})
        await self.hub.broadcast({"type": "auto_qso_status",
                                   "state": "DONE",
                                   "partner": self._qso_engine.partner_call})
        self._qso_engine.abort_qso()  # back to IDLE, partner_call=None
        self._qso_period_locked = False  # unlock the period for the next QSO
        # No queue (removed 2026-08-26) - we're free again and
        # will answer whoever calls next.

    async def _decide_best_caller(self):
        """After a short collection window,
        pick the best of the candidates gathered in self._cq_candidates
        (see the 'new_caller' branch in _process_auto_qso above) and start
        the QSO with that one only - collect replies, then pick by priority,
        instead of grabbing whichever decoded first. Runs as its own task
        so _process_auto_qso (called
        per-decode, sequentially, from _ft8_rx_loop) never blocks waiting
        for this - other decodes in the same batch keep being processed
        and can add more candidates while this sleeps.
        """
        # Trade-off: every extra ms here delays the reply even when there's
        # only ONE caller (the common case) - comes straight out of the
        # margin the Step 0 early-decode fix just bought back. Kept short
        # (0.3s) on purpose - per rx_loop.rs's own comments, a single decode
        # pass (where most CQ replies will have already arrived) takes
        # ~150-200ms, so 0.3s catches the common case without eating much
        # into the window-timing cap (item B, ~1.5s).
        _COLLECT_WINDOW_S = 0.3
        await asyncio.sleep(_COLLECT_WINDOW_S)
        # Callers from the early decode: weaker ones are still to come, and
        # our window has not started yet, so choosing now would gain nothing.
        _win = ft4_encoder.FT4_SLOT_TIME if self._ft8_decode_mode == "FT4" else 15.0
        while self._ft8_early_open and _win * 0.6 < time.time() % _win < _win - 0.4:
            await asyncio.sleep(0.05)
        # The message closing the previous contact is still waiting for our
        # window or on the air. A reply scheduled now would replace it and that
        # station would never get its RR73. If something else replaces it (STOP
        # TX, change of band, a station chosen by hand), nobody is answered here.
        _seq, _until = self._autoqso_tx_seq, time.time() + 4 * _win
        while self._final_tx_seq == _seq == self._autoqso_tx_seq and time.time() < _until:
            await asyncio.sleep(0.05)
        if self._autoqso_tx_seq != _seq or not (self._auto_seq_enabled and self._ft8_operator_present):
            self._cq_candidates = {}
            return
        candidates = list(self._cq_candidates.values())
        self._cq_candidates = {}
        if not candidates:
            return
        # Something else (a manual click, or this task losing a race with
        # another one - shouldn't happen since _process_auto_qso only
        # starts a new task when none is pending, but cheap to guard)
        # already moved us out of IDLE while we were collecting.
        if self._qso_engine.state != qso_engine.ST_IDLE:
            print(f"[autoqso] {len(candidates)} CQ-reply candidate(s) collected, "
                  f"but engine already busy ({self._qso_engine.state}) - skipping")
            return
        chosen = qso_engine.pick_best_caller(candidates)
        call_de, parsed, m = chosen["call_de"], chosen["parsed"], chosen["m"]
        if len(candidates) > 1:
            others = ", ".join(f"{c['call_de']}(snr={c['snr']},b4={c['worked_before']})"
                               for c in candidates if c is not chosen)
            print(f"[autoqso] Picked {call_de} (snr={chosen['snr']}, "
                  f"worked_before={chosen['worked_before']}) over "
                  f"{len(candidates) - 1} other caller(s): {others}")
        # Someone replied to our CQ while we were free (IDLE) - stop the
        # periodic CQ calling (we're moving into a QSO with this station).
        # No queue (removed 2026-08-26): we're always IDLE here by
        # construction (the engine only returns 'new_caller' from ST_IDLE -
        # see on_decode), so start_qso always applies.
        if self._cq_calling:
            print(f"[cq] {call_de} replied to CQ - stopping CQ, starting QSO")
            self._stop_cq_calling()
        print(f"[autoqso] Auto-starting QSO with {call_de} (idle)")
        self._auto_band = (self._get_band_for_freq(int(self.rig.freq or 0)),)
        self._qso_engine.grid_exchange = self._grid_contest(self._autoqso_uid)
        start_result = self._qso_engine.start_qso(call_de, initial_decode=parsed)
        if start_result and start_result.get("action") == "reply":
            _seq = self._reserve_tx_seq()
            await self._process_tx_freeze_rx_follow(m)      # several callers: back to the chosen one
            if start_result.get("qso_complete"):
                self._final_tx_seq = _seq
            await self._dispatch_auto_reply(start_result, m, tx_seq=_seq)
            if start_result.get("qso_complete"):
                # FIX: a QSO can complete on its VERY FIRST exchange right
                # here - e.g. our own silence give-up timer (MAX_REPORT_REPEATS
                # / should_give_up) already abandoned a stalled QSO with
                # this station, and their delayed confirmation then arrives
                # and gets treated as a fresh 'new_caller' whose first
                # message is ALREADY a completing R+report/73/RR73/RRR
                # (more likely now that R+report itself completes
                # immediately, see the RRR->RR73 shortcut). This branch
                # used to just dispatch the reply and return WITHOUT ever
                # calling the qso_complete logging code below (that only
                # lived inside the separate "action == reply" handler) -
                # the QSO was transmitted correctly but silently never
                # written to the log at all.
                await self._log_completed_auto_qso(m)
                return
        await self.hub.broadcast({"type": "auto_qso_status",
                                   "state": self._qso_engine.state,
                                   "partner": self._qso_engine.partner_call})

    async def _dispatch_auto_reply(self, result: dict, m: dict, tx_seq: int = None):
        """Substitutes the measured SNR (if required) and schedules
        sending the reply generated by the QSO engine.

        tx_seq: see _reserve_tx_seq - MUST be reserved BY THE CALLER,
        synchronously, before the first await (this method has its own
        await below — hub.broadcast — which is exactly the kind of point
        where another task could slip in if the number were reserved only here)."""
        if result.get("needs_measured_report"):
            result = dict(result)  # nie mutuj oryginalnego dict z silnika
            # FIX: reuse the ALREADY FROZEN
            # report if one exists for this QSO, instead of recomputing
            # from the current decode's SNR every time. needs_measured_report
            # fires again whenever the partner repeats their grid/report
            # (they didn't hear our first reply) - qso_engine.py's own
            # comment at the "repeated call" branch already documents the
            # intended behavior ("report is already frozen, webapp will
            # supply the same value - consistently"), but this call site
            # never actually implemented that: it always overwrote
            # partner_report_sent with a fresh _format_report(current SNR).
            # Symptom: on a retry where the partner's SNR reading drifted
            # between the first and second raw-report exchange, the SECOND
            # (different) value got both transmitted and logged, while the
            # partner may have already completed the QSO based on the
            # FIRST value they actually received - our log then disagreed
            # with what we actually sent them the first time.
            _frozen = self._qso_engine.partner_report_sent
            if _frozen:
                result["report_or_grid"] = _frozen
            else:
                result["report_or_grid"] = self._format_report(m.get("snr_db", m.get("snr", 0)))
                self._qso_engine.record_sent_report(result["report_or_grid"])
        # Broadcast the currently frozen reports (single source of truth for
        # every caller of this method) so clients update their macro-3
        # preview and log fields to the value actually being transmitted.
        # Without this, clients only learned the frozen report at QSO
        # completion and displayed a stale/unrelated SNR during the QSO.
        rst_sent = self._qso_engine.partner_report_sent or ""
        if rst_sent.startswith("R"):
            rst_sent = rst_sent[1:]
        rst_rcvd = self._qso_engine.partner_report_recv or ""
        if rst_rcvd.startswith("R"):
            rst_rcvd = rst_rcvd[1:]
        await self.hub.broadcast({"type": "auto_qso_status",
                                   "state": self._qso_engine.state,
                                   "partner": self._qso_engine.partner_call,
                                   "rstSent": rst_sent, "rstRcvd": rst_rcvd})
        await self._send_auto_tx(result, partner_decode=m, tx_seq=tx_seq)

    @staticmethod
    def _cut_start(pcm: bytes, seconds: float) -> bytes:
        """48 kHz mono int16 without its first seconds, with a 10 ms fade-in
        so that the start in the middle of a tone does not click."""
        x = np.frombuffer(pcm, dtype=np.int16)[int(seconds * 48000):].copy()
        n = min(480, len(x))
        x[:n] = x[:n] * (0.5 - 0.5 * np.cos(np.pi * np.arange(n) / 480))
        return x.tobytes()

    def _period_for_call(self, call: str):
        """Our TX period for a station heard before, None when it was not."""
        window_s = ft4_encoder.FT4_SLOT_TIME if self._ft8_decode_mode == "FT4" else 15.0
        return self._period_from_epoch(self._call_last_heard.get(call.upper()), window_s)

    def _period_from_epoch(self, recv_epoch, window_s: float):
        """Computes OUR TX period (1 or 2) from the exact (fractional)
        RECEIVE timestamp of the decode (recvEpoch, set ONCE in
        _ft8_rx_loop the moment the result comes in from Rust).

        IMPORTANT - this is NOT the partner's period flipped. So there's
        no need to compute the "partner's period" and flip it (that was
        the bug in the previous version: it used the timeStr string with
        whole-second resolution, set AFTER decoding, so it regularly
        pointed to the window ALREADY AFTER the partner — computing the
        "partner's period" from that and taking the opposite landed back
        on the partner's window, one too many).

        Rust decodes a window twice (see rx_loop.rs): early, from 11.8 s
        (FT8) or 5.0 s (FT4), and again about 1 s before its end, so the
        result can come before or after the boundary. The shift by 35 % of
        a window maps all of that to the NEXT (= our reply) window.

        recvEpoch is set ONCE on receive, so the result is stable
        regardless of when this code later runs (instant automation vs a
        human's manual click several-odd seconds later) — exactly like
        the Tx period in WSJT-X/JTDX.

        Returns None if recv_epoch is missing/invalid."""
        if recv_epoch is None:
            return None
        try:
            window_idx = int((float(recv_epoch) + 0.35 * window_s) // window_s)
        except (TypeError, ValueError):
            return None
        return 1 if (window_idx % 2 == 0) else 2

    def _reserve_tx_seq(self) -> int:
        """Reserves a sequence number SYNCHRONOUSLY, at the exact moment
        the "this is going on air" decision is made — NOT later, inside
        _send_auto_tx (as before). Reason: _send_auto_tx and
        _dispatch_auto_reply have their OWN await points (hub.broadcast,
        PCM generation via run_in_executor) — each such await lets
        ANOTHER, EARLIER-scheduled task (a retransmit via
        asyncio.create_task, which isn't awaited here) run in the
        meantime. If the number were only assigned inside _send_auto_tx, a
        retransmit could get a NEWER number than an actually-later
        decision (e.g. a reply to a partner report just received) —
        because ordering was then decided by whatever order asyncio
        happened to give them CPU time, not the actual decision order in
        _process_auto_qso. Observed live: a stale "JO72" (Tx1) retransmit
        went out in the same window as an already-received partner
        report, instead of being blocked by the stale-TX guard.
        Reserving HERE, before any await, guarantees the numbers reflect
        the TRUE decision order."""
        self._autoqso_tx_seq += 1
        return self._autoqso_tx_seq

    async def _send_auto_tx(self, action: dict, partner_decode: dict = None, tx_seq: int = None):
        """Sends a message generated by the QSO automation, using EXACTLY
        the same path as manual TX (_ft8_tx_sequence) — meaning it
        respects the 15s window sync, PTT, etc.

        Automatically detects the partner's window and sets the OPPOSITE
        TX period, to avoid colliding (if the partner transmitted in
        period=1, we transmit in period=2).

        tx_seq: the number reserved BY THE CALLER (_reserve_tx_seq(),
        called SYNCHRONOUSLY, before any await) - if missing (None), we
        reserve one here as a safety net, but that no longer guarantees
        correct ordering relative to concurrently scheduled sends (see
        _reserve_tx_seq).
        """
        if not action:
            return
        if tx_seq is None:
            tx_seq = self._reserve_tx_seq()

        # Determine OUR TX period from the exact RECEIVE timestamp of the
        # decode (recvEpoch) — see _period_from_epoch for why this ALREADY
        # IS our window (no need to flip the "partner's period"). The
        # timestamp is set ONCE in _ft8_rx_loop, so the result is stable
        # regardless of the operator's reaction time (instant automation
        # vs a human's manual click several-odd seconds later) — exactly
        # like the Tx period in WSJT-X/JTDX.
        if partner_decode and not getattr(self, '_qso_period_locked', False):
            window_s = ft4_encoder.FT4_SLOT_TIME if self._ft8_decode_mode == "FT4" else 15.0
            my_period = self._period_from_epoch(partner_decode.get('recvEpoch'), window_s)
            if my_period is not None:
                if self._ft8_tx_period != my_period:
                    self._ft8_tx_period = my_period
                    print(f"[autoqso] Auto-period (recvEpoch={partner_decode.get('recvEpoch')}): "
                          f"my_period={my_period}")
                    await self.hub.broadcast({"type": "ft8_tx_period", "period": my_period})
                self._qso_period_locked = True  # hold the period for the whole QSO

        print(f"[autoqso] Scheduling TX: {action['call_to']} {action['call_de']} "
              f"{action['report_or_grid']} (r_flag={action.get('r_flag', False)})")

        # Dedup — don't send the same message twice in a row.
        # FIX (2026-10-20): the key used to be just (call_to,
        # report_or_grid), missing r_flag - a plain report ("-10") and its
        # later R-prefixed acknowledgment ("R-10", same report_or_grid
        # value, r_flag=True) collided on this key. If the automation sent
        # "-10" and then needed to send "R-10" next (same call_to/report,
        # only r_flag differs) while still inside the same locked TX
        # window, this treated it as a duplicate of the message that just
        # went out and silently dropped it - skipping the acknowledgment
        # the partner was waiting for.
        tx_key = (action['call_to'], action.get('report_or_grid'), action.get('r_flag', False))
        # Only while it is on the air: the same message still waiting for our
        # window has just lost its number to this one, so this one must go.
        if self._ft8_on_air == tx_key:
            print(f"[autoqso] Duplicate TX {tx_key} — ignoring")
            return

        # Remember EXACTLY what we sent and when - _process_auto_qso uses
        # this for a possible retransmit (should_retransmit), if the
        # partner doesn't reply in time.
        self._last_auto_tx_action = dict(action)
        self._qso_engine.record_tx_sent()

        # Sequence number for THIS specific action (reserved by the
        # caller, see _reserve_tx_seq) — used by the stale-TX guard in
        # _ft8_tx_sequence_inner right before PTT: if a NEWER action has
        # been scheduled between scheduling this send and its actual PTT,
        # this old one is by definition stale — regardless of what state
        # the QSO engine happens to be in (the first version of this
        # guard, based on partner_call+is_active(), incorrectly blocked
        # EXACTLY the action that legitimately ends the QSO, since the
        # final "73" itself flips the engine to DONE state before it even
        # gets to go on air).
        my_tx_seq = tx_seq

        # Generate PCM BEFORE starting the TX task — eliminates ~500ms of DT delay
        ct, cd, rg, rf = (action["call_to"], action["call_de"],
                          action["report_or_grid"], action.get("r_flag", False))
        is_ft4 = (self._ft8_decode_mode == "FT4")
        _split = self._fake_split_plan()
        freq_hz = _split["new_audio_hz"] if _split else self._ft8_tx_freq_hz
        try:
            import time as _pt
            _t = _pt.time()
            if is_ft4:
                pcm, _dbg, dur = await asyncio.get_running_loop().run_in_executor(
                    None, lambda: ft4_encoder.generate_tx_pcm48k_ft4(
                        ct, cd, rg, rf, base_freq_hz=freq_hz))
            else:
                pcm, _dbg, dur = await asyncio.get_running_loop().run_in_executor(
                    None, lambda: ft8_encoder.generate_tx_pcm48k(
                        ct, cd, rg, rf, base_freq_hz=freq_hz))
            # Keep ldpc_valid in the cache - otherwise, when the cache is
            # reused, debug={} and the code falsely warns ldpc_valid=None
            # (even though the PCM is valid).
            self._pre_pcm_cache = (ct, cd, rg, pcm, dur, _dbg.get("ldpc_valid"), rf, freq_hz, is_ft4)
            print(f"[ft8] PCM ready ({dur:.2f}s, gen={(_pt.time()-_t)*1000:.0f}ms, "
                  f"ldpc_valid={_dbg.get('ldpc_valid')})")
        except Exception as e:
            print(f"[ft8] pre_gen error: {e}")

        asyncio.create_task(self._ft8_tx_sequence(ct, cd, rg, rf, auto_respond=True, tx_seq=my_tx_seq))

    async def _ft8_rx_loop(self):
        """
        Background loop: receives FT8/FT4 decode results from Rust
        (ham_audio.exe) via ft8_rust_receiver and broadcasts them to WS
        clients. Rust itself manages window timing (pop at boundary, decode, send JSON).
        """
        print("[ft8rx] Rust-based decode loop start", flush=True)
        import time as _time_rx
        while True:
            try:
                if not (self._ft8_rx_enabled and self.rust_audio and
                        self.rust_audio.ft8_rx_enabled):
                    await asyncio.sleep(0.2)
                    continue

                msg = await self.rust_audio.ft8_get_decode()
                if msg is None:
                    continue

                if msg.get("type") == "startup_stats":
                    # Diagnostics: how many threads rayon (the parallel
                    # candidate-decode pool) actually uses, and how many
                    # logical cores the system sees, sent ONCE on every
                    # Rust->Python connection. Weak/unexpected parallelism
                    # (e.g. a machine with performance/efficiency cores
                    # where rayon by default sees fewer threads than there
                    # are physical cores) is one of the still-unconfirmed
                    # hypotheses for why decode_elapsed_s/pass_elapsed_s
                    # doesn't respond to further fixes - this line settles
                    # it directly, without guessing.
                    if VERBOSE:
                        print(f"[ft8dec] startup: rayon_threads={msg.get('rayon_threads', 0)} "
                              f"cpus={msg.get('cpus', 0)}", flush=True)
                    continue

                if msg.get("type") == "pass_stats":
                    # Diagnostics: time (measured in Rust, from the start
                    # of decoding THIS window) until THIS batch of results
                    # (one pass, BEFORE signal subtraction) was ready to
                    # send. This is exactly what the "stream pass-0
                    # results" change was meant to speed up from ~1.1s to
                    # ~150-200ms. This line appears RIGHT BEFORE the
                    # corresponding "[ft8rx] decode -> UI: ..." lines for
                    # the same batch. spec_ms/find_cand_ms/par_decode_ms/
                    # n_cand: the full phase breakdown of this pass — added
                    # after four consecutive fixes (streaming, FFT cache,
                    # LDPC cache, tokio keep-alive) did NOT move
                    # pass_elapsed_s on real hardware at all, so guessing
                    # the next cause stopped making sense — this breakdown
                    # shows BY NAME which phase actually eats the time.
                    if VERBOSE:
                        print(f"[ft8dec] pass_elapsed_s={msg.get('pass_elapsed_s', 0):.3f} "
                              f"n={msg.get('n', 0)} spec_ms={msg.get('spec_ms', 0):.1f} "
                              f"find_cand_ms={msg.get('find_cand_ms', 0):.1f} "
                              f"par_decode_ms={msg.get('par_decode_ms', 0):.1f} "
                              f"n_cand={msg.get('n_cand', 0)} "
                              f"demod_ms_sum={msg.get('demod_ms_sum', 0):.1f} "
                              f"ldpc_ms_sum={msg.get('ldpc_ms_sum', 0):.1f}", flush=True)
                    continue

                if msg.get("type") == "decode_stats":
                    # Diagnostics: TOTAL decode time in Rust (decode_ft8/
                    # decode_ft4, with ALL signal-subtraction passes) for
                    # THIS window. Since 2026-08-14 Rust streams the
                    # results of EVERY pass as soon as they're
                    # decoded+deduped, BEFORE signal subtraction (see
                    # decode_and_subtract in mod.rs) — so this line (and
                    # its decode_elapsed_s) no longer directly corresponds
                    # to the pos_in_win of the first decodes from this
                    # window (those arrive much earlier, usually right
                    # after pass 0 alone). It's still an upper bound on the
                    # total cost (all passes combined).
                    if VERBOSE:
                        print(f"[ft8dec] decode_elapsed_s={msg.get('decode_elapsed_s', 0):.3f} "
                              f"n_results={msg.get('n_results', 0)}", flush=True)
                    # Refresh AP (a priori) decode hints once per COMPLETED
                    # window (not per-mutation-site - the QSO engine has
                    # ~15 call sites that touch partner_call, scattering
                    # a sync call across all of them is fragile and easy to
                    # miss one; hints only need to be fresh by the START of
                    # the NEXT decode cycle anyway, and this fires exactly
                    # once per cycle regardless of which handler last
                    # changed the state). See ap.rs/build_hypotheses in Rust.
                    await self._sync_ap_hints()
                    self._ft8_early_open = False
                    # The whole window is known now: time to see whether the
                    # partner stayed silent (early decodes do not decide that).
                    if self._auto_seq_enabled and self._ft8_operator_present:
                        await self._check_retry_or_giveup()
                    continue

                if msg.get("type") != "wsjtx_decode":
                    continue

                # Exact (fractional) RECEIVE timestamp of this decode from
                # Rust — used BELOW instead of timeStr (an HHMMSS string,
                # whole-second resolution, set by Rust AFTER decoding
                # finishes, so it almost always already points to the NEXT
                # window relative to the one the partner actually
                # transmitted in) to compute the TX period (see
                # _period_from_epoch). Set ONCE, here, so it's independent
                # of how long the operator later takes to click the station.
                msg["recvEpoch"] = time.time()
                if msg.get("early"):
                    self._ft8_early_open = True

                # Running total for internal use. The old per-message log was
                # throttled (first 10, then every 20th), which looked like the
                # decoder "only found 1" when it had actually found many — the
                # messages were decoded and broadcast, just not printed. We now
                # log every decode compactly so the count in the log matches
                # what the operator sees in the UI.
                self._ft8_dbg_count = getattr(self, "_ft8_dbg_count", 0) + 1
                # pos_in_win: where in the current 15s/7.5s window the
                # MOMENT this decode was RECEIVED from Rust falls.
                # Diagnostics for the suspicion that processing (decoding +
                # up to 3 signal-subtraction passes) on a crowded band can
                # take long enough that recvEpoch already falls in the NEXT
                # window relative to the one the partner actually
                # transmitted in — which would shift the computed TX period
                # by a whole extra round (see _period_from_epoch). Small
                # pos_in_win (~0-3s) = decode arrived fresh, as expected.
                # Large pos_in_win (~10s+) = suspiciously late, worth investigating.
                _win_s = ft4_encoder.FT4_SLOT_TIME if self._ft8_decode_mode == "FT4" else 15.0
                _pos_in_win = msg["recvEpoch"] % _win_s
                if VERBOSE:
                    print(f"[ft8rx] decode -> UI: {msg.get('message','?')} "
                          f"(#{self._ft8_dbg_count}, clients={len(self.online_users)}, "
                          f"pos_in_win={_pos_in_win:.2f}s)",
                          flush=True)

                # Broadcast to browsers
                await self.hub.broadcast(msg)
                # ALL.TXT: do pliku kazdego zalogowanego, kto ma otwarta zakladke
                # FT8 (widzi te dekody), oraz posiadacza radia. Wczesniej tylko
                # posiadacza radia - zywy raport: z godziny pracy zapisalo sie 5
                # minut, bo przez reszte czasu nikt nie mial przejetego radia.
                _all_uids = {info.get("user_id") for _ws, info in list(self.online_users.items())
                             if "ft8" in self.hub._subs.get(_ws, set())}
                _all_uids.add(self.radio_lock.get("user_id"))
                for _all_uid in _all_uids:
                    self._all_log.write(
                        _all_uid, True, self.rig.freq,
                        msg.get("mode") or self._ft8_decode_mode, msg.get("snr", 0),
                        msg.get("deltaTime", 0.0), msg.get("deltaFreq", 0),
                        msg.get("message", ""), msg.get("timeStr", ""), msg["recvEpoch"])
                # PSK Reporter (if the admin enabled it): the transmitting
                # station of every standard message. Free text is skipped
                # ("TNX 73 GL" would otherwise look like a callsign "73").
                if self.cfg.get("pskReporter") and msg.get("msgType", "std") in ("std", "nonstd", "dxped"):
                    try:
                        _pm = qso_engine.parse_message(msg.get("message", "")) or {}
                        _pc = (_pm.get("call_de") or "").upper()
                        if re.match(r"^(?=.*\d)(?=.*[A-Z])[A-Z0-9/]{3,12}$", _pc):
                            _pg = (_pm.get("extra") or "").upper()
                            if not re.match(r"^[A-R]{2}\d{2}$", _pg) or _pg == "RR73":
                                _pg = ""
                            self._psk.add(_pc, _pg,
                                          int(self.rig.freq or 0) + int(msg.get("deltaFreq", 0) or 0),
                                          int(msg.get("snr", 0) or 0),
                                          msg.get("mode") or self._ft8_decode_mode,
                                          msg["recvEpoch"])
                    except Exception as _e:
                        print(f"[pskreporter] add error: {_e}", flush=True)

                # Cache call->grid from ALL decodes. A partner replying to
                # OUR CQ doesn't send a grid (e.g. "XX0XXX JA3FYC +11"), so
                # partner_grid is sometimes empty on QSO auto-save ("saves
                # the grid sometimes, not others"). But this station
                # usually called CQ WITH a grid a moment earlier — a cache
                # lookup fills in the locator in the log.
                try:
                    _cd = (msg.get("call_de") or "").strip().upper()
                    _rg = (msg.get("report_or_grid") or "").strip().upper()
                    if (_cd and len(_rg) == 4 and _rg[0].isalpha()
                            and _rg[1].isalpha() and _rg[2].isdigit()
                            and _rg[3].isdigit() and _rg != "RR73"):
                        # RR73 formally matches the locator pattern (letters
                        # A-R + digits) — the protocol DELIBERATELY chose an
                        # Antarctica grid to signal QSO end. Without this
                        # exclusion it ended up in the cache and got logged
                        # as the partner's "grid locator".
                        _gc = getattr(self, "_call_grid_cache", None)
                        if _gc is None:
                            _gc = self._call_grid_cache = {}
                        if len(_gc) > 1000:
                            _gc.clear()
                        _gc[_cd] = _rg
                except Exception:
                    pass

                # Cache call -> last RECEIVE epoch heard transmitting.
                # Needed to auto-pick the correct TX period (1/2, see
                # _period_from_epoch) when manually starting a QSO with a
                # NAMED station we've only seen in the decode window, not
                # yet exchanged with directly (see the "Manual TX grid"
                # handler above) - without this the operator had to figure
                # out and set the period by hand every time, or risk
                # transmitting in the SAME period as the station they're
                # calling. The odd/even period pattern is
                # absolute (tied to UTC time, not relative to when we heard
                # them), so even a STALE cached epoch from minutes ago still
                # correctly says which period that station uses, as long as
                # they haven't switched mid-session (atypical).
                try:
                    # In a Fox message call_de is the second Hound, not the sender
                    _sender_call = ((msg.get("senderCall") if msg.get("isDxpedition") else msg.get("call_de"))
                                    or "").strip().upper()
                    if _sender_call and not _sender_call.startswith("<"):
                        _lh = self._call_last_heard
                        if len(_lh) > 1000:
                            _lh.clear()
                        _lh[_sender_call] = msg["recvEpoch"]
                except Exception:
                    pass

                # Feed the known-callsign pool for validating/correcting
                # garbled callsigns in CW decodes. Sources: FT8 decodes, QSO log, DX cluster spots.
                try:
                    _calls = [msg.get("call_de"), msg.get("call_to")]
                    if deepcw_engine is not None:
                        deepcw_engine.add_known_calls(
                        [c for c in _calls if c and not str(c).startswith("<")]
                    )
                except Exception:
                    pass

                # Wolny tekst, telemetria i komunikaty zawodowe (msgType z
                # unpack.rs) sa tylko wyswietlane: parse_message rozbiera tekst
                # po spacjach, wiec np. "SQ3MZM DE SP3XYZ" wygladalby jak
                # wywolanie od stacji "DE", a "SQ3MZM K1ABC 559 FL" jak Tx1.
                if msg.get("msgType", "std") not in ("std", "nonstd", "dxped"):
                    continue

                # Auto-follow RX/TX to the station transmitting to us
                # (respects Hold TX). Called ALWAYS - the method itself
                # checks whether TX is frozen and decides which markers to move.
                await self._process_tx_freeze_rx_follow(msg)
                if self._auto_seq_enabled:
                    await self._process_auto_qso(msg)

            except Exception as e:
                print(f"[ft8rx] ERROR: {e}", flush=True)
                await asyncio.sleep(1.0)


    async def _waterfall_loop(self):
        """
        Background loop: every WF_INTERVAL_S streams a compact spectrum
        column (scope/waterfall) to all WS clients. Independent of the FT8
        decode cycle (which runs every 15s) — gives a smoothly scrolling
        waterfall regardless of decode cadence. Runs ONLY when FT8 RX is
        enabled (the same switch as decoding), to avoid wasting CPU when
        no one is looking at the tab.
        """
        WF_INTERVAL_S = 0.2
        level = waterfall.Leveler((waterfall.F_MAX - waterfall.F_MIN) / waterfall.N_BINS, WF_INTERVAL_S)
        while True:
            await asyncio.sleep(WF_INTERVAL_S)
            try:
                if not (self._ft8_rx_enabled and self.audio.rx_active):
                    continue
                samples, native_rate = self.audio.pop_waterfall_chunk()
                if samples is None or len(samples) < 64:
                    continue
                loop = asyncio.get_running_loop()
                db_column = await loop.run_in_executor(
                    None, waterfall.compute_waterfall_column, samples,
                    waterfall.N_BINS, waterfall.F_MIN, waterfall.F_MAX, native_rate)
                row = await loop.run_in_executor(None, level.column, db_column, bool(self.rig.ptt))
                await self.hub.broadcast({
                    "type": "ft8_waterfall",
                    "fMin": waterfall.F_MIN,
                    "fMax": waterfall.F_MAX,
                    "nBins": waterfall.N_BINS,
                    "data": row.tolist(),
                })
            except Exception as e:
                print(f"[waterfall] ERROR: {e}")

    async def _handle_rig_action(self, msg: dict, ws, role: str):
        """
        {type:'rig_action', id:'vfo_a'|'vfo_b'|'func_nb'|..., value?: bool}
        VFO select: id='vfo_a'/'vfo_b' -> RigCAT.set_vfo('VFOA'/'VFOB')
        Func toggle: id='func_XXX', value: bool -> RigCAT.set_func('XXX', value)
        """
        action_id = msg.get("id", "")
        if not action_id:
            return
        # Radio lock: only the TRX holder (or admin) may control it
        can, why = self._can_control_radio(ws, role)
        if not can:
            await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
            return
        if not await self._dynamic_allowed(action_id, role, "action"):
            print(f"[features] rig_action '{action_id}' denied for role {role}")
            return

        if action_id.startswith("vfo_"):
            vfo_name = "VFOA" if action_id == "vfo_a" else "VFOB" if action_id == "vfo_b" else None
            if vfo_name:
                if vfo_name != getattr(self.rig, "vfo", "VFOA") and await self._vfo_guard(ws, swap=True):
                    return
                if self.rig.sim:
                    self.rig.vfo = vfo_name
                else:
                    await self._rig_set(ws, self.rig.set_vfo(vfo_name), vfo_name)
                # Broadcast the vfo STATE to all clients — A/B buttons are
                # highlighted based on the radio's state, not the local
                # click (a new user after login sees which VFO is active).
                await self.hub.broadcast({"type": "vfo", "vfo": self.rig.vfo})

        elif action_id == "power_toggle":
            value = bool(msg.get("value", True))
            print(f"[rig] power_toggle value={value} sim={self.rig.sim} has_set_power={hasattr(self.rig, 'set_power')}", flush=True)
            if not self.rig.sim and hasattr(self.rig, "set_power"):
                try:
                    await self.rig.set_power(value)
                    self._rig_power_on = value
                    if not value:
                        self.rig.ptt_off_pending = False   # powered off = not transmitting
                    # Broadcast under the name 'power_state' (the frontend
                    # listens for this!). It used to be 'rig_power' - a
                    # different name - the message got lost and other
                    # users' buttons didn't update.
                    await self.hub.broadcast({"type": "power_state", "value": value})
                    if not value:
                        # Radio turned off — reset the waterfall for everyone
                        await self.hub.broadcast({"type": "scope_reset"})
                    if value:
                        # The radio needs time after waking up before CI-V
                        # starts responding. We wait and VERIFY it's
                        # actually alive (read freq) - without this the
                        # waterfall started blindly and loaded in SIM state
                        # while the radio was still asleep.
                        await self._verify_radio_awake_and_start_scope()
                except Exception as e:
                    print(f"[rig] set_power error: {e}", flush=True)
                    # Broadcast the real state (unchanged) so users'
                    # buttons return to the correct position
                    await self.hub.broadcast({"type": "power_state",
                                               "value": self._rig_power_on})

        elif action_id.startswith("func_"):
            func_name = action_id[len("func_"):].upper()
            value = bool(msg.get("value", True))
            if not self.rig.sim and hasattr(self.rig, "set_func"):
                await self._rig_set(ws, self.rig.set_func(func_name, value), func_name)
                await self.hub.broadcast({"type": "func_state", "id": action_id,
                                           "value": bool(self.rig.func_values.get(func_name))})

    async def _handle_rig_slider(self, msg: dict, ws, role: str):
        """
        {type:'rig_slider', id:'level_rfpower', value: float}
        -> RigCAT.set_level('RFPOWER', value)
        """
        slider_id = msg.get("id", "")
        if not slider_id.startswith("level_"):
            return
        # Radio lock: only the TRX holder (or admin) may control it
        can, why = self._can_control_radio(ws, role)
        if not can:
            await ws.send_json({"type": "toast", "msg": f"⛔ {why}", "level": "error"})
            return
        if not await self._dynamic_allowed(slider_id, role, "slider"):
            print(f"[features] rig_slider '{slider_id}' denied for role {role}")
            return

        param = slider_id[len("level_"):].upper()
        try:
            value = float(msg.get("value", 0))
        except (TypeError, ValueError):
            return

        if not self.rig.sim:
            try:
                if await self.rig.set_level(param, value) is False:
                    raise IOError(param)
            except Exception as e:
                print(f"[rig] set_level({param}) error: {e}")
                # FIX: this used to broadcast rig_slider_ack unconditionally
                # even when set_level failed (e.g. a CI-V transaction
                # collision under load — same contention family as the
                # "[civ] S-metr transact fail" case). Every OTHER client
                # (www, other phones) would then show the slider at the
                # new position even though the radio never actually moved
                # — looked like "the phone and www don't stay in sync"
                # when the real cause was a lost write, not a sync bug.
                # Tell only the sender it didn't take, and don't lie to
                # everyone else about the new value.
                await ws.send_json({"type": "toast",
                                     "msg": f"⚠ Nie udało się ustawić {param}", "level": "error"})
                if param in self.rig.level_values:
                    await ws.send_json({"type": "level_value", "id": slider_id,
                                         "value": self.rig.level_values[param]})
                return

        # Diagnostic — print exactly who
        # is about to receive the ack, so the next server log paste tells
        # us whether www's connection is even in the recipient set
        # (auth/subscription problem) or receives it but doesn't redraw
        # (a frontend problem) instead of guessing further.
        try:
            recipients = [
                self.online_users.get(c, {}).get("username", "?")
                for c in self.hub._clients
                if c is not ws and "control" in self.hub._subs.get(c, set())
            ]
            print(f"[rig] slider {slider_id}={value} ok -> rig_slider_ack to {recipients}")
        except Exception:
            pass

        await self.hub.broadcast({"type": "rig_slider_ack", "id": slider_id,
                                   "value": value})

    # ── HTTP handler (aiohttp) ─────────────────────────────────────────────────
    async def http_handler(self, request: web.Request) -> web.Response:
        method = request.method.upper()
        path   = request.path
        query  = dict(request.rel_url.query)

        # CORS preflight.
        # Origin is left as "*" deliberately. This is safe here because auth is
        # bearer-token in the Authorization header, NOT cookies — so a hostile
        # web page can't ride an existing session (no ambient credentials to
        # abuse). Tightening to a fixed origin would also break the Cloudflare
        # quick tunnel, whose domain (xxx.trycloudflare.com) is random per run.
        # If a named tunnel with a stable domain is ever used, restrict here.
        if method == "OPTIONS":
            return web.Response(status=204, headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET,POST,PUT,PATCH,DELETE,OPTIONS",
                "Access-Control-Allow-Headers": "Authorization,Content-Type",
            })

        # Auth
        user = None
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token_str = auth[7:].strip()
            user = self._check_pw_ver(jwt_verify(token_str))
            if not user:
                print(f"[auth] jwt_verify FAIL for token: {token_str[:20]}...", flush=True)
        if not user:
            qt = query.get("token", "")
            if qt: user = self._check_pw_ver(jwt_verify(qt))
        if not user and path.startswith("/api/") and path not in (
            "/api/auth/login", "/api/auth/reset", "/api/auth/reset-request",
            # Common endpoints scanned by bots (don't log the spam):
            "/api/login", "/api/register", "/api/admin", "/api/v1/login",
            "/api/user", "/api/users", "/api/config",
            # Polled periodically by the UI — after session expiry these
            # fire every second and flood the log
            "/api/status/perf",
        ):
            # Repeat suppression: log the same endpoint + IP once a minute.
            # The browser polls periodically, so after a token expires
            # without this the log grows by hundreds of identical lines.
            _k = f"{path}|{request.remote}"
            _now = time.time()
            _seen = getattr(self, "_auth_warn_seen", None)
            if _seen is None:
                _seen = self._auth_warn_seen = {}
            if _now - _seen.get(_k, 0) > 60:
                _seen[_k] = _now
                if len(_seen) > 200:      # don't let this grow unbounded
                    _seen.clear()
                print(f"[auth] NO user for {path} | ip={request.remote} "
                      f"| auth={auth[:30]!r}", flush=True)

        # Public pages — no auth required (before the API block)
        if path == "/perf":
            # Performance diagnostics page. The page itself is public (it's
            # just HTML+JS), but it fetches data from /api/status/perf which requires admin.
            html = """<!doctype html><html lang=pl><head><meta charset=utf-8>
<title>HAM RADIO CTRL — Wydajnosc</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
:root{--bg:#0d1117;--panel:#161b22;--border:#30363d;--text:#c9d1d9;
  --dim:#8b949e;--green:#b8c98f;--amber:#d29922;--red:#f85149;--mono:ui-monospace,Consolas,monospace}
*{box-sizing:border-box}
body{margin:0;padding:16px;background:var(--bg);color:var(--text);
  font-family:var(--mono);font-size:13px;line-height:1.5}
h1{font-size:16px;color:var(--green);margin:0 0 4px;letter-spacing:1px}
.sub{color:var(--dim);font-size:11px;margin-bottom:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:12px}
.card{background:var(--panel);border:1px solid var(--border);border-radius:6px;padding:12px}
.card h2{font-size:10px;color:var(--amber);letter-spacing:2px;margin:0 0 10px;
  padding-bottom:6px;border-bottom:1px solid var(--border);text-transform:uppercase}
.row{display:flex;justify-content:space-between;padding:3px 0;gap:8px}
.k{color:var(--dim)}
.v{color:var(--text);text-align:right;word-break:break-all}
.bar{height:6px;background:#21262d;border-radius:3px;overflow:hidden;margin-top:3px}
.bar>div{height:100%;background:var(--green);transition:width .3s}
.bar.warn>div{background:var(--amber)} .bar.crit>div{background:var(--red)}
.cores{display:grid;grid-template-columns:repeat(auto-fit,minmax(60px,1fr));gap:6px;margin-top:6px}
.core{background:#21262d;border-radius:3px;padding:4px;text-align:center;font-size:10px}
.tag{display:inline-block;background:rgba(184,201,143,.1);border:1px solid var(--border);
  border-radius:3px;padding:1px 6px;margin:2px 2px 0 0;font-size:10px;color:var(--dim)}
.err{color:var(--red)}
.ok{color:var(--green)} .off{color:var(--dim)}
button{background:transparent;border:1px solid var(--border);color:var(--green);
  padding:6px 14px;border-radius:4px;cursor:pointer;font-family:var(--mono);font-size:11px}
button:hover{border-color:var(--green)}
</style></head><body>
<h1>HAM RADIO CTRL — DIAGNOSTYKA WYDAJNOSCI</h1>
<div class=sub>Odswiezanie co 3s &bull; <span id=ts>—</span>
  &bull; <button onclick="load()">Odswiez teraz</button>
  &bull; <a href="/" style="color:var(--dim)">&#8592; panel</a></div>
<div id=out class=grid><div class=card>Ladowanie...</div></div>
<script>
const $=(s)=>document.querySelector(s);
function bar(pct){const c=pct>85?'crit':pct>60?'warn':'';
  return `<div class="bar ${c}"><div style="width:${Math.min(100,pct||0)}%"></div></div>`;}
function row(k,v){return `<div class=row><span class=k>${k}</span><span class=v>${v}</span></div>`;}
function card(title,body){return `<div class=card><h2>${title}</h2>${body}</div>`;}
function yn(b){return b?'<span class=ok>TAK</span>':'<span class=off>nie</span>';}

async function load(){
  const tok = localStorage.getItem('token')||sessionStorage.getItem('ham_token')||'';
  try{
    const r = await fetch('/api/status/perf',{headers:tok?{'Authorization':'Bearer '+tok}:{}});
    if(r.status===403){$('#out').innerHTML=card('BRAK DOSTEPU',
      '<div class=err>Zaloguj sie jako admin i odswiez.</div>');return;}
    if(!r.ok){$('#out').innerHTML=card('BLAD','<div class=err>HTTP '+r.status+'</div>');return;}
    const d = await r.json();
    render(d);
    $('#ts').textContent = new Date().toLocaleTimeString();
  }catch(e){$('#out').innerHTML=card('BLAD','<div class=err>'+e.message+'</div>');}
}

function render(d){
  let h='';
  // CPU
  const c=d.cpu||{};
  if(c.error){h+=card('CPU','<div class=err>'+c.error+'</div>');}
  else{
    let cores='';
    (c.per_core_percent||[]).forEach((p,i)=>{
      cores+=`<div class=core>#${i}<br><b>${p.toFixed(0)}%</b>${bar(p)}</div>`;});
    h+=card('CPU',
      row('Rdzenie fiz. / log.',`${c.cores_physical||'?'} / ${c.cores_logical||'?'}`)+
      row('System',`${(c.system_percent||0).toFixed(1)}%`)+bar(c.system_percent)+
      row('Proces Python',`${(c.python_process_percent||0).toFixed(1)}%`)+bar(c.python_process_percent)+
      row('Watki Pythona',c.python_threads||'?')+
      `<div class=cores>${cores}</div>`);
  }
  // RAM
  const m=d.memory||{};
  if(m.system_percent!=null){
    h+=card('PAMIEC',
      row('System',`${m.system_percent.toFixed(1)}% z ${m.system_total_mb} MB`)+bar(m.system_percent)+
      row('Python (RSS)',`${m.python_rss_mb} MB`));
  }
  // Rust
  const ru=d.rust_audio_process||{};
  h+=card('RUST AUDIO (dekodowanie FT8)',
    ru.pid?row('PID',ru.pid)+row('CPU',`${(ru.cpu_percent||0).toFixed(1)}%`)+
      bar(ru.cpu_percent)+row('RAM',`${ru.rss_mb} MB`)
    :'<div class=off>Proces ham_audio.exe nie wykryty</div>');
  // Event loop
  const el=d.event_loop||{};
  if(el.error){h+=card('EVENT LOOP','<div class=err>'+el.error+'</div>');}
  else{
    h+=card('EVENT LOOP (asyncio)',
      row('Implementacja',el.impl||'?')+
      row('JSON',el.backend||'?')+
      row('Aktywne taski',el.active_tasks||0)+
      '<div style="margin-top:6px">'+(el.task_names||[]).map(n=>`<span class=tag>${n}</span>`).join('')+'</div>');
  }
  // Watki
  const t=d.threads||{};
  if(t.count!=null){
    h+=card('WATKI ('+t.count+')',
      '<div>'+(t.names||[]).map(n=>`<span class=tag>${n}</span>`).join('')+'</div>');
  }
  // WS
  const w=d.websocket||{};
  if(w.clients!=null){
    let ch='';
    Object.entries(w.channel_subscribers||{}).forEach(([k,v])=>{ch+=row(k,v);});
    h+=card('WEBSOCKET',
      row('Polaczeni klienci',w.clients)+row('Zalogowani userzy',w.online_users)+
      (ch?'<div style="margin-top:6px;border-top:1px solid var(--border);padding-top:6px">'+ch+'</div>':''));
  }
  // Workload
  const wl=d.workload||{};
  h+=card('OBCIAZENIE (co dziala)',
    row('FT8/FT4 RX',yn(wl.ft8_rx_enabled)+(wl.ft8_decode_mode?' ('+wl.ft8_decode_mode+')':''))+
    row('Audio RX',yn(wl.audio_rx_active))+
    row('Rust audio',yn(wl.rust_audio_connected))+
    row('Radio w SIM',wl.rig_sim?'<span class=err>TAK</span>':'<span class=ok>nie (realne)</span>')+
    row('PTT',yn(wl.ptt))+
    row('CQ w petli',yn(wl.cq_calling))+
    row('Radio zablokowane',yn(wl.radio_lock_held))+
    row('Klienci COM Bridge',wl.com_bridge_clients||0)+
    row('Rotatory',wl.rotators||0)+
    row('Przekazniki',yn(wl.relay_connected)));
  // Uptime
  const up=d.uptime_s||0;
  const hh=Math.floor(up/3600),mm=Math.floor((up%3600)/60);
  h+=card('SERWER',
    row('Uptime',`${hh}h ${mm}m`)+row('Python',d.python||'?')+row('Platforma',d.platform||'?'));
  document.getElementById('out').innerHTML=h;
}
load(); setInterval(load,3000);
</script></body></html>"""
            return web.Response(text=html, content_type="text/html",
                                headers={"Access-Control-Allow-Origin": "*"})

        if path == "/wsjtx-setup":
            html = """<!DOCTYPE html>
<html><head><meta charset=UTF-8><title>WSJT-X Setup</title>
<style>
body{background:#0d0f0e;color:#d0e8d0;font-family:monospace;padding:30px;max-width:700px;margin:0 auto}
h1{color:#4ecb6a;letter-spacing:2px}
.step{background:#111811;border:1px solid #2a4a2a;border-radius:6px;padding:16px;margin:12px 0}
.num{color:#4ecb6a;font-size:20px;font-weight:bold;margin-right:10px}
code{background:#0a120a;border:1px solid #1e3a1e;padding:4px 10px;border-radius:4px;color:#4ecb6a;display:inline-block}
.btn{display:inline-block;background:rgba(76,219,106,0.15);border:1px solid #4ecb6a;
     color:#4ecb6a;padding:12px 24px;border-radius:6px;text-decoration:none;
     font-size:14px;letter-spacing:1px;margin:8px 0}
.note{color:#f0b429;font-size:12px;margin-top:6px;display:block}
a.back{color:#557755;font-size:12px;text-decoration:none}
</style></head><body>
<h1>WSJT-X &#8212; Konfiguracja zdalna</h1>
<p>Polacz WSJT-X na swoim komputerze z radiem na serwerze. Wymagany VB-Audio Cable.</p>

<div class=step>
<span class=num>1</span><b>Pobierz adapter WSJT-X</b><br><br>
<a class=btn href="/download/wsjtx">&#11015; Pobierz wsjtx_local.exe</a>
<span class=note>Nie wymaga instalacji. Dwuklik wystarczy. Rozmiar ok. 15MB.</span>
</div>

<div class=step>
<span class=num>2</span><b>Uruchom wsjtx_local.exe</b><br><br>
Dwukliknij plik. Wpisz gdy zapyta:<br><br>
&bull; Adres serwera: <code>https://your-server.example.com</code> (juz wypelniony)<br>
&bull; Login i haslo do panelu www<br><br>
<span class=note>Dane sa zapamietywane &#8212; nastepnym razem bez pytania.</span>
</div>

<div class=step>
<span class=num>3</span><b>WSJT-X &#8594; Settings &#8594; Radio</b><br><br>
Rig: <code>Hamlib NET rigctl</code><br>
Network server host: <code>localhost</code> &nbsp; Port: <code>4532</code><br>
PTT Method: <code>CAT</code><br><br>
Kliknij <b>Test CAT</b> &#8212; powinno dzialac.
</div>

<div class=step>
<span class=num>4</span><b>Audio przez VB-Audio Cable</b><br><br>
Panel www &#8594; <b>&#128266; Wlacz audio RX</b> (slyszysz radio w przegladarce)<br><br>
Windows &#8594; Dzwiek &#8594; Nagrywanie &#8594; (glosniki przegladarki) &#8594;<br>
Wlasciwosci &#8594; Nasluchiwanie &#8594; CABLE Input<br><br>
WSJT-X Audio Input: <code>CABLE Output</code><br><br>
Panel www &#8594; <b>&#127908; TX mikrofon</b> przed nadawaniem FT8
</div>

<br><a class=back href="/">&#8592; Wróc do panelu</a>
</body></html>"""
            return web.Response(text=html, content_type="text/html",
                                headers={"Access-Control-Allow-Origin": "*"})

        if path == "/download/com-bridge":
            # Download the HAM-RADIO-CTRL.exe client (COM Bridge for CW Skimmer/HRD).
            #
            # NOTE: no login required! Clicking an <a href> in the browser
            # does NOT send an Authorization header (JWT), so requiring
            # auth blocked the download (401). The EXE contains no
            # secrets - it's a public file to download, so auth is unnecessary.
            import pathlib as _pl
            import os as _os

            # 'downloads' directory searched in order:
            # 1. HAM_DOWNLOADS_DIR env var (override for other PCs)
            # 2. downloads/ next to webapp.py (standard C:\...\ham\downloads)
            # 3. downloads/ relative to the working directory (fallback)
            _dirs = []
            _env = _os.environ.get("HAM_DOWNLOADS_DIR")
            if _env:
                _dirs.append(_pl.Path(_env))
            _script_dir = _pl.Path(__file__).resolve().parent
            # In the packaged EXE the COM bridge lives in BUNDLE (_MEIPASS), not next to __file__
            try:
                from config import BUNDLE as _BUNDLE, DATA as _DATA_DIR
                _dirs.append(_BUNDLE)                       # packaged in the EXE
                _dirs.append(_BUNDLE / "bridge")           # subfolder in the bundle
                _dirs.append(_DATA_DIR)                    # next to the EXE / APPDATA
                _dirs.append(_DATA_DIR / "downloads")
            except Exception:
                pass
            _dirs.append(_script_dir / "downloads")
            _dirs.append(_pl.Path("downloads"))          # relative fallback
            _dirs.append(_script_dir / "bridge_client" / "dist")  # fresh build

            # NAME COLLISION: the product's own server is ALSO called
            # HAM-RADIO-CTRL.exe. The COM bridge is packaged as
            # HAM-RADIO-CTRL-bridge.exe (a different name), so this
            # endpoint doesn't accidentally serve the server itself. Look
            # for the -bridge version first, then (for dev) the original
            # name in places where there's NO server (downloads, bridge_client/dist).
            _bridge_names = ["HAM-RADIO-CTRL-bridge.exe"]
            # In dev mode (not packaged) the bridge may have the original
            # name in downloads/ or bridge_client/dist - no server-EXE there.
            _dev_dirs = [_script_dir / "downloads", _pl.Path("downloads"),
                         _script_dir / "bridge_client" / "dist"]

            _checked = []
            # 1. Look for HAM-RADIO-CTRL-bridge.exe everywhere (product)
            for _d in _dirs:
                for _name in _bridge_names:
                    _f = _d / _name
                    _checked.append(str(_f))
                    if _f.exists():
                        print(f"[download] serving COM bridge: {_f} ({_f.stat().st_size:,} B)", flush=True)
                        return web.Response(
                            body=_f.read_bytes(),
                            content_type="application/octet-stream",
                            headers={
                                "Content-Disposition": "attachment; filename=HAM-RADIO-CTRL.exe",
                                "Access-Control-Allow-Origin": "*",
                            }
                        )
            # 2. Dev fallback: original name, but ONLY in directories without a server
            for _d in _dev_dirs:
                _f = _d / "HAM-RADIO-CTRL.exe"
                _checked.append(str(_f))
                if _f.exists():
                    print(f"[download] serving COM bridge (dev): {_f} ({_f.stat().st_size:,} B)", flush=True)
                    return web.Response(
                        body=_f.read_bytes(),
                        content_type="application/octet-stream",
                        headers={
                            "Content-Disposition": "attachment; filename=HAM-RADIO-CTRL.exe",
                            "Access-Control-Allow-Origin": "*",
                        }
                    )
            print(f"[download] COM bridge not found. Checked:", flush=True)
            for _c in _checked:
                print(f"[download]   - {_c}", flush=True)
            # The checked paths go to the server log above only - the page
            # is public and must not reveal the server's folder layout.
            return web.Response(
                text="<h2>Most COM (HAM-RADIO-CTRL-bridge.exe) nie znaleziony</h2>"
                     "<p>Administrator: lista sprawdzonych folderow jest w logu serwera ([download]).</p>",
                content_type="text/html", status=404
            )

        if path == "/download/wsjtx":
            import pathlib as _pl
            for _name in ["wsjtx_local.exe", "dist/wsjtx_local.exe"]:
                _f = _pl.Path(_name)
                if _f.exists():
                    _data = _f.read_bytes()
                    return web.Response(
                        body=_data,
                        content_type="application/octet-stream",
                        headers={
                            "Content-Disposition": "attachment; filename=wsjtx_local.exe",
                            "Access-Control-Allow-Origin": "*",
                        }
                    )
            return web.Response(
                text="<h2>wsjtx_local.exe nie znaleziony — uruchom build_exe.bat na serwerze</h2>",
                content_type="text/html", status=404
            )

        # API
        if path.startswith("/api/"):
            body = {}
            if method in ("POST", "PUT", "PATCH"):
                ct = request.headers.get("Content-Type", "")
                if "octet-stream" in ct:
                    body = await request.read()  # raw bytes
                else:
                    try:
                        body = await request.json()
                    except:
                        pass
            # For DELETE with path params, rebuild query dict as list-of-values style
            q = {k: [v] for k, v in query.items()}
            # Client IP for rate limiting. Behind a reverse proxy / tunnel
            # the real address is in X-Forwarded-For (first entry = original client).
            # Trust the header ONLY when the connection itself comes from
            # this machine (a local tunnel such as cloudflared) - a client
            # connecting directly (DuckDNS / port forward) could otherwise
            # send a fake X-Forwarded-For on every attempt and dodge the
            # per-IP login lockout.
            _xff = request.headers.get("X-Forwarded-For", "")
            _remote = request.remote or ""
            _client_ip = (_xff.split(",")[0].strip()
                          if _xff and _remote in ("127.0.0.1", "::1")
                          else _remote)
            status, result = await self.api(method, path, body, user, q, _client_ip)
            # Special type — binary response (e.g. an ONNX model)
            if status == "binary":
                return web.Response(
                    body=result,
                    content_type="application/octet-stream",
                    headers={
                        "Access-Control-Allow-Origin": "*",
                        "Cache-Control": "public, max-age=86400",
                    },
                )
            # Special type — file export (ADIF/CSV/EDI) with a download header
            if status == "export":
                return web.Response(
                    body=result["body"],
                    content_type=result["content_type"],
                    headers={
                        "Access-Control-Allow-Origin": "*",
                        "Content-Disposition":
                            f'attachment; filename="{result["filename"]}"',
                    },
                )
            return web.Response(
                status=status,
                body=_fast_json_bytes(result) if _JSON_BACKEND == "orjson"
                     else json.dumps(result, ensure_ascii=False).encode('utf-8'),
                content_type="application/json",
                headers={"Access-Control-Allow-Origin": "*"},
            )

        # Static files
        _set_ui_cookie = None
        if path in ("/", ""):
            # Same URL for phone and desktop: detect on the server (UA
            # sniff) instead of making people know about a separate
            # /mobile.html link. ?ui=mobile / ?ui=desktop overrides the
            # detection and is remembered in a cookie (for tablets/foldables
            # the UA heuristic gets wrong, or anyone who just prefers the
            # other layout) - re-picking is one query param away, no
            # settings page needed.
            ui_override = query.get("ui")
            if ui_override in ("mobile", "desktop"):
                _set_ui_cookie = ui_override
                ui_pref = ui_override
            else:
                ui_pref = request.cookies.get("ui_pref", "")
            # FIX (found reviewing an independent fork, 2026-10-16): the
            # ui_pref COOKIE alone used to decide everything once set, so a
            # desktop browser that once visited "?ui=mobile" (e.g. for
            # testing) got stuck on the mobile layout for the cookie's
            # whole 1-year lifetime, even on a plain later visit with no
            # query param at all - the only way back was another explicit
            # "?ui=desktop". Now a desktop User-Agent always gets desktop
            # UNLESS the query explicitly says ?ui=mobile THIS request; the
            # cookie still matters (correctly) for the opposite case - a
            # phone whose owner explicitly asked for the desktop layout.
            ua_is_mobile = bool(_MOBILE_UA_RE.search(request.headers.get("User-Agent", "")))
            if ui_override == "mobile":
                is_mobile = True
            elif ui_override == "desktop":
                is_mobile = False
            elif ua_is_mobile:
                is_mobile = (ui_pref != "desktop")
            else:
                is_mobile = False
            path = "/mobile.html" if is_mobile else "/index.html"
        elif path == "/login":
            path = "/login.html"

        fpath = (PUBLIC / path.lstrip("/")).resolve()
        try:
            fpath.relative_to(PUBLIC.resolve())
        except ValueError:
            fpath = PUBLIC / "index.html"
        if path == "/js/cty_data.js":
            fpath = self._cty.path           # the shipped or the downloaded list

        if fpath.is_file():
            ext  = fpath.suffix.lower()
            mime = MIME.get(ext, "application/octet-stream")
            mime_clean = mime.split(";")[0].strip()
            key = str(fpath)

            # Check the cache — if the file hasn't changed on disk, use the in-RAM copy
            entry = _STATIC_CACHE.get(key)
            if entry:
                cached_mtime, raw, gz, cached_mime, etag = entry
                try:
                    cur_mtime = fpath.stat().st_mtime
                    if cur_mtime != cached_mtime:
                        # File changed — invalidate and reload
                        entry = None
                except OSError:
                    entry = None
            if not entry:
                entry = _cache_static_file(fpath, mime)
                _STATIC_CACHE[key] = entry
                _, raw, gz, _, etag = entry

            # HTML (index.html/login.html) MUST NOT get a long max-age —
            # this document is EXACTLY what decides which version of JS/CSS
            # loads (via ?v=... in <script src>). With max-age=3600 for
            # .html, the browser could serve the OLD index.html (pointing
            # at OLD ?v= of the JS files) from its own cache for a whole
            # hour, EVEN after a "hard" refresh if the HTTP cache didn't
            # happen to get reset — a live case: the user had fixed code on
            # the server/in the EXE (verified directly from the archive),
            # yet still saw the old behavior in the browser. Short-lived
            # assets (.js/.css) with ?v= are safely cached long-term (a new
            # version = a new URL), but the .html itself must always be revalidated.
            _cc = "no-cache" if ext in (".html", ".htm") else "public, max-age=3600, must-revalidate"

            # If-None-Match — HTTP 304 (client cache hit)
            client_etag = request.headers.get("If-None-Match", "")
            if client_etag == etag:
                _headers304 = {"ETag": etag, "Cache-Control": _cc}
                if _set_ui_cookie:
                    _headers304["Set-Cookie"] = f"ui_pref={_set_ui_cookie}; Path=/; Max-Age=31536000; SameSite=Lax; HttpOnly"
                return web.Response(status=304, headers=_headers304)

            # Choose the body: gzip if the client accepts it and we have a pre-compressed one
            accept_enc = request.headers.get("Accept-Encoding", "")
            body = raw
            headers = {
                "ETag": etag,
                "Cache-Control": _cc,
                "Vary": "Accept-Encoding",
            }
            if gz is not None and "gzip" in accept_enc.lower():
                body = gz
                headers["Content-Encoding"] = "gzip"
            if _set_ui_cookie:
                # HttpOnly: this cookie is server-read-only (chooses
                # index.html vs mobile.html), no frontend JS ever reads
                # document.cookie for it - safe to lock down even though
                # it holds no sensitive value, no reason to leave it
                # readable to any injected script. NOT marking it Secure:
                # the server also serves plain HTTP on BIND_HOST:PORT for
                # LAN access without a trusted cert (see server.py) -
                # Secure would silently stop the browser from storing/
                # sending this cookie there, breaking the mobile/desktop
                # UI choice for anyone using that URL.
                headers["Set-Cookie"] = f"ui_pref={_set_ui_cookie}; Path=/; Max-Age=31536000; SameSite=Lax; HttpOnly"

            return web.Response(
                body=body,
                content_type=mime_clean,
                headers=headers,
            )
        else:
            # DIAGNOSTIC. login.html has its CSS inline and needs no other
            # file - index.html/mobile.html depend on public/css/style.css
            # and public/js/*.js loading correctly, which is consistent with
            # "only the main app is affected". The app is a PyInstaller
            # ONEFILE build (see hamctrl.spec, runtime_tmpdir=None) and
            # PUBLIC resolves under sys._MEIPASS, i.e. a fresh
            # %TEMP%\_MEIxxxxxx\public each run (config.py) - if that folder
            # or a file in it ever goes missing while the server keeps
            # running (e.g. a Temp-folder cleanup sweeping files whose mtime
            # is frozen at extraction time - Windows Storage Sense's default
            # "temporary files unused for N days" policy is a candidate),
            # THIS branch fires for every request for a missing .css/.js
            # file. Logged so the next occurrence is visible right in the
            # app's own console window (console=True in hamctrl.spec)
            # without needing separately-saved logs.
            print(f"[static] MISSING FILE: {path} (resolved: {fpath}) - "
                  f"expected under PUBLIC={PUBLIC}", flush=True)
            # A real static-asset request (has a file extension) must never
            # be masked as index.html's HTML: a browser's strict MIME-type
            # checking silently refuses to apply a stylesheet or run a
            # script that comes back as text/html, which is exactly how one
            # vanished file turns into a fully white, unstyled page with no
            # visible error anywhere. Only fall back to index.html for a
            # genuine client-side route (no extension) - the frontend has no
            # such routes today, but this keeps a deep-link refresh working
            # if that ever changes.
            if "." in fpath.name:
                return web.Response(status=404, text="Not Found")
            idx = PUBLIC / "index.html"
            if idx.is_file():
                return web.Response(body=idx.read_bytes(), content_type="text/html")
            return web.Response(status=404, text="Not Found")

















