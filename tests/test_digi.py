"""The DIGI window (RTTY, PSK, JTTY) on fake hardware: receiving, transmitting, stopping,
and that only the operator can touch it. Nothing is transmitted.

Run: PYTHONIOENCODING=utf-8 python tests/test_digi.py   (about 25 s)
"""
import _root
import asyncio, os, queue, sys, types
os.environ["WEBRTC_UPNP"] = "0"
import numpy as np
import digi, digi_modem as dm, jtty_modem as jt

bad = 0
def ok(name, cond, info=""):
    global bad
    print(("OK    " if cond else "FAIL  ") + name + ("" if cond else f"  -> {info}"))
    bad += not cond

class Hub:
    def __init__(s): s.m = []
    async def broadcast(s, m, **k): s.m.append(m)
    def text(s, tx): return "".join(x["text"] for x in s.m if x["type"] == "digi_text" and x["tx"] is tx)
class Rig:
    mode = "USB-D"; ptt = False; refuse = False; profile = {}
    async def set_ptt(s, on): s.ptt = on and not s.refuse; s.log.append(on)
    def __init__(s): s.log = []
class Audio:
    _rx_rate = 48000; tx_active = False; bulk_tx = False
    def __init__(s): s.out = []; s.q = None; s._webrtc_pcm_queue = queue.Queue()
    def subscribe_rx_pcm(s, loop, maxsize): s.q = asyncio.Queue(maxsize); return s.q
    def unsubscribe_rx_pcm(s, q): s.q = None
    def start_tx(s, device=None): s.tx_active = True; return True
    def stop_tx(s): s.tx_active = False
    def feed_tx_pcm(s, b): s.out.append(b)

def app():
    a = types.SimpleNamespace(hub=Hub(), rig=Rig(), audio=Audio(), cfg={}, online_users={"ws": 1}, _tune_active=False,
                              radio_lock={"user_id": "u1"}, _ft8_tx_lock=asyncio.Lock(), _PTT_GONE_S=0.3, _cq_task=None,
                              _qso_engine=types.SimpleNamespace(is_active=lambda: False), touch_activity=lambda u: None)
    async def wd(): a.watchdog = True
    a._start_tx_watchdog = wd
    async def cross(): return a.rig.split and a.rig.freq // 1000000 != a.rig.freq_b // 1000000, "", ""
    a._is_split_cross_band = cross
    a.d = digi.Digi(a)
    return a

def decode(a, **kw):
    x = np.frombuffer(b"".join(a.audio.out), np.int16) / 32768.0
    c = a.d.cfg; psk = digi.MODES[c["mode"]]
    rx = jt.JttyRx(48000, c["f"]) if c["mode"] == "JTTY" else dm.PskRx(48000, c["f"], psk) if psk else dm.RttyRx(48000, *a.d.tones(), c["baud"])
    x = np.concatenate([x, np.random.default_rng(1).normal(size=48000) * 1e-4])
    return "".join(rx.feed(x[i:i + 960]) for i in range(0, len(x), 960))

async def tx(mode, text, **st):
    a = app(); a.d.set({"mode": mode, **st})
    why = await a.d.send("ws", "u1", text); await a.d.tx_task
    return a, why

async def main():
    # ── transmitting (in real time, side by side) ───────────────────
    (r, w1), (p, w2), (l, w3), (y, w4) = await asyncio.gather(
        tx("RTTY", "ik2bbb 599 014 014\nk", baud=75), tx("PSK125", "Hello IK2BBB, name Jan 73"), tx("RTTY", "AB 12", baud=75, shift=450, rev=True),
        tx("JTTY", "sq3mzm 599 014\nCQ SQ3MZM CQ", f=1200))
    ok("RTTY goes out and reads back", w1 == "" and "IK2BBB 599 014 014" in decode(r) and "K" in decode(r).split("\n")[-1], decode(r))
    ok("PSK goes out and reads back", w2 == "" and "Hello IK2BBB, name Jan 73" in decode(p), decode(p))
    ok("reversed, 450 Hz shift", "AB 12" in decode(l), decode(l))
    ok("JTTY goes out and reads back, each line a message", w4 == "" and decode(y) == "SQ3MZM 599 014\nCQ SQ3MZM CQ\n" and y.hub.text(True).split("\n")[1:3]
       == ["SQ3MZM 599 014", "CQ SQ3MZM CQ"], (decode(y), y.hub.text(True)))
    a = app(); a.d.set({"mode": "JTTY", "f": 1000, "sql": True}); a.d.text = ""
    ok("JTTY on LSB: tones the other way round", (setattr(a.rig, "mode", "LSB-D") or a.d._receiver(48000).lsb))
    ok("PTT on, then off; sound card and digi level given back", r.rig.log == [True, False] and not r.rig.ptt
       and not r.audio.bulk_tx and not r.audio.tx_active and r.watchdog)
    x = app(); x.rig.mode = "USB"
    ok("an Icom must be in DATA mode, a radio without one may use USB", not x.d.data_ok()
       and (setattr(x.rig, "profile", {"data_mode_supported": False}) or x.d.data_ok()) and (setattr(x.rig, "mode", "RTTY") or not x.d.data_ok()))
    ok("the window sees what is sent", "IK2BBB 599 014 014" in r.hub.text(True), r.hub.text(True))
    ok("states: transmitting, then receiving", [m["tx"] for m in r.hub.m if m["type"] == "digi_state"] == [True, False])

    # ── split ───────────────────────────────────────────────────────
    class Two(Rig):                 # radio with two VFOs, each with its own mode
        def __init__(s, deaf=False):
            super().__init__(); s.freq, s.freq_b, s.b_mode, s.split, s.deaf = 14084000, 7030000, "CW", False, deaf
        async def vfo_equalize(s): s.log.append("copy"); s.freq_b, s.b_mode = s.freq, s.mode
        async def set_freq_b(s, hz):
            s.log.append("b")
            if not s.deaf: s.freq_b = hz
        async def set_split(s, on): s.log.append(("split", on)); s.split = on
        async def read_vfo_b(s): return s.freq_b, s.b_mode == s.mode
    def two(**k): a = app(); a.rig = Two(**k); return a
    a = two(); w = await a.d.split(True)
    ok("split: mode copied, B 1 kHz up, split last", w == "" and (a.rig.freq_b, a.rig.b_mode, a.rig.split) == (14085000, "USB-D", True)
       and a.rig.log == ["copy", "b", ("split", True)], a.rig.log)
    await a.d.split(False); a.rig.freq_b = 14086500; await a.d.split(True)
    ok("B already near keeps its frequency", a.rig.freq_b == 14086500 and a.hub.m[-1] == {"type": "split", "split": True, "freqB": 14086500})
    await a.d.split(False); a.rig.freq_b = 14074000; await a.d.split(True)
    ok("B left on the FT8 frequency is not used", a.rig.freq_b == 14085000, a.rig.freq_b)
    a.rig.b_mode = "CW"; w = await a.d.send("ws", "u1", "TEST")
    ok("no transmission when B has another mode", "inny tryb" in w and not a.d.tx_on and True not in a.rig.log, w)
    a.rig.b_mode = "USB-D"; w = await a.d.send("ws", "u1", "E"); s1 = await a.d.split(False); await a.d.tx_task
    ok("in split it transmits; split can't change meanwhile", w == "" and "nadawanie" in s1 and a.rig.split, (w, s1))
    a.rig.freq_b = 21085000; n = len(a.rig.log); w = await a.d.send("ws", "u1", "TEST")
    ok("no transmission when B was moved to another band", "między pasmami" in w and not a.d.tx_on and len(a.rig.log) == n, w)
    b = two(deaf=True); w = await b.d.split(True)
    ok("radio did not take the frequency: split stays off", "nie potwierdzi" in w and not b.rig.split, w)

    # ── stopping ────────────────────────────────────────────────────
    async def stopped(how, expect=0.35):
        a = app(); await a.d.send("ws", "u1", "RYRYRYRY " * 40); await asyncio.sleep(0.4)
        was = a.rig.ptt; how(a); t = asyncio.get_running_loop().time(); await asyncio.wait_for(a.d.tx_task, 5)
        return was and not a.rig.ptt and asyncio.get_running_loop().time() - t < expect and not a.d._queue
    res = await asyncio.gather(stopped(lambda a: a.d.halt()), stopped(lambda a: setattr(a.rig, "ptt", False)),
                               stopped(lambda a: a.radio_lock.update(user_id="u2")), stopped(lambda a: a.radio_lock.update(user_id=None)),
                               stopped(lambda a: a.online_users.clear(), 0.8))
    for n, x in zip(("HALT TX", "PTT dropped by a protection", "radio taken over", "radio released", "operator's page gone"), res):
        ok("transmission ends at once: " + n, x)

    # ── refusals ────────────────────────────────────────────────────
    for n, f in (("FT8 automation running", lambda a: setattr(a._qso_engine, "is_active", lambda: True)), ("already transmitting", lambda a: setattr(a.rig, "ptt", True)),
                 ("radio not in DATA mode", lambda a: setattr(a.rig, "mode", "CW")), ("TUNE", lambda a: setattr(a, "_tune_active", True))):
        a = app(); f(a); ok("refused: " + n, bool(await a.d.send("ws", "u1", "TEST")) and not a.d.tx_task and not a.audio.out)
    a = app(); ok("refused: nothing to send", bool(await a.d.send("ws", "u1", " ąłó\a ".replace("ąłó", "€"))))
    a = app(); a.rig.refuse = True; await a.d.send("ws", "u1", "TEST"); await a.d.tx_task
    ok("radio does not confirm PTT: no audio", not a.audio.out and not a.d.tx_on)
    a = app(); await a.d.send("ws", "u1", "E"); ok("somebody else can't add text", bool(await a.d.send("ws2", "u2", "X")))
    ok("the operator can", await a.d.send("ws", "u1", "T") == ""); a.d.halt(); await a.d.tx_task

    async def second(d):
        a = app(); await a.d.send("ws", "u1", "E")
        while a.d._queue: await asyncio.sleep(0.005)
        await asyncio.sleep(d); w = await a.d.send("ws", "u1", "NEXT"); await a.d.tx_task
        return w == "" and "NEXT" in a.hub.text(True) and not a.d.tx_on and not a.rig.ptt
    res = await asyncio.gather(*(second(d / 20) for d in range(11)))
    ok("text sent while the previous one is ending is never lost", all(res), res)

    # ── tones ───────────────────────────────────────────────────────
    a = app(); ok("USB: mark is the upper tone", a.d.tones() == (1585, 1415))
    a.rig.mode = "LSB-D"; ok("LSB: mark is the lower tone", a.d.tones() == (1415, 1585))
    a.d.set({"lock": True}); a.d.set({"f": 1700}); ok("locked TX frequency stays", (a.d.tx_f(), a.d.cfg["f"]) == (1500, 1700))
    a.d.set({"lock": False}); ok("unlocked follows RX", a.d.tx_f() == 1700)
    before = dict(a.d.cfg); a.d.set({"mode": "X", "baud": "a", "shift": 9999, "f": "nan?"}); ok("odd settings are ignored", a.d.cfg == before, a.d.cfg)

    # ── receiving ───────────────────────────────────────────────────
    a = app(); a.d.open("ws"); await asyncio.sleep(0.05)
    t = dm.RttyTx(1585 + 10, 1415 + 10); s = np.concatenate([t.idle() for _ in range(8)] + [t.char(c) for c in dm.rtty_codes("CQ TEST DE SP1ABC")] + [t.idle() for _ in range(6)])
    s = (s + np.random.default_rng(2).normal(size=len(s)) * 300).astype(np.int16)
    for i in range(0, len(s) - 960, 960):
        a.audio.q.put_nowait(s[i:i + 960].tobytes()); await asyncio.sleep(0.004)
    await asyncio.sleep(0.4)
    ok("received text", "CQ TEST DE SP1ABC" in a.hub.text(False), a.hub.text(False))
    wf = [m for m in a.hub.m if m["type"] == "digi_wf"]
    ok("waterfall lines", len(wf) >= 5 and len(wf[0]["row"]) < 900, len(wf))
    ok("text kept for a window opened later", "SP1ABC" in a.d.text)
    real, a.d._work = a.d._work, lambda *x: 1 / 0
    a.audio.q.put_nowait(bytes(1920)); await asyncio.sleep(0.4); a.d._work = real; await asyncio.sleep(1)
    ok("an error in the receiver: it starts again by itself", a.audio.q is not None and not a.d._task.done())
    keep = a.d._receiver(48000); a.d.set({"mode": a.d.cfg["mode"]}); same = a.d._receiver(48000) is keep
    a.d.set({"sql": not a.d.cfg["sql"]}); ok("the same mode picked again: reception not interrupted, a change is taken", same and a.d._receiver(48000) is not keep)
    n = len(a.hub.m); a.rig.mode = "LSB-D"; await asyncio.sleep(1.2); x = [m for m in a.hub.m[n:] if m["type"] == "digi_state"]
    ok("mode changed with no receive audio: the page is told", bool(x) and x[-1]["lsb"], x)
    a.d.close("ws"); await asyncio.sleep(0.7)
    ok("nobody watching: receiver stops", a.audio.q is None and a.d._task.done())

    # ── who may do what (the real message handler) ──────────────────
    import webapp
    from unittest.mock import AsyncMock, MagicMock
    b = app(); W = webapp.App; ws = MagicMock(send_json=AsyncMock(), send_str=AsyncMock())
    b._hz = W._hz; b._rig_set = types.MethodType(W._rig_set, b)
    b._digi = types.SimpleNamespace(tx_on=False, data_ok=lambda: True, set=lambda m: b.done.append("set"), send_state=AsyncMock(), halt=lambda: b.done.append("halt"),
                                    send=AsyncMock(side_effect=lambda *x: b.done.append("send") or ""))
    b.online_users = {ws: {"user_id": "u2"}}; b._has_perm = lambda *x: True; b._is_band_allowed = lambda: True
    b._is_split_cross_band = AsyncMock(return_value=(False, "", "")); b.radio_lock = {"user_id": "u1", "callsign": "SP0X", "username": "x"}
    for m in ("_can_control_radio", "_can_operate_tx", "_user_has_lock"): setattr(b, m, types.MethodType(getattr(W, m), b))
    async def do(uid, role="operator"):
        b.done = []; b.online_users[ws]["user_id"] = uid
        for t in ({"type": "digi_set", "f": 1000}, {"type": "digi_send", "text": "X"}, {"type": "digi_halt"}):
            await W._ws_msg(b, t, ws, role)
        return b.done
    ok("an observer can't tune, transmit or stop", await do("u2") == [], b.done)
    ok("a viewer neither", await do("u3", "viewer") == [], b.done)
    ok("the operator can", await do("u1") == ["set", "send", "halt"], b.done)
    b._digi.set = lambda m: None; b._qso_engine = MagicMock(); seen = []
    for cq, active in ((False, False), (True, False), (False, True)):
        b._cq_calling = cq; b._qso_engine.is_active = lambda: active; ws.send_json.reset_mock()
        await W._ws_msg(b, {"type": "digi_set", "mode": "RTTY"}, ws, "operator")
        seen.append(any("Automat FT8" in str(c) for c in ws.send_json.call_args_list))
    ok("RTTY chosen while the FT8 automation works: a warning", seen == [False, True, True], seen)
    b._digi.set = lambda m: b.done.append("set")
    b._is_band_allowed = lambda: False; ok("not on a forbidden band", await do("u1") == ["set", "halt"], b.done)
    b._is_band_allowed = lambda: True; b._has_perm = lambda *x: False; ok("not without the PTT permission", await do("u1") == ["set", "halt"], b.done)

    # ── split across bands: every way to transmit, the real check ───
    b._has_perm = lambda *x: True; b._feature_allowed = lambda *x: True; b._BAND_RANGES = W._BAND_RANGES; b._VK_SLOTS = W._VK_SLOTS
    for m in ("_is_split_cross_band", "_get_band_for_freq"): setattr(b, m, types.MethodType(getattr(W, m), b))
    b._vk_path = lambda *x: types.SimpleNamespace(exists=lambda: True); b._user_perms = {}
    b._vk_play = AsyncMock(); b._start_tune = AsyncMock(); b._find_level = AsyncMock(); b._ptt_owner = None; b._autoqso_uid = "u1"
    b.online_users[ws]["user_id"] = "u1"
    async def ways(vfo_b, split=True):
        out = []
        for t in ({"type": "ptt", "ptt": True}, {"type": "voice_play", "slot": 1}, {"type": "ft8_tune"}, {"type": "digi_level"}, {"type": "digi_send", "text": "X"}):
            b.rig = Rig(); b.rig.sim = True; b.rig.split, b.rig.freq, b.rig.freq_b = split, 14084000, vfo_b
            b.done = []; [x.reset_mock() for x in (b._vk_play, b._start_tune, b._find_level)]
            await W._ws_msg(b, t, ws, "operator"); await asyncio.sleep(0)
            if b.rig.ptt or b.done or b._vk_play.called or b._start_tune.called or b._find_level.called: out.append(t["type"])
        return out
    every = ["ptt", "voice_play", "ft8_tune", "digi_level", "digi_send"]
    x = await ways(21084000); ok("A 20 m, B 15 m: nothing transmits", x == [], x)
    x = await ways(14090000); ok("both on 20 m: everything transmits", x == every, x)
    x = await ways(21084000, False); ok("split off: B does not matter", x == every, x)
    b.rig.split, b.rig.freq_b, b.rig.set_ptt = True, 21084000, AsyncMock()
    await W._ft8_tx_sequence_inner(b, "CQ", "SP0X", "JO90")
    ok("FT8/FT4: stopped by the same check", not b.rig.set_ptt.called and "cross-band" in b.hub.m[-1].get("msg", ""), b.hub.m[-1])

    # ── the TX level is common to everybody: only with "settings" ───
    perms = {"ptt"}; b._has_perm = lambda uid, role, key: key in perms
    x = await ways(14090000); ok("no server settings permission: no level search, the rest works", x == [k for k in every if k != "digi_level"], x)
    ok("and the operator is told", any("ustawia administrator" in str(c) for c in ws.send_json.call_args_list))
    perms.add("settings"); x = await ways(14090000); ok("with the permission: allowed", x == every, x)
    perms.discard("ptt"); x = await ways(14090000); ok("the permission alone does not transmit", "digi_level" not in x and "ft8_tune" not in x, x)
    b._has_perm = lambda *x: True

    # ── moving the VFO while transmitting ───────────────────────────
    for m in ("_vfo_refused", "_vfo_guard", "_rig_action"):
        if hasattr(W, m): setattr(b, m, types.MethodType(getattr(W, m), b))
    async def move(msg, ptt=True, split=False, vfo_b=14090000):
        """Did the message change anything?"""
        b.rig = Rig(); b.rig.sim = True; b.rig.bw = 0; b._vfo_refused_toast_at = 0; ws.send_json.reset_mock()
        b.rig.ptt, b.rig.split, b.rig.freq, b.rig.freq_b, b.rig.vfo = ptt, split, 14084000, vfo_b, "VFOA"
        async def swap(): b.rig.freq, b.rig.freq_b = b.rig.freq_b, b.rig.freq
        async def same(): b.rig.freq_b = b.rig.freq
        b.rig.vfo_swap, b.rig.vfo_equalize = swap, same
        st = lambda: (b.rig.freq, b.rig.freq_b, b.rig.split, b.rig.vfo)
        was = st(); await W._ws_msg(b, msg, ws, "operator")
        told = any("Trwa nadawanie" in str(c) for c in ws.send_json.call_args_list)
        return "moved" if st() != was else "refused" if told else "nothing"
    b.rig = Rig(); b.rig.sim, b.rig.bw, b.rig.mode, b.rig.freq, b.rig.profile = True, 0, "USB", 14070000, {}; import webapp as wa; real_civ, wa.CivRig = wa.CivRig, Rig; b._digi.data_ok = lambda: b.rig.mode != "USB"; b._ws_msg = types.MethodType(W._ws_msg, b); b._cq_calling = False; b._qso_engine.is_active = lambda: False
    await W._ws_msg(b, {"type": "digi_set", "afc": True}, ws, "operator"); x = b.rig.mode
    await W._ws_msg(b, {"type": "digi_set", "mode": "PSK31"}, ws, "operator")
    ok("a mode picked in the window switches the radio to digital USB", x == "USB" and b.hub.m[-1] == {"type": "freq", "freq": 14070000}
       and b.rig.mode == "USB-D", (x, b.rig.mode, b.hub.m[-3:])); wa.CivRig = real_civ
    M15, B15 = 21084000, {"vfo_b": 21084000}
    bad_moves = [({"type": "freq", "freq": M15}, {}), ({"type": "freqB", "freqB": M15}, {"split": True}), ({"type": "split", "split": True, "freqB": M15}, B15),
                 ({"type": "vfo_op", "op": "swap"}, B15), ({"type": "vfo", "vfo": "VFOB"}, B15), ({"type": "ft8_qsy", "freq": M15}, {})]
    for m, kw in bad_moves:
        x = await move(m, **kw), await move(m, ptt=False, **kw)
        ok(f"{m['type']} to another band: refused in TX, allowed in RX", x == ("refused", "moved"), x)
    for m, kw in [({"type": "freq", "freq": 14070000}, {}), ({"type": "freqB", "freqB": 14095000}, {"split": True}), ({"type": "freqB", "freqB": M15}, {}),
                  ({"type": "vfo_op", "op": "equalize"}, {"split": True}), ({"type": "split", "split": True, "freqB": 14090000}, {})]:
        x = await move(m, **kw); ok(f"{m} in TX: allowed", x == "moved", x)
    await move({"type": "freq", "freq": M15}); await asyncio.sleep(1.4)
    ok("the page gets the true frequency back", any(c.args[0] == {"type": "freq", "freq": 14084000} for c in ws.send_json.call_args_list))

    # ── tuner and an outside program (rigctl port) ──────────────────
    async def tuner(vfo_b):
        b.rig = Rig(); b.rig.sim = False; b.rig.tuner = True; b.rig.split, b.rig.freq, b.rig.freq_b = True, 14084000, vfo_b; b.rig.start_tuner_autotune = AsyncMock()
        await W._ws_msg(b, {"type": "tuner_autotune"}, ws, "operator"); return b.rig.start_tuner_autotune.called
    x = await tuner(M15), await tuner(14090000); ok("tuner: not with a split across bands", x == (False, True), x)
    import hamlib_server
    async def net(cmd, ptt, split, vfo_b):
        b.rig = Rig(); b.rig.sim, b.rig._ser = True, None; b.rig.ptt, b.rig.split, b.rig.freq, b.rig.freq_b = ptt, split, 14084000, vfo_b
        h = hamlib_server.HamlibSession(b.rig, b.hub, None, MagicMock(), "t", app=b, authenticated=True); h._can_control = lambda: True
        r = await h._handle(cmd); return r, b.rig.ptt, b.rig.freq
    x = [await net("\\set_ptt 1", False, True, M15), await net("\\set_ptt 1", False, True, 14090000), await net("\\set_ptt 0", True, True, M15),
         await net("\\set_freq 21084000", True, False, 0), await net("\\set_freq 21084000", False, False, 0)]
    ok("rigctl port: the same rules, PTT off always works", x == [("RPRT -9", False, 14084000), ("RPRT 0", True, 14084000), ("RPRT 0", False, 14084000),
        ("RPRT -9", True, 14084000), ("RPRT 0", False, M15)], x)
    b.cfg = {"enabledBands": ["40m"]}; b._is_band_allowed = types.MethodType(W._is_band_allowed, b)
    x = [await net("\\set_ptt 1", False, False, 0), await net("\\set_ptt 3", False, False, 0), await net("\\set_ptt 0", True, False, 0)]
    b.cfg = {"enabledBands": ["40m", "20m"]}; x.append(await net("\\set_ptt 1", False, False, 0))
    b.cfg = {}; x.append(await net("\\set_ptt 1", False, False, 0))
    ok("rigctl port: no PTT on a band the admin switched off", [(a, p) for a, p, _ in x] ==
       [("RPRT -9", False), ("RPRT -9", False), ("RPRT 0", False), ("RPRT 0", True), ("RPRT 0", True)], x)

    # ── AGC / TX delay on a radio without a CI-V profile ────────────
    import rigcat, rigs.civ_profiles as cp
    b.rig = rigcat.RigCAT(); b._feature_allowed = lambda *x: True
    adv = lambda m, body=None: W.api(b, m, "/api/rig/adv", body or {}, {"id": "1", "role": "admin"}, {}, "127.0.0.1")
    x = [await adv("GET"), (await adv("POST", {"key": "AGC_MODE", "value": 1}))[0]]
    ok("Hamlib radio: no advanced settings instead of an error", x == [(200, {"ok": True, "values": {}, "spec": {}}), 400], x)
    b.rig = MagicMock(profile={"adv": dict(cp._IC7300_ADV)}, get_adv=AsyncMock(return_value=1))
    x = await adv("GET"); ok("IC-7300: AGC and TX delay as before", x[0] == 200 and len(x[1]["values"]) == 4, x)

async def afc():
    """The found frequency reaches the markers and our own transmission."""
    for mode, off in (("PSK125", 40), ("RTTY", 12), ("JTTY", 25)):
        a = app(); a.d.set({"mode": mode, "f": 1500 + off, "baud": 75})
        n = "CQ TEST DE SQ3MZM SQ3MZM TEST " * 3
        await a.d.send("ws", "u1", n); await a.d.tx_task
        s = b"".join(a.audio.out); a.d.set({"f": 1500}); a.d.open("ws"); await asyncio.sleep(0.1)
        s += bytes(96000)
        for i in range(0, len(s), 9600):
            a.audio.q.put_nowait(s[i:i + 9600]); await asyncio.sleep(0.04)
        await asyncio.sleep(0.6); a.d.close("ws")
        got = [m["f"] for m in a.hub.m if m["type"] == "digi_state"]
        ok(f"AFC {mode}: marker and transmit frequency follow", abs(a.d.cfg["f"] - 1500 - off) < 4 and a.d.tx_f() == a.d.cfg["f"] and got and got[-1] == a.d.cfg["f"], (a.d.cfg["f"], got))

async def everything(): await asyncio.gather(main(), afc())
asyncio.run(everything())
print("ALL OK" if not bad else f"FAILED: {bad}"); sys.exit(bool(bad))
