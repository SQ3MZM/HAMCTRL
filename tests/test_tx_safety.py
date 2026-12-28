"""Safety tests: a transmission must never outlive its operator, TUNE must
send the right tone, and RX audio must come back after the sound card does.
The real methods run against fake hardware - nothing is transmitted.

Run: PYTHONIOENCODING=utf-8 python tests/test_tx_safety.py   (about 20 s)
"""
import _root
import asyncio, sys, threading, time, types
import numpy as np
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
    f = types.SimpleNamespace(
        hub=Hub(), rig=Rig(), _qso_engine=Eng(), rust_audio=None, cfg={"audio": {}},
        _cq_calling=False, _cq_call_de="SP0TEST", _cq_report="JO72", _cq_task=None,
        _ft8_rx_enabled=False, _ft8_rx_owner_uid=None, _ft8_decode_mode="FT8",
        _ft8_tx_abort=False, _ft8_tx_lock=asyncio.Lock(), _autoqso_uid=None, _autoqso_tx_seq=0,
        online_users={}, radio_lock={"user_id": "u1", "callsign": "SP0TEST", "username": "x"},
        _audit=types.SimpleNamespace(add=lambda *a: None), _radio_lock_state=lambda: {"type": "x"},
        _online_users_state=lambda: [], _tx_watchdog_task=None, _tune_active=False, _tune_stop=False,
        _tune_ws=None, _tune_ws_gone=None, _ptt_owner=None, _ptt_off_tries=0, _ptt_off_next=0,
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
    ack = [True]; c._transact = lambda *a, **k: b"" if ack[0] else None
    await c.set_ptt(True); a = (c.ptt, c.ptt_keyed); ack[0] = False; await c.set_ptt(False)
    b = (c.ptt, c.ptt_off_pending); ack[0] = True; await c.set_ptt(False)
    check("Icom driver tracks the confirmation", a == (True, True) and b == (False, True) and not c.ptt_off_pending)
    # command 06 leaves DATA off on the radio: it must follow every time
    c.profile = {}; c.mode_rev = {"USB": 1}; c.data_mode = True; c.filter_num = 1; c.bcast = lambda *a: None; c._resp_matched_cmd = 0xFB; sent = []
    c._transact = lambda b, *a, **k: sent.append(b.hex()) or b""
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

async def main():
    for t in (t_cq, t_ptt, t_off, t_tune, t_level): await t()
asyncio.run(main()); t_rx()
# The codes WSJT-X sends (checked tone by tone against its ft8code)
import ft8_encoder
check("RR73, RRR, 73 and reports are coded like in WSJT-X", [ft8_encoder._encode_g15(m) for m in ("RR73", "RRR", "73", "-07", "R-07")]
      == [(32373, False), (32402, False), (32404, False), (32428, False), (32428, True)])
print("ALL OK" if not fails else f"{fails} FAILED"); sys.exit(bool(fails))
