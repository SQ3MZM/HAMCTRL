"""Safety tests: a transmission must never outlive its operator, TUNE must
send the right tone, and RX audio must come back after the sound card does.
The real methods run against fake hardware - nothing is transmitted.

Run: PYTHONIOENCODING=utf-8 python tests/test_tx_safety.py   (about 20 s)
"""
import _root
import asyncio, sys, threading, time, types
import numpy as np
from unittest.mock import AsyncMock, MagicMock
import webapp, audio_stream, civ, rigcat
A = webapp.App
fails = 0
def check(name, ok, info=""):
    global fails
    fails += not ok
    print(("OK  " if ok else "FAIL"), name, info)

class Hub:
    def __init__(s): s.m = []
    async def broadcast(s, m, **k): s.m.append(m)
    def has(s, txt): return any(txt in str(x.get("msg", "")) for x in s.m)
class Rig:
    sim = False; ptt = False; ptt_keyed = False; ptt_off_pending = False
    def __init__(s): s.log = []; s.dead = False
    async def set_ptt(s, on):
        s.log.append(on)
        if s.dead:
            s.ptt = False; s.ptt_off_pending = s.ptt_keyed or on; return
        s.ptt = s.ptt_keyed = on; s.ptt_off_pending = False
class Eng:
    active = False; state = "IDLE"; partner_call = "X"
    def is_active(s): return s.active
    def abort_qso(s): s.active = False
class Stream:
    def __init__(s): s.d = b""
    def write(s, p, **k): s.d += p; time.sleep(len(p) / 96000)
    def stop_stream(s): pass
    def close(s): pass

def app():
    f = types.SimpleNamespace(_auto_skip=set(), _auto_band=None, _fake_split_state=None,
        hub=Hub(), rig=Rig(), _qso_engine=Eng(), rust_audio=None, cfg={"audio": {}},
        _cq_calling=False, _cq_call_de="SP0TEST", _cq_report="JO72", _cq_task=None,
        _ft8_rx_enabled=False, _ft8_rx_owner_uid=None, _ft8_decode_mode="FT8",
        _ft8_tx_abort=False, _ft8_tx_lock=asyncio.Lock(), _autoqso_uid=None, _autoqso_tx_seq=0,
        online_users={}, radio_lock={"user_id": "u1", "callsign": "SP0TEST", "username": "x"},
        _audit=types.SimpleNamespace(add=lambda *a: None), _radio_lock_state=lambda: {"type": "x"},
        _online_users_state=lambda: [], _tx_watchdog_task=None, _tune_active=False, _tune_stop=False,
        _tune_ws=None, _tune_ws_gone=None, _ptt_owner=None, _cw_uid=None, _cw_until=0, _ptt_off_tries=0, _ptt_off_next=0,
        _ptt_alarm_t=0, _ptt_alarms=0, _vk_abort=False, alerts=[], _PTT_GONE_S=0.6, _PTT_KEEP_S=1.0)
    async def alert(kind, text, force=False): f.alerts.append(kind)
    f._admin_alert = alert
    for m in ("_release_radio", "_stop_wsjtx_auto", "_stop_cq_calling", "_stop_unattended_tx", "_start_tune",
              "_tx_guard_tick", "_ptt_keep", "_drop_ptt", "_ptt_off_retry", "_release_after_disconnect_grace"):
        setattr(f, m, types.MethodType(getattr(A, m), f))
    return f

async def guard(f, secs):
    t = time.monotonic()
    while time.monotonic() - t < secs:
        await f._tx_guard_tick(); await asyncio.sleep(0.05)

async def t_cq():
    for label, holder in (("operator with the radio", "u1"), ("admin without the radio", None)):
        f = app(); f.radio_lock["user_id"] = holder; f._autoqso_uid = "u1"; f._cq_calling = True
        n = [0]
        async def tx(*a): n[0] += 1; await asyncio.sleep(0.1)
        f._ft8_tx_sequence = tx
        f._cq_task = asyncio.create_task(A._cq_calling_loop(f))
        await f._release_after_disconnect_grace("u1", grace_s=0.5)
        await asyncio.sleep(0.3); before = n[0]; await asyncio.sleep(1.5)
        check(f"CQ stops when the operator is gone: {label}", before > 0 and n[0] == before and not f._cq_calling)
    f = app(); f._autoqso_uid = "u1"; f._cq_calling = True; f.online_users["w2"] = {"user_id": "u1"}
    await f._release_after_disconnect_grace("u1", grace_s=0.1)
    check("CQ goes on after a short blip (operator is back)", f._cq_calling and f.radio_lock["user_id"] == "u1")
    f = app(); f._autoqso_uid = "u2"; f._cq_calling = True
    f._release_radio("x"); await asyncio.sleep(0.05)
    check("another operator's CQ is not touched", f._cq_calling)

async def t_ptt():
    def talk(f, keep=None):
        f.online_users["w1"] = {"user_id": "u1"}; f.rig.ptt = f.rig.ptt_keyed = True
        f._ptt_owner = {"ws": "w1", "uid": "u1", "keep": keep, "gone": None}
    f = app(); talk(f); await guard(f, 1.0)
    check("PTT stays on while connected (old page, no keep-alive)", f.rig.ptt)
    del f.online_users["w1"]; await guard(f, 0.3); on = f.rig.ptt; await guard(f, 0.6)
    check("PTT drops after the connection closes", on and not f.rig.ptt and f.hub.has("PTT wyłączone"))
    f = app(); talk(f); del f.online_users["w1"]; await guard(f, 0.3)
    f.online_users["w2"] = {"user_id": "u1"}; back = f._ptt_keep("u1", "w2"); await guard(f, 0.8)
    check("reconnect while holding PTT: no break", back and f.rig.ptt)
    await guard(f, 0.5)
    check("page frozen (no keep-alive): PTT drops", not f.rig.ptt)
    n = len(f.rig.log)
    check("keep-alive never keys the radio", not f._ptt_keep("u1", "w2") and not f.rig.ptt and len(f.rig.log) == n)
    f = app(); talk(f)
    check("somebody else can't keep it on", not f._ptt_keep("u9", "w9") and f._ptt_owner["ws"] == "w1")

async def t_off():
    f = app(); f.rig.ptt_keyed = True; f.rig.dead = True; await f.rig.set_ptt(False)
    await guard(f, 1.3)
    check("no PTT OFF confirmation: retries + alarm", f.rig.log.count(False) >= 3 and f.hub.has("UWAGA") and f.alerts == ["ptt"])
    f.rig.dead = False; await guard(f, 1.2); n = len(f.rig.log); await guard(f, 1.2)
    check("confirmed at last: stops retrying", not f.rig.ptt_off_pending and len(f.rig.log) == n and f.hub.has("potwierdziło"))
    f = app(); f.rig.dead = True; f.rig.ptt_off_pending = True; f.rig.ptt_keyed = False; await guard(f, 1.3)
    check("radio switched off (PTT ON never confirmed): no alarm", not f.hub.has("UWAGA"))
    # the real Icom driver
    c = civ.CivRig.__new__(civ.CivRig)
    c.sim = False; c._ser = object(); c.ptt = c.ptt_keyed = c.ptt_off_pending = False; c.log = lambda *a: None
    c._txlock = threading.Lock(); c._telemetry_lock = threading.Lock(); c._telemetry_pending = {}; c._resp_matched_cmd = 0xFB; c.bw = 2400
    ack = [True]; c._transact_locked = lambda *a, **k: b"" if ack[0] else None
    await c.set_ptt(True); a = (c.ptt, c.ptt_keyed); ack[0] = False; await c.set_ptt(False)
    b = (c.ptt, c.ptt_off_pending); ack[0] = True; await c.set_ptt(False)
    check("Icom driver tracks the confirmation", a == (True, True) and b == (False, True) and not c.ptt_off_pending)
    # command 06 leaves DATA off on the radio: it must follow every time
    c.profile = {}; c.mode_rev = {"USB": 1}; c.data_mode = True; c.filter_num = 1; c.bcast = lambda *a: None; c._resp_matched_cmd = 0xFB; sent = []
    c._transact_locked = lambda b, *a, **k: sent.append(b.hex()) or b""
    await c.set_mode("USB-D"); a = list(sent); sent.clear(); await c.set_mode("USB"); await c.set_mode("USB")
    check("USB-D: DATA on sent also when it seems on already", a == ["060101", "1a060101"] and sent == ["060101", "1a060000", "060101"], (a, sent))
    r = rigcat.RigCAT.__new__(rigcat.RigCAT); r.sim = False; r.ptt = r.ptt_keyed = r.ptt_off_pending = False
    async def ok(*a): return ""
    async def bad(*a): raise IOError("x")
    r._cmd = ok; await r.set_ptt(True); r._cmd = bad
    try: await r.set_ptt(False)
    except IOError: pass
    check("Hamlib driver tracks the confirmation", r.ptt_off_pending and not r.ptt)

async def t_tune():
    for opened in (False, True):
        f = app(); a = f.audio = audio_stream.AudioStream(); a.cfg = {"txVolume": 4.0}; st = Stream()
        def open_tx(device=None):
            a._tx_stream = st; a.tx_active = True
            threading.Thread(target=a._webrtc_playback_loop, daemon=True).start(); return True
        a.start_tx = open_tx
        if opened: open_tx()
        t = time.monotonic(); await f._start_tune(2.0, 1500.0, None); el = time.monotonic() - t
        x = np.frombuffer(st.d, "<i2").astype(float); hz = np.argmax(abs(np.fft.rfft(x))) * 48000 / max(1, len(x))
        check(f"TUNE 1500 Hz, card already open={opened}", abs(hz - 1500) < 3 and abs(len(x) / 48000 - 2) < 0.1
              and abs(x.max() / 32767 - 0.48) < 0.01 and f.rig.log == [True, False] and a.tx_active == opened,
              f"{hz:.0f} Hz, {len(x)/48000:.2f} s, level {x.max()/32767:.2f}, {el:.1f} s")
        a.tx_active = False
    f = app(); f.audio = a; st.d = b""
    task = asyncio.create_task(f._start_tune(30.0, 1500.0, "w1")); await asyncio.sleep(0.5)
    locked = f._ft8_tx_lock.locked(); await guard(f, 1.0)
    await asyncio.wait_for(task, 1)
    check("TUNE stops when its operator disconnects, FT8 can't start on top", locked and f.rig.log[-1] is False and not f._tune_active)
    f = app(); f.audio = a; task = asyncio.create_task(f._start_tune(30.0)); await asyncio.sleep(0.5)
    f._tune_stop = True; t = time.monotonic(); await task
    check("STOP/HALT ends TUNE at once", time.monotonic() - t < 0.2)
    f = app(); f.rig.ptt = True; await f._start_tune(5.0)
    check("TUNE refused while transmitting", f.rig.log == [] and f.hub.has("trwa nadawanie"))

def t_rx():
    state = {"gone": False, "opens": 0, "names": []}
    class RxS(Stream):
        def read(s, n, **k):
            time.sleep(0.01)
            if state["gone"]: raise OSError("device gone")
            return b"\0" * n * 2
    class PA:
        def __init__(s): s.devs = ["Room microphone"] + ([] if state["gone"] else ["USB CODEC"])
        def get_device_count(s): return len(s.devs)
        def get_device_info_by_index(s, i): return {"name": s.devs[i], "index": i, "maxInputChannels": 1, "defaultSampleRate": 48000}
        def get_default_input_device_info(s): return {"index": 0}
        def is_format_supported(s, *a, **k): return True
        def open(s, **k):
            if state["gone"] and s.devs[k["input_device_index"]] == "USB CODEC": raise OSError("no device")
            state["names"].append(s.devs[k["input_device_index"]]); return RxS()
        def terminate(s): pass
    audio_stream.pyaudio.PyAudio = PA
    a = audio_stream.AudioStream(); a._RX_RETRY_S = 0.3
    a.start_rx("USB CODEC"); time.sleep(0.3); state["gone"] = True; time.sleep(2.0)
    check("card gone: RX off, still wanted, never opens another microphone",
          not a.rx_active and a.rx_wanted and set(state["names"]) == {"USB CODEC"})
    state["gone"] = False; time.sleep(1.0); n = a.rx_frames; time.sleep(0.3)
    readers = sum(t.name == "audio-rx" for t in threading.enumerate())
    check("card back: RX runs again", a.rx_active and a.rx_frames > n and readers == 1, f"readers={readers}")
    a.stop_rx(); time.sleep(0.8)
    check("stopped on purpose: stays stopped", not a.rx_active)

async def t_level():
    """Automatic digital TX level on a pretended radio."""
    saved = webapp.save_json; webapp.save_json = lambda *a: None
    def make(knee, meter=True, swr=1.2):
        f = app(); f.rig.freq, f.rig.mode, f.rig.alc, f.rig.alc_n, f.rig.swr, f.rig.swr_n = 14084000, "USB-D", 0.0, 0, swr, 0
        f._digi = types.SimpleNamespace(data_ok=lambda: f.rig.mode == "USB-D"); f._level_try = None
        f.cfg["audio"] = {"txVolume": 4.0}; f._get_band_for_freq = lambda hz: "20m" if 14e6 <= hz < 14.35e6 else "40m"
        f._SWR_TRIP = A._SWR_TRIP; f.trips = []
        async def trip(s): f.trips.append(s); f._tune_stop = True
        f._swr_trip = trip
        for m in ("_digi_level", "_find_level", "_swr_guard_tick"): setattr(f, m, types.MethodType(getattr(A, m), f))
        a = f.audio = audio_stream.AudioStream(); a.cfg = f.cfg["audio"]; a.bulk_level = f._digi_level; st = f.st = Stream()
        def open_tx(device=None):
            a._tx_stream = st; a.tx_active = True
            threading.Thread(target=a._webrtc_playback_loop, daemon=True).start(); return True
        a.start_tx = open_tx
        async def radio():                    # ALC follows what really reached the sound card
            while True:
                await asyncio.sleep(0.12)
                x = np.frombuffer(st.d[-3840:], "<i2")
                if f.rig.ptt and len(x):
                    lvl = np.abs(x.astype(float)).max() / 32767 / 0.12
                    if meter: f.rig.alc = max(0.0, (lvl / knee - 1) * 100); f.rig.alc_n += 1
                    f.rig.swr_n += 1; await f._swr_guard_tick()
        f.task = asyncio.create_task(radio()); return f
    async def cond(f, secs=20): 
        await asyncio.wait_for(f._find_level("w1"), secs); f.task.cancel(); return f.cfg["audio"].get("txVolumeBand")
    f, g, h, k, m = make(2.5), make(50), make(2.5, meter=False), make(2.5, swr=5.0), make(2.5)
    for x in (f, g, h, k, m): x.online_users["w1"] = {"user_id": "u1"}
    async def halt(): await asyncio.sleep(1.5); m._tune_stop = True
    r = await asyncio.gather(cond(f), cond(g), cond(h), cond(k), cond(m), halt())
    v = (r[0] or {}).get("20m", 0)
    check("level found just under the ALC, remembered for the band", 2.5 / 1.13 < v <= 2.5 * 1.05 and f.hub.has("zapamiętany"), v)
    env = np.abs(np.frombuffer(f.st.d, "<i2").astype(float)) / 32767 / 0.12
    check("tone starts quiet and never far above", env[4800:24000].max() < 0.6 and env.max() < 2.5 * 1.3, (env[4800:24000].max(), env.max()))
    check("used on that band only", f._digi_level() == v and (setattr(f.rig, "freq", 7074000) or f._digi_level()) == 4.0)
    check("ALC never moves: nothing saved, advice given", r[1] is None and g.hub.has("ALC nie drgnęło"))
    check("no ALC reading: ends by itself", r[2] is None and h.hub.has("nie podaje"))
    check("SWR protection works during the search", r[3] is None and k.trips)
    check("HALT stops the search, nothing saved", r[4] is None and m.hub.has("przerwane") and m.rig.log[-1] is False and m._level_try is None)
    f.rig.mode = "USB"; n = len(f.rig.log); await f._find_level("w1")
    check("not in DATA mode: no transmission", len(f.rig.log) == n and f.hub.has("DATA"))
    webapp.save_json = saved

async def t_negotiation():
    """Setting up the microphone connection takes seconds; STOP TX must not wait for it."""
    from unittest.mock import AsyncMock, MagicMock
    class WS(str): send_json = AsyncMock()
    def make():
        b = MagicMock(); b._can_control_radio = lambda *a: (True, ""); b._has_perm = lambda *a: True
        b._rtc_jobs, b._webrtc_rx_senders, b.log = {}, {}, []; b._aside = types.MethodType(webapp.App._aside, b)
        async def offer(*a): await asyncio.sleep(.4); b.log.append("answer"); return {"sdp": "s", "type": "answer"}
        async def ice(c): b.log.append("ice")
        async def close(): b.log.append("close")
        b.webrtc.handle_offer, b.webrtc.add_ice_candidate, b.webrtc.close = offer, ice, close
        return b
    async def go(b, *types_):
        for t in types_: await webapp.App._ws_msg(b, {"type": t, "candidate": {}}, ws, "admin")
    b, ws = make(), WS("w"); t0 = time.monotonic()
    await go(b, "webrtc_offer", "webrtc_ice", "webrtc_ice", "ping"); dt = time.monotonic() - t0
    check("commands do not wait for the microphone connection", dt < .2 and ws.send_json.call_args_list[-1].args[0]["type"] == "pong", dt)
    await asyncio.sleep(.6); check("its steps keep their order, nothing left behind", b.log == ["answer", "ice", "ice"] and not b._rtc_jobs, (b.log, b._rtc_jobs))
    b = make(); await go(b, "webrtc_offer", "webrtc_ice", "webrtc_stop"); await asyncio.sleep(.6)
    check("closing during the negotiation ends it", "answer" not in b.log and "close" in b.log and not b._rtc_jobs, b.log)

async def t_scope():
    """The radio has one scope for everybody: only the TRX holder changes it."""
    from unittest.mock import MagicMock
    b = MagicMock(); b.rig = MagicMock(spec=civ.CivRig); b.rig.profile = {"capabilities": {"scope": True}}
    b.rig.set_scope_span.return_value = b.rig.set_scope_mode.return_value = True
    async def ask(uid, role, what, body):
        return await webapp.App.api(b, "POST", "/api/scope/" + what, body, {"id": uid, "role": role, "username": uid}, {})
    async def all_as(uid, role):
        return [(await ask(uid, role, w, d))[0] for w, d in (("span", {"span_hz": 50000}), ("mode", {"mode": 1}), ("stop", {}), ("start", {}))]
    b.radio_lock = {"user_id": "u1", "username": "u1", "callsign": "SP1AA"}
    for uid, role in (("u2", "operator"), ("u3", "viewer"), ("a", "admin")):
        r = await all_as(uid, role); check(f"{role} without the TRX can't change the scope", r == [403] * 4, r)
    check("nothing reached the radio", not b.rig.method_calls, b.rig.method_calls)
    check("the answer says who holds it", "SP1AA" in (await ask("u2", "operator", "span", {"span_hz": 50000}))[1]["error"])
    r = await all_as("u1", "operator"); check("the TRX holder can", r == [200] * 4 and b.rig.set_scope_span.call_args.args == (50000,), r)
    b.radio_lock = {"user_id": None, "username": "", "callsign": ""}
    r = await all_as("u1", "operator"); check("nobody holds it: take it first", r == [403] * 4, r)

def desk(holder=None):
    """The server with three people on the page: operator u1, viewer v, admin a."""
    b = MagicMock(); W = webapp.App
    for m in ("_can_control_radio", "_can_operate_tx", "_user_has_lock", "_may_unkey", "_mic_mine", "_other_tx", "_webrtc_tx_stop", "_has_perm", "_lock_radio",
              "_stop_unattended_tx", "_drop_ptt", "_cw_stop", "_rig_set"):
        if hasattr(W, m): setattr(b, m, types.MethodType(getattr(W, m), b))
    b.hub.broadcast = AsyncMock(); b.webrtc.close = AsyncMock(); b._toast_user = AsyncMock(); b._send_user = AsyncMock()
    b._send_auto_tx = AsyncMock(); b._start_tx_watchdog = AsyncMock(); b._is_split_cross_band = AsyncMock(return_value=(False, "", "")); b._vfo_guard = AsyncMock(return_value=False)
    b.rig = MagicMock(sim=False, ptt=False, freq=14074000, mode="USB-D", swr=1.0)
    for m in ("set_ptt", "set_freq", "set_level", "start_tuner_autotune", "stop_cw_dtr_rts"): setattr(b.rig, m, AsyncMock())
    b.people = {}; b._hz = W._hz
    for uid, role in (("u1", "operator"), ("u2", "operator"), ("v", "viewer"), ("a", "admin")):
        ws = MagicMock(); ws.send_json = AsyncMock(); ws.send_str = AsyncMock(); b.people[uid] = (ws, role)
    b.online_users = {ws: {"user_id": u, "username": u, "callsign": "SP1" + u.upper(), "role": r} for u, (ws, r) in b.people.items()}
    b.users = [{"id": u, "username": u, "callsign": "SP1" + u.upper(), "role": r, "permissions": {}} for u, (_, r) in b.people.items()]
    b.find_user_by_id = lambda uid: next((u for u in b.users if u["id"] == uid), None)
    b.find_user = lambda n: next((u for u in b.users if u["username"].lower() == n.lower()), None)
    b.radio_lock = {"user_id": holder, "username": holder, "callsign": holder, "locked_at": 0, "last_activity": 0, "timeout_min": 20}
    b.radio_requests = {}; b._ptt_owner = b._mic_ws = b._tx_watchdog_task = b._cw_uid = None; b._cw_until = 0; b._cw_done_task = None; b._cw_tx_busy = False
    b._vk_playing = None; b._cq_calling = False; b._qso_engine.is_active = lambda: False; b._ft8_tx_lock.locked = lambda: False
    b._ft8_on_air = None; b._auto_band = b._final_tx_seq = b._fake_split_state = None; b._autoqso_uid = None; b._tune_active = b._digi.tx_on = False; b._auto_seq_enabled = True; b.audio.tx_active = True
    async def say(uid, **msg): await W._ws_msg(b, msg, *b.people[uid])
    async def api(uid, method, path, **body):
        return await W.api(b, method, path, body, {"id": uid, "role": b.people[uid][1], "username": uid}, {})
    b.say, b.api = say, api
    return b

async def t_sound_card():
    """PTT pressed again right after its release: one player, sound in order."""
    import audio_stream as AS
    class St:
        def __init__(s): s.w = []
        def write(s, p, **k): s.w.append((threading.get_ident(), int.from_bytes(p[:2], "little"))); time.sleep(0.005)
        def stop_stream(s): pass
        def close(s): pass
    for gap in (0.0, 0.04):
        a = AS.AudioStream(); a._pa_inst = lambda: types.SimpleNamespace(open=lambda **k: St()); a._dev_info = lambda *x: (0, {}); AS._PA = True
        for _ in range(3):
            a.start_tx("x"); await asyncio.sleep(0.05); a.stop_tx(); await asyncio.sleep(gap)
        a.start_tx("x"); a.bulk_tx = True; st = a._tx_stream
        for i in range(1, 41): a.feed_tx_pcm(i.to_bytes(2, "little") * 960)
        await asyncio.sleep(0.8); a.stop_tx()
        got = [n for _, n in st.w]
        check(f"PTT again after {gap*1000:.0f} ms: whole audio, in order", len({t for t, _ in st.w}) == 1 and len(got) == 40 and got == sorted(got))

async def t_ptt_release():
    """End of a voice transmission: PTT off quickly, the server not held up by the sound card."""
    import audio_stream as AS
    log = []
    class St:
        def __init__(s, n): s.n = n
        def write(s, p, **k): time.sleep(0.02)
        def stop_stream(s): time.sleep(0.15)
        def close(s): log.append(f"closed{s.n}")
    def opened(**k): log.append(f"open{len(log)}"); return St(log[-1])
    a = AS.AudioStream(); a._pa_inst = lambda: types.SimpleNamespace(open=opened); a._dev_info = lambda *x: (0, {}); AS._PA = True
    b = desk("u1"); b.audio = a; b._other_tx = lambda: False; b._feature_allowed = lambda *x: True; b._is_band_allowed = lambda: True
    a.start_tx("x"); b.rig.ptt = True; b._ptt_owner = {"ws": b.people["u1"][0], "uid": "u1", "keep": None, "gone": None}
    for _ in range(3): a.feed_tx_pcm(bytes(1920))
    t = time.monotonic(); await b.say("u1", type="ptt", ptt=False); off = time.monotonic() - t
    empty = a._webrtc_pcm_queue.qsize() == 0
    t = time.monotonic(); await b.say("u1", type="webrtc_tx_off"); held = time.monotonic() - t
    check("PTT off after the last sound, without delay", b.rig.set_ptt.await_args.args == (False,) and empty and off < 0.2, off)
    check("closing the sound card does not hold the server", held < 0.05 and not a.tx_active, held)
    a.start_tx("x"); check("PTT again at once: the card is closed before it is opened", log[1].startswith("closed") and log[2].startswith("open") and a.tx_active, log)
    a.stop_tx()

async def t_unanswered():
    """An RX audio offer nobody answers gives its ports and queue back."""
    import audio_stream as AS, webrtc_rx_audio as RX, webrtc_audio as WA
    async def no_stun(): return "stun:127.0.0.1:9"
    old, RX._stun_url = RX._stun_url, no_stun
    a = AS.AudioStream(); gone = []; s = RX.WebRTCAudioSender(a, on_failed=lambda: gone.append(1)); s._ANSWER_S = 0.5
    try:
        await s.create_offer(); await asyncio.sleep(0.8)
    finally: RX._stun_url = old
    check("offer never answered: closed", s._pc is None and not a._rx_pcm_subscribers and gone == [1])

async def t_rights():
    """Whoever holds the TRX works; nobody else changes anything on the radio."""
    for uid in ("v", "u2", "a"):
        b = desk("u1")
        await b.say(uid, type="level", param="AF", value=9)
        await b.say(uid, type="freq", freq=14100000)
        await b.say(uid, type="ptt", ptt=True)
        check(f"{uid}: level, frequency and PTT refused while u1 holds the TRX", not (b.rig.set_level.await_count or b.rig.set_freq.await_count or b.rig.set_ptt.await_count))
        b._mic_ws = b.people["u1"][0]
        await b.say(uid, type="webrtc_tx_off"); await b.say(uid, type="webrtc_stop")
        check(f"{uid}: the holder's microphone stays on", not (b.audio.stop_tx.called or b.webrtc.close.await_count))
        b._ft8_operator_present = True
        await b.say(uid, type="ft8_timer_expired")
        check(f"{uid}: a watching page doesn't lock the holder's automation", b._ft8_operator_present is True)
    b = desk("u1")
    await b.say("u1", type="level", param="AF", value=9); await b.say("u1", type="freq", freq=14100000); await b.say("u1", type="ptt", ptt=True)
    check("the holder can", b.rig.set_level.await_count and b.rig.set_freq.await_count and b.rig.set_ptt.await_count)
    b._mic_ws = b.people["u1"][0]; await b.say("u1", type="webrtc_tx_off"); check("the holder's own microphone stops", b.audio.stop_tx.called)
    b.audio.stop_tx.reset_mock(); b._webrtc_tx_stop(); check("a lost microphone closes the sound card", b.audio.stop_tx.called)
    for what, on, off in (("FT8", lambda: setattr(b._ft8_tx_lock, "locked", lambda: True), lambda: setattr(b._ft8_tx_lock, "locked", lambda: False)),
                          ("TUNE", lambda: setattr(b, "_tune_active", True), lambda: setattr(b, "_tune_active", False)),
                          ("DIGI", lambda: setattr(b._digi, "tx_on", True), lambda: setattr(b._digi, "tx_on", False)),
                          ("a recorded message", lambda: setattr(b, "_vk_playing", 1), lambda: setattr(b, "_vk_playing", None))):
        on(); b.audio.stop_tx.reset_mock(); b._webrtc_tx_stop(); b._mic_ws = b.people["u1"][0]
        await b.say("u1", type="webrtc_tx_off"); await b.say("u1", type="webrtc_stop"); off()
        check(f"page with the microphone reloaded during {what}: its sound goes on", not b.audio.stop_tx.called)
    r = await b.api("u2", "POST", "/api/cw/stop"); check("someone else can't stop the holder's CW", r[0] == 403 and not b.rig.stop_cw_dtr_rts.await_count, r)
    r = await b.api("a", "POST", "/api/cw/stop"); check("an admin can stop a transmission", r[0] == 200, r)
    # PTT off is accepted from the page that keyed, also after losing the TRX
    b = desk("a"); b.rig.ptt = True; b._ptt_owner = {"ws": b.people["u1"][0], "uid": "u1", "keep": None, "gone": None}
    b.audio._webrtc_pcm_queue.qsize = lambda: 0
    await b.say("u1", type="ptt", ptt=False); check("PTT off after losing the TRX unkeys", b.rig.ptt is False)
    # nobody holds the radio
    for uid in ("v", "u2", "a"):
        b = desk(); await b.say(uid, type="ft8_start_auto_qso", callDe="SP5XYZ"); await asyncio.sleep(0)
        check(f"{uid}: no FT8 contact without the TRX", not b._qso_engine.start_qso.called)
    b = desk("u1"); b.users[0]["permissions"] = {"ptt": False}
    await b.say("u1", type="ft8_start_auto_qso", callDe="SP5XYZ"); await b.say("u1", type="ft8_tx", callTo="CQ", callDe="SP1U1", report="JO90"); await asyncio.sleep(0)
    check("no FT8 without the PTT permission", not b._qso_engine.start_qso.called and not b._cq_calling)
    b = desk("u1"); b._is_band_allowed = lambda: False
    await b.say("u1", type="tuner_autotune"); check("tuner only on an allowed band", not b.rig.start_tuner_autotune.await_count)

async def t_takeover():
    """An admin taking the TRX stops what the previous holder was sending."""
    b = desk("u1"); b.rig.ptt = True; b._cq_calling = True; b._autoqso_uid = "u1"
    b._ptt_owner = {"ws": b.people["u1"][0], "uid": "u1", "keep": None, "gone": None}
    b._cw_uid, b._cw_until = "u1", time.time() + 20
    r = await b.api("a", "POST", "/api/radio/lock")
    check("the admin has the TRX", r[0] == 200 and b.radio_lock["user_id"] == "a", r)
    check("PTT, CQ and CW of the previous holder stopped", b.rig.ptt is False and b._stop_cq_calling.called and b.rig.stop_cw_dtr_rts.await_count == 1)

async def t_cw():
    """One CW text at a time; its end is announced when the keyer is done."""
    b = desk("u1"); r = b.rig; r.level_values = {"KEYSPD": 20}; r._keyer_th = None; r._cw_text_duration_s = lambda t, w: len(t) / 100
    async def send(text, wpm):
        r._keyer_th = threading.Thread(target=time.sleep, args=(len(text) / 100 + 0.3,)); r._keyer_th.start()
    r.send_cw_dtr_rts = AsyncMock(side_effect=send); b._feature_allowed = lambda *a: True; b._is_band_allowed = lambda: True
    said = lambda: [c.args[0]["type"] for c in b.hub.broadcast.await_args_list if c.args[0]["type"] in ("cw_done", "cw_stopped")]
    a1 = await b.api("u1", "POST", "/api/cw/send", text="x" * 30); a2 = await b.api("u1", "POST", "/api/cw/send", text="second")
    check("a second CW text does not cut the first one", a1[1]["ok"] and not a2[1]["ok"] and r.send_cw_dtr_rts.await_count == 1, (a1, a2))
    await asyncio.sleep(0.5); check("not done while the keyer still sends", said() == [], said())
    await asyncio.sleep(0.35); check("done with the keyer", said() == ["cw_done"], said())
    a1 = await b.api("u1", "POST", "/api/cw/send", text="x" * 30); await b.api("u1", "POST", "/api/cw/stop")
    a2 = await b.api("u1", "POST", "/api/cw/send", text="x" * 80); await asyncio.sleep(0.7)
    check("a stopped text announces no end during the next one", a1[1]["ok"] and a2[1]["ok"] and said() == ["cw_done", "cw_stopped"], (a1, a2, said()))

async def t_cw_ptt():
    """PTT released during a CW text ends the text and the MON tone; otherwise it does not touch CW."""
    b = desk("u1"); b._feature_allowed = lambda *a: True; b._is_band_allowed = lambda: True; b.audio._webrtc_pcm_queue = None
    said = lambda: [c.args[0]["type"] for c in b.hub.broadcast.await_args_list if c.args[0]["type"] == "cw_stopped"]
    await b.say("u1", type="ptt", ptt=False); check("PTT without CW: keyer left alone", not b.rig.stop_cw_dtr_rts.await_count and not said())
    b._cw_uid, b._cw_until = "u1", time.time() + 20
    await b.say("u1", type="ptt", ptt=False)
    check("PTT released during CW: text stopped, pages told", b.rig.stop_cw_dtr_rts.await_count == 1 and said() == ["cw_stopped"] and b._cw_until == 0)
    check("and the radio unkeyed", b.rig.set_ptt.await_args.args == (False,))

async def t_accounts():
    webapp.save_json, old = lambda *a, **k: None, webapp.save_json
    try:
        b = desk("u1")
        r = await b.api("a", "POST", "/api/users", username="U1", password="long-enough"); check("no second account with the same name", r[0] == 400, r)  # test value, shipshape:allow-secret
        r = await b.api("a", "POST", "/api/users", username="new", password="x"); check("no one-letter password", r[0] == 400, r)
        r = await b.api("a", "POST", "/api/users", username="new", password="long-enough"); check("a new account", r[0] == 200, r)  # test value, shipshape:allow-secret
        u = b.find_user_by_id("u2"); u.update(email="old@x.pl", password=webapp.hash_pw_secure("secret-1"))
        r = await b.api("u2", "POST", "/api/user/profile", email="new@x.pl", name="Jan"); check("e-mail not changed without the password", r[0] == 403 and u["email"] == "old@x.pl", r)
        r = await b.api("u2", "POST", "/api/user/profile", email="old@x.pl", name="Jan"); check("the rest of the profile needs no password", r[0] == 200 and u["name"] == "Jan", r)
        r = await b.api("u2", "POST", "/api/user/profile", email="new@x.pl", password="secret-1"); check("e-mail changed with the password", r[0] == 200 and u["email"] == "new@x.pl", r)  # test value, shipshape:allow-secret
    finally: webapp.save_json = old

async def main():
    for t in (t_cq, t_ptt, t_off, t_tune, t_level, t_negotiation, t_scope, t_sound_card, t_ptt_release, t_unanswered, t_rights, t_takeover, t_cw, t_cw_ptt, t_accounts): await t()
asyncio.run(main()); t_rx()
# The codes WSJT-X sends (checked tone by tone against its ft8code)
import ft8_encoder
check("RR73, RRR, 73 and reports are coded like in WSJT-X", [ft8_encoder._encode_g15(m) for m in ("RR73", "RRR", "73", "-07", "R-07")]
      == [(32373, False), (32402, False), (32404, False), (32428, False), (32428, True)])
print("ALL OK" if not fails else f"{fails} FAILED"); sys.exit(bool(fails))
