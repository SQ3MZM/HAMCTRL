"""When FT8/FT4 transmits: our period against the station's, late starts, the
last message chosen, early decodes, repeats. The real server code runs on a
simulated clock with a fake radio - nothing is transmitted.

Run: PYTHONIOENCODING=utf-8 python tests/test_ft8_timing.py   (a few seconds)
"""
import _root
import asyncio, heapq, queue, random, sys, time, types
from unittest.mock import AsyncMock, MagicMock
import numpy as np
import webapp, qso_engine, ft8_encoder, ft4_encoder
W = webapp.App
fails = 0
def ok(name, cond, info=""):
    global fails
    fails += not cond
    print(("OK    " if cond else "FAIL  ") + name + ("" if cond else f"  -> {info}"))

T0 = 1_800_000_000 // 30 * 30        # an even window starts here (period 1)
class Loop(asyncio.SelectorEventLoop):
    """Time jumps to the next timer instead of passing."""
    vt = 0.0
    def time(self): return self.vt
    def _run_once(self):
        while self._scheduled and self._scheduled[0]._cancelled:     # or select() would really wait for the next one
            heapq.heappop(self._scheduled)._scheduled = False; self._timer_cancelled_count -= 1
        if not self._ready and self._scheduled: self.vt = max(self.vt, self._scheduled[0]._when)
        super()._run_once()
    def run_in_executor(self, ex, fn, *a):
        f = self.create_future(); f.set_result(fn(*a)); return f

class Hub:
    _subs = {}
    def __init__(s): s.m = []
    async def broadcast(s, m, **k): s.m.append(m)
class Audio:
    tx_active = True; _tx_stream = None; bulk_tx = False; cfg = {}
    def __init__(s): s.fed = []; s._webrtc_pcm_queue = queue.Queue()
    def feed_tx_pcm(s, b): s.fed.append(b)
    def stop_tx(s): pass
class Rig:
    freq = 14074000; sim = True; ptt = False
    def __init__(s): s.log = []
    async def set_ptt(s, on): s.ptt = on; s.log.append((time.time() - T0, on))

def app(mode="FT8"):
    b = MagicMock(); b.hub, b.rig, b.audio, b.cfg = Hub(), Rig(), Audio(), {"audio": {}}
    b.radio_lock = {"user_id": "u1", "callsign": "SQ3MZM", "username": "x"}; b._user_has_lock = lambda u: True
    b.online_users = {"ws": {"user_id": "u1", "callsign": "SQ3MZM"}}; b.find_user_by_id = lambda u: {"locator": "JO72"}
    b._qso_engine = qso_engine.QsoEngine("SQ3MZM", "JO72"); b._grid_contest = lambda u: False
    b._auto_seq_enabled = b._ft8_operator_present = True; b._cq_calling = False; b._cq_task = None
    b._ft8_decode_mode, b._ft8_tx_period, b._ft8_tx_freq_hz, b._ft8_rx_freq_hz, b._ft8_tx_frozen = mode, 1, 1500, 1500, True
    b._autoqso_tx_seq, b._qso_period_locked, b._ft8_tx_abort, b._pre_pcm_cache, b._ft8_on_air = 0, False, False, None, None
    b._last_auto_tx_action = b._cq_decision_task = None; b._cq_candidates = {}; b._final_tx_seq = None; b._autoqso_uid = "u1"; b._can_control_radio = lambda *a: (True, ""); b._has_perm = lambda *a: True
    b._call_last_heard, b._ft8_early_open, b._ft8_tx_lock, b.VERBOSE = {}, False, asyncio.Lock(), False
    b._is_band_allowed = lambda *a: True; b._is_split_cross_band = AsyncMock(return_value=(False, "", ""))
    b._auto_band, b._auto_skip, b._fake_split_state, b._fake_split_enabled = None, set(), None, False; b._apply_fake_split_before_tx = AsyncMock(); b._restore_fake_split_after_tx = AsyncMock(); b._sync_ap_hints = AsyncMock()
    b._log_completed_auto_qso = AsyncMock(); b._process_tx_freeze_rx_follow = AsyncMock()
    b._cut_start = W._cut_start; b._format_report = W._format_report
    for m in ("_ft8_tx_sequence", "_ft8_tx_sequence_inner", "_reserve_tx_seq", "_period_from_epoch", "_period_for_call", "_send_auto_tx",
              "_dispatch_auto_reply", "_check_retry_or_giveup", "_process_auto_qso", "_decide_best_caller", "_stop_cq_calling", "_ft8_rx_loop", "_cq_calling_loop", "_auto_band_tick", "_auto_start_here", "_skip_partner", "_fake_split_plan"):
        setattr(b, m, types.MethodType(getattr(W, m), b))
    return b
class WS(str): send_json = AsyncMock()
ws = WS("ws")
async def at(t):
    d = T0 + t - time.time()
    assert d >= 0, (t, time.time() - T0)
    await asyncio.sleep(d)
async def press(b, to, rep, r=False, **k):
    await W._ws_msg(b, {"type": "ft8_tx", "callTo": to, "callDe": "SQ3MZM", "report": rep, "rFlag": r, **k}, ws, "operator"); await asyncio.sleep(0)
def sent(b): return [m["message"] for m in b.hub.m if m.get("is_tx")]
def on(b): return [round(t, 1) for t, x in b.rig.log if x]
def run(coro):
    l = Loop(); asyncio.set_event_loop(l); real = time.time; l.vt = 100.0; time.time = lambda: T0 + l.vt - 100.0
    try: return l.run_until_complete(asyncio.wait_for(coro, 1e6))
    finally:
        time.time = real
        left = asyncio.all_tasks(l); [t.cancel() for t in left]
        l.run_until_complete(asyncio.gather(*left, return_exceptions=True)); l.close()

async def periods():
    b = app()
    got = [b._period_from_epoch(T0 + t, 15.0) for t in (11.9, 13.3, 14.3, 15.2, 18.0)]; ok("FT8: heard in an even window, whenever decoded: period 2", got == [2] * 5, got)
    got = [b._period_from_epoch(T0 + 15 + t, 15.0) for t in (11.9, 14.3, 15.2)]; ok("FT8: heard in an odd window: period 1", got == [1] * 3, got)
    got = [b._period_from_epoch(T0 + t, 7.5) for t in (5.05, 6.0, 6.6, 7.7, 10.0)]; ok("FT4: the same", got == [2] * 5, got)
    for rep, r in (("JO72", False), ("-10", True), ("RRR", False), ("RR73", False), ("73", False)):
        res = []
        for heard, want in ((T0 + 12, 2), (T0 + 27, 1)):
            for before in (1, 2):
                b = app(); b._ft8_tx_period = before; b._call_last_heard["SP1A"] = heard; await press(b, "SP1A", rep, r); res.append(b._ft8_tx_period == want)
                b._autoqso_tx_seq += 1
        ok(f"macro '{rep}' as the first message: the period comes from the station", all(res), res)
    b = app(); b._ft8_tx_period = 2; await press(b, "SP9XX", "JO72"); ok("a station never heard: the period chosen by hand stays", b._ft8_tx_period == 2 and not b._qso_period_locked)

async def switch():
    b = app(); b._call_last_heard = {"SP1A": T0 + 12 - 60, "DL1B": T0 + 27 - 60}
    await press(b, "SP1A", "JO72"); await press(b, "DL1B", "JO72")
    ok("F2 to another station: the automation follows it", b._qso_engine.partner_call == "DL1B" and b._ft8_tx_period == 1, (b._qso_engine.partner_call, b._ft8_tx_period))
    await asyncio.sleep(40); ok("and only that call goes out", sent(b) == ["DL1B SQ3MZM JO72"], sent(b))
    b = app(); await press(b, "SP1A", "RR73"); ok("RR73 is not a locator: no new contact", b._qso_engine.state == "IDLE", b._qso_engine.state)
    base = int((time.time() - T0) // 30 + 1) * 30; await at(base + 14)
    b = app(); b._call_last_heard = {"SP1A": T0 + base + 12, "DL1B": T0 + base + 27 - 60}
    await press(b, "SP1A", "JO72"); await at(base + 31); n = b._last_auto_tx_action
    await press(b, "DL1B", "73"); await asyncio.sleep(0.5)
    ok("73 to a third station goes in ITS period, the contact in progress keeps its own", on(b) == [base + 15, base + 31] and b._ft8_tx_period == 2
       and b._qso_engine.partner_call == "SP1A" and b._last_auto_tx_action is n, (on(b), b._ft8_tx_period, base))

async def late():
    for mode, win, cap, enc in (("FT8", 15.0, 4.0, ft8_encoder.generate_tx_pcm48k), ("FT4", 7.5, 2.0, ft4_encoder.generate_tx_pcm48k_ft4)):
        full = enc("SP1A", "SQ3MZM", "JO72", False, base_freq_hz=1500)[0]
        for click, start in ((0.05, 0.05), (1.0, 1.0), (cap - .1, cap - .1), (cap + .1, 2 * win), (win + 1, 2 * win), (2 * win - .5, 2 * win)):
            base = int((time.time() - T0) // 30 + 2) * 30
            b = app(mode); b._call_last_heard["SP1A"] = T0 + base - 1; await at(base + click); await press(b, "SP1A", "JO72"); await asyncio.sleep(2 * win + 14)
            up = [t - base for t, x in b.rig.log if x]; down = [t - base for t, x in b.rig.log if not x]; pcm = b"".join(b.audio.fed)
            cut = start if start < win and start > .3 else 0; w0 = 0 if start < win else 2 * win; n = len(full) - len(pcm)
            whole = pcm[2000:] == full[-(len(pcm)) + 2000:]
            ok(f"{mode}, clicked {click:.2f} s into our window: starts at {start:.2f}, on the clock", len(up) == 1 and abs(up[0] - start) < .11 and abs(n / 96000 - cut) < .12
               and whole and down[0] - w0 < len(full) / 96000 + .6 and down[0] < w0 + win, (up, down, n / 96000, whole))
        b = app(mode); x = np.frombuffer(W._cut_start(full, 2.0), np.int16); ok(f"{mode}: the cut start fades in", x[0] == 0 and abs(x[:60]).max() < abs(x).max() / 10)

async def never_over_partner():
    r = random.Random(3); bad = []
    for k in range(150):
        mode = r.choice(("FT8", "FT4")); win = 15.0 if mode == "FT8" else 7.5; base = int((time.time() - T0) // 30 + 2) * 30
        par = r.randrange(2); b = app(mode); b._ft8_tx_period = r.choice((1, 2))
        b._call_last_heard["SP1A"] = T0 + base - 60 + par * win + (win * r.uniform(.68, 1.2)); t = 0
        for _ in range(r.randrange(1, 5)):
            t += r.uniform(0, 12); await at(base + t); await press(b, "SP1A", *r.choice((("JO72",), ("-10", True), ("RR73",), ("73",))))
        await asyncio.sleep(70)
        L = b.rig.log
        for (t1, x1), (t2, x2) in zip(L, L[1:]):
            if x1 and any(int(t // win) % 2 == par for t in np.arange(t1, t2, .1)): bad.append((mode, par, t1 - base, t2 - base))
        if not any(x for _, x in L): bad.append("silent")
    ok("150 random sequences of clicks: never on top of the station, never lost", not bad, bad[:4])

async def newest():
    b = app(); b._call_last_heard["SP1A"] = T0 + 12; await at(20)
    for m in ("JO72", "JO72", "RR73"): await press(b, "SP1A", m); await asyncio.sleep(1)
    await asyncio.sleep(100); ok("three presses while waiting: only the last goes out, once", sent(b) == ["SP1A SQ3MZM RR73"], sent(b))
    base = int((time.time() - T0) // 30 + 2) * 30; b = app(); b._call_last_heard["SP1A"] = T0 + base + 12
    await at(base + 16); await press(b, "SP1A", "JO72"); await asyncio.sleep(3); await press(b, "SP1A", "JO72"); await asyncio.sleep(60)
    ok("the same macro pressed again during the transmission: not repeated", len(sent(b)) == 1, sent(b))
    base = int((time.time() - T0) // 30 + 2) * 30; b = app(); b._call_last_heard["SP1A"] = T0 + base + 12
    await at(base + 16); await press(b, "SP1A", "JO72"); await asyncio.sleep(3); await press(b, "SP1A", "-10", True); await asyncio.sleep(60)
    ok("another macro during the transmission: in our next window", on(b) == [base + 16, base + 45] and sent(b)[1] == "SP1A SQ3MZM R-10", (on(b), base, sent(b)))
    base = int((time.time() - T0) // 30 + 2) * 30; b = app(); b._call_last_heard["SP1A"] = T0 + base + 12; await at(base + 25)
    b._qso_engine.start_qso("SP1A"); await b._send_auto_tx({"call_to": "SP1A", "call_de": "SQ3MZM", "report_or_grid": "-10", "r_flag": False}); await press(b, "SP1A", "-10", True); await asyncio.sleep(40)
    pcm = b"".join(b.audio.fed); want = ft8_encoder.generate_tx_pcm48k("SP1A", "SQ3MZM", "-10", True, base_freq_hz=1500)[0]
    ok("a report replaced by the same one with R: the sound is the new one", sent(b) == ["SP1A SQ3MZM R-10"] and pcm[-90000:] == want[-90000:], sent(b))

class Rx:
    """Feeds decodes to the real receive loop at given times."""
    ft8_rx_enabled = True
    def __init__(s, items): s.q = sorted(items, key=lambda x: x[0])
    async def ft8_get_decode(s):
        await asyncio.sleep(.02)
        return s.q.pop(0)[1] if s.q and time.time() - T0 >= s.q[0][0] else None
def dec(msg, early=False, snr=-10):
    p = msg.split(); return {"type": "wsjtx_decode", "message": msg, "call_to": p[0], "call_de": p[1], "report_or_grid": p[2], "snr": snr, "deltaTime": 0, "deltaFreq": 1500,
                             "mode": "FT8", "timeStr": "000000", "msgType": "std", "early": early}
def stats(n): return {"type": "decode_stats", "decode_elapsed_s": .2, "n_results": n}

async def replies():
    # late call at 3 s of our window; partner silent, others heard early; then he answers only in the second decode
    base = 60; items = []
    for k in range(1, 4):                       # his windows: 90, 120, 150
        w = base + 30 * k; items += [(w + 11.9, dec("CQ DL1B JO31", True)), (w + 14.3, stats(1))]
    items[-1:] = [(base + 90 + 14.3, dec("SQ3MZM SP1A -07")), (base + 90 + 14.4, stats(2))]
    b = app(); b._call_last_heard["SP1A"] = T0 + base + 12; attach(b, Rx(items))
    task = asyncio.create_task(b._ft8_rx_loop()); await at(base + 18); await press(b, "SP1A", "JO72"); await at(base + 135)
    # 78 = 18 s after the start: 3 s into our window of 75..90, then 105, 135
    ok("a late call is repeated every 30 s, also when only others were decoded", on(b)[:3] == [base + 18, base + 45, base + 75], (on(b), base))
    n = b._qso_engine.retry_count; await at(base + 170); task.cancel()
    ok("his answer from the second decode wins over the repeat", sent(b) == ["SP1A SQ3MZM JO72"] * 3 + ["SP1A SQ3MZM R-10"] and on(b)[3] == base + 105, (sent(b), on(b)))

async def after_log():
    base = int((time.time() - T0) // 30 + 2) * 30; b = app(); logged = []
    async def log(m): logged.append(b._qso_engine.partner_call); b._qso_engine.abort_qso()     # as the real one ends
    b._log_completed_auto_qso = log; b._call_last_heard["SP1A"] = T0 + base - 18
    attach(b, Rx([(base + 30 * k + 14.2, dec("SQ3MZM SP1A " + r)) for k, r in enumerate(("R-12", "R-12", "R-12", "73"))]))
    b._qso_engine.start_qso("SP1A"); b._qso_engine.partner_report_sent = "-05"
    task = asyncio.create_task(b._ft8_rx_loop()); await at(base + 140); task.cancel()
    ok("contact already logged, he still repeats his report: RR73 again each time, silence after 73",
       sent(b) == ["SP1A SQ3MZM RR73"] * 3 and on(b) == [base + 15, base + 45, base + 75], (sent(b), on(b), base, logged))

async def closing():
    """The last message of a contact goes out before anybody else is answered."""
    def start(items, state="-05"):
        base = int((time.time() - T0) // 30 + 2) * 30; b = app()
        async def log(m): b._qso_engine.abort_qso()
        b._log_completed_auto_qso = log; b._call_last_heard["SP1A"] = T0 + base - 18
        attach(b, Rx([(base + t, d) for t, d in items])); b._qso_engine.start_qso("SP1A"); b._qso_engine.partner_report_sent = state
        return base, b, asyncio.create_task(b._ft8_rx_loop())
    webapp.qso_db.worked_before = lambda uid, call: {"worked": False}
    want = ["SP1A SQ3MZM RR73", "DL1B SQ3MZM -10"]
    for name, items in (("together", [(14.2, dec("SQ3MZM SP1A R-12")), (14.25, dec("SQ3MZM DL1B JO31")), (14.3, stats(2))]),
                        ("both early", [(11.9, dec("SQ3MZM SP1A R-12", True)), (12, dec("SQ3MZM DL1B JO31", True)), (14.3, stats(2))]),
                        ("decoded in our window", [(15.8, dec("SQ3MZM SP1A R-12")), (15.9, dec("SQ3MZM DL1B JO31")), (16, stats(2))])):
        base, b, task = start(items); await at(base + 74); task.cancel()
        ok(f"another station calls with his last report ({name}): RR73 first, then the other", sent(b)[:2] == want and abs(on(b)[0] - base - 15) < 1.5 and on(b)[1] == base + 45, (sent(b), on(b), base))
    again = [(14.2, dec("SQ3MZM SP1A R-12")), (14.25, dec("SQ3MZM DL1B JO31")), (14.3, stats(2)), (44.2, dec("SQ3MZM DL1B JO31")), (44.3, stats(1)), (74.2, dec("SQ3MZM DL1B R-03")), (74.3, stats(1))]
    base, b, task = start(again); await at(base + 100); task.cancel()
    ok("the other one calls again meanwhile: one answer, then his RR73", sent(b) == want + ["DL1B SQ3MZM RR73"] and on(b) == [base + 15, base + 45, base + 75], (sent(b), on(b), base))
    base, b, task = start([(14.2, dec("SQ3MZM SP1A RR73")), (14.25, dec("SQ3MZM DL1B JO31")), (14.3, stats(2))]); await at(base + 74); task.cancel()
    ok("the same with our 73", sent(b)[:2] == ["SP1A SQ3MZM 73", want[1]], (sent(b), on(b), base))
    for t in (14.8, 20):
        base, b, task = start(again[:3]); await at(base + t); await W._ws_msg(b, {"type": "ft8_tx_stop"}, ws, "operator"); n = len(sent(b)); await asyncio.sleep(70); task.cancel()
        ok(f"STOP TX {'before' if t < 15 else 'during'} the RR73: the waiting station is not answered either", len(sent(b)) == n and b._qso_engine.partner_call is None, (sent(b), on(b), base))
    base, b, task = start(again[:3]); await at(base + 14.9); b._call_last_heard["F5XX"] = T0 + base + 14; await press(b, "F5XX", "JO72"); await asyncio.sleep(50); task.cancel()
    ok("a station chosen by hand at that moment wins", b._qso_engine.partner_call == "F5XX" and "DL1B SQ3MZM -10" not in sent(b), (sent(b), on(b), base))

async def callers():
    base = int((time.time() - T0) // 30 + 2) * 30
    b = app(); attach(b, Rx([(base + 11.9, dec("SQ3MZM DL1B JO31", True, -20)), (base + 14.2, dec("SQ3MZM OK1AA JN79", False, 5)), (base + 14.3, stats(2))]))
    webapp.qso_db.worked_before = lambda uid, call: {"worked": call == "DL1B"}
    task = asyncio.create_task(b._ft8_rx_loop()); await at(base + 40); task.cancel()
    ok("two callers, one decoded early: the choice waits for both, the reply is on time", sent(b) == ["OK1AA SQ3MZM +05"] and on(b) == [base + 15], (sent(b), on(b), base))

async def stopped():
    """A message waiting behind a transmission must not outlive a stop."""
    async def stop(b): await W._ws_msg(b, {"type": "ft8_tx_stop"}, ws, "operator")
    async def swr(b): await W._swr_trip(b, 5.0)
    async def qsy(b): await W._ws_msg(b, {"type": "ft8_qsy", "freq": 7074000}, ws, "operator")
    for name, do in (("STOP TX", stop), ("SWR protection", swr), ("change of band", qsy)):
        base = int((time.time() - T0) // 30 + 2) * 30; b = app(); b._auto_seq_enabled = False; b._call_last_heard["SP1A"] = T0 + base + 12
        b._vfo_guard = AsyncMock(return_value=True); b._can_control_radio = lambda *a: (True, ''); b._admin_alert = AsyncMock(); b._SWR_TRIP = 3.0
        await at(base + 16); await press(b, "SP1A", "JO72"); await asyncio.sleep(3); await press(b, "SP1A", "-10", True); await asyncio.sleep(1)
        await do(b); await asyncio.sleep(90)
        ok(f"{name}: the message waiting for its turn is dropped too", on(b) == [base + 16], (on(b), base))
    base = int((time.time() - T0) // 30 + 2) * 30; b = app(); b._call_last_heard["SP1A"] = T0 + base - 18
    await at(base + 3); await press(b, "SP1A", "JO72"); await asyncio.sleep(1); await stop(b); n = len(b.rig.log); await b.rig.set_ptt(True); await asyncio.sleep(40)
    ok("a dropped message does not cut a voice transmission", b.rig.log[n:] == b.rig.log[n:n + 1], b.rig.log[n:])
    band = lambda hz: "20m" if hz > 1e7 else "40m"
    for name, change in (("VFO moved to another band", lambda b: setattr(b.rig, "freq", 7074000)), ("split across bands switched on", lambda b: (setattr(b.rig, "split", True), setattr(b.rig, "freq_b", 7074000))),
                         ("band blocked by the admin", lambda b: setattr(b, "_is_band_allowed", lambda *a: False))):
        base = int((time.time() - T0) // 30 + 2) * 30; b = app(); b._call_last_heard["SP1A"] = T0 + base - 18; b._get_band_for_freq = band
        await at(base + 3); await press(b, "SP1A", "JO72"); await asyncio.sleep(5); change(b); await asyncio.sleep(20)
        ok(f"{name} while waiting for the window: nothing is sent", on(b) == [], (on(b), base))

async def click(b, call, msg, ep): await W._ws_msg(b, {"type": "ft8_start_auto_qso", "callDe": call, "message": msg, "recvEpoch": ep, "snr": -10}, ws, "operator")
def real_log(b):
    rows = []; b._log_completed_auto_qso = types.MethodType(W._log_completed_auto_qso, b); b._contest_fill = lambda *a: None; b._send_user = AsyncMock(); b._upload_qso = lambda *a: None
    b._call_grid_cache = {}; webapp.qso_db.add_qso = lambda u, q: (rows.append(q), dict(q))[1]; return rows
def bands(b): b._get_band_for_freq = lambda hz: "20m" if hz > 1e7 else "40m"
def soon(): return int((time.time() - T0) // 30 + 2) * 30

async def clicked_end():
    webapp.qso_db.worked_before = lambda u, c: {"worked": False}
    for m, want in (("R-12", "RR73"), ("RR73", "73")):
        base = soon(); b = app(); rows = real_log(b); await at(base + 14.5); attach(b, Rx([(base + 44.2, dec("SQ3MZM DL1B JO31")), (base + 44.3, stats(1))]))
        t = asyncio.create_task(b._ft8_rx_loop()); await click(b, "SP1A", "SQ3MZM SP1A " + m, T0 + base + 14.2); await at(base + 58); t.cancel()
        ok(f"'{m}' clicked: answered, logged, and the next caller is answered", sent(b) == ["SP1A SQ3MZM " + want, "DL1B SQ3MZM -10"] and [r["call"] for r in rows] == ["SP1A"], (sent(b), rows))

async def other_band():
    for name, cq in (("CQ", True), ("call", False)):
        base = soon(); b = app(); bands(b); b._call_last_heard["SP1A"] = T0 + base + 14; fr = []; key = b.rig.set_ptt
        async def ptt(on): (fr.append(b.rig.freq) if on else None); await key(on)
        b.rig.set_ptt = ptt; attach(b, Rx([(base + 15 * k + 14.3, stats(1)) for k in range(1, 12)])); t = [asyncio.create_task(b._ft8_rx_loop()), asyncio.create_task(ticks(b))]
        await at(base + 14.6); await press(b, "CQ" if cq else "SP1A", "JO72"); await at(base + 35); b.rig.freq = 14090000; await at(base + 80); n = len(fr); b.rig.freq = 7074000; await at(base + 170)
        ok(f"{name}: goes on after tuning within the band, ends on another band", n >= 2 and 14090000 in fr and 7074000 not in fr and not b._cq_calling and b._qso_engine.state == "IDLE", (fr, n))
        await press(b, "CQ", "JO72"); await asyncio.sleep(40); ok(f"{name}: started again there, it works", 7074000 in fr and b._cq_calling, fr); b._stop_cq_calling(); [x.cancel() for x in t]
async def ticks(b):
    while True: await asyncio.sleep(.5); await b._auto_band_tick()

async def given_up():
    webapp.qso_db.worked_before = lambda u, c: {"worked": False}
    base = soon(); b = app(); b._call_last_heard["SP1A"] = T0 + base + 14; real_log(b)
    attach(b, Rx([(base + 30 * k + 14.2, dec("SQ3MZM SP1A -10")) for k in range(1, 5)] + [(base + 104.25, dec("SQ3MZM DL1B JO31")), (base + 104.3, stats(2))]))
    t = asyncio.create_task(b._ft8_rx_loop()); await at(base + 14.6); await press(b, "SP1A", "JO72"); await at(base + 50); await W._ws_msg(b, {"type": "ft8_tx_stop"}, ws, "operator"); n = len(sent(b)); await at(base + 118)
    ok("STOP TX: that station is not answered by itself, another one is", sent(b)[n:] == ["DL1B SQ3MZM -10"], sent(b)[n:])
    b._qso_engine.abort_qso(); await click(b, "SP1A", "SQ3MZM SP1A -10", T0 + base + 104.2); ok("clicked, it is worked again", b._qso_engine.partner_call == "SP1A" and not b._auto_skip); t.cancel()
    base = soon(); b = app(); attach(b, Rx([(base + 44.2, dec("SQ3MZM SP1A JO90")), (base + 44.3, stats(1))])); t = asyncio.create_task(b._ft8_rx_loop())
    await at(base + 1); await press(b, "CQ", "JO72"); await at(base + 5); await W._ws_msg(b, {"type": "ft8_tx_stop"}, ws, "operator"); await at(base + 60); t.cancel()
    ok("CQ stopped, then somebody calls: answered", sent(b)[1:] == ["SP1A SQ3MZM -10"], sent(b))

async def quiet():
    base = soon(); b = app(); b._call_last_heard["SP1A"] = T0 + base + 14; attach(b, Rx([(base + 15 * k + 14.3, stats(0)) for k in range(1, 16)]))
    t = asyncio.create_task(b._ft8_rx_loop()); await at(base + 14.6); await press(b, "SP1A", "JO72"); await at(base + 239); t.cancel()
    ok("nothing decoded at all: repeated every 30 s, then given up", len(sent(b)) == 5 and [round(x - on(b)[0]) for x in on(b)] == [0, 30, 60, 90, 120] and b._qso_engine.state == "IDLE", (on(b), b._qso_engine.state))

async def odd_calls():
    webapp.qso_db.worked_before = lambda u, c: {"worked": False}
    base = soon(); b = app(); real_log(b); attach(b, Rx([(base + 14.2, dec("SQ3MZM <...> -12")), (base + 14.3, stats(1)), (base + 44.2, dict(dec("<SQ3MZM> PJ4/K1ABC x"), message="<SQ3MZM> PJ4/K1ABC", report_or_grid="")), (base + 44.3, stats(1)), (base + 74.2, dec("SQ3MZM <PJ4/K1ABC> R-07")), (base + 74.3, stats(1))]))
    t = asyncio.create_task(b._ft8_rx_loop()); await at(base + 100); t.cancel()
    ok("an unknown '<...>' is not called, PJ4/K1ABC is worked", sent(b) == ["PJ4/K1ABC SQ3MZM -10", "PJ4/K1ABC SQ3MZM RR73"], sent(b))

async def markers():
    b = app(); b._ft8_tx_frozen = False; follow = types.MethodType(W._process_tx_freeze_rx_follow, b); b._qso_engine.start_qso("SP1A")
    await follow(dict(dec("SQ3MZM DL1B JO31"), deltaFreq=2200)); a = (b._ft8_tx_freq_hz, b._ft8_rx_freq_hz); await follow(dict(dec("SQ3MZM SP1A -10"), deltaFreq=1700))
    ok("during a contact another caller does not move the markers, the partner does", a == (1500, 1500) and b._ft8_tx_freq_hz == b._ft8_rx_freq_hz == 1700, (a, b._ft8_tx_freq_hz))

async def fake_split():
    for refuse in (False, True):
        base = soon(); b = app(); b._fake_split_enabled = True; b._ft8_tx_freq_hz = 2600; b.rig.sim = False; moves = []; b._compute_fake_split = W._compute_fake_split
        async def sf(hz):
            moves.append((round(time.time() - T0 - base, 1), hz)); b.rig.freq = hz if not refuse else b.rig.freq; return not refuse
        b.rig.set_freq = sf
        for m in ("_fake_split_plan", "_apply_fake_split_before_tx", "_restore_fake_split_after_tx"): setattr(b, m, types.MethodType(getattr(W, m), b))
        await at(base + 17); await press(b, "CQ", "JO72"); await at(base + 45); b._stop_cq_calling(); pcm = b"".join(b.audio.fed)
        if refuse: ok("Fake Split refused by the radio: nothing is sent, said once", not on(b) and b.rig.freq == 14074000 and len([m for m in b.hub.m if m["type"] == "toast"]) == 1 and not b._cq_calling, (on(b), moves)); continue
        want = ft8_encoder.generate_tx_pcm48k("CQ", "SQ3MZM", "JO72", False, base_freq_hz=1600)[0]
        ok("Fake Split: the VFO moves just before PTT and comes back after it", len(moves) == 2 and 29.7 <= moves[0][0] <= 30 and moves[0][1] == 14075000 and moves[1][1] == 14074000 and on(b) == [base + 30], (moves, on(b)))
        ok("and the audio belongs to the moved VFO", pcm[-90000:] == want[-90000:] and b._ft8_tx_freq_hz == 2600)

async def cq_loop():
    b = app(); b._is_band_allowed = lambda *a: False; await press(b, "CQ", "JO72"); await asyncio.sleep(10); n = len([m for m in b.hub.m if m["type"] == "toast"])
    ok("CQ where it is not allowed: said once, and it ends", n == 1 and not b._cq_calling and b._cq_task is None, n)
    base = soon(); b = app(); await at(base + 1); await press(b, "CQ", "JO72"); await at(base + 5); await W._ws_msg(b, {"type": "ft8_tx_stop"}, ws, "operator"); await at(base + 7); await press(b, "CQ", "JO72"); await at(base + 100)
    ok("CQ stopped and started again in the same window: it calls", len(sent(b)) >= 3 and b._cq_calling, (sent(b), on(b))); b._stop_cq_calling()
    base = soon(); b = app(); await at(base + 1); await press(b, "CQ", "JO72"); await at(base + 32); await click(b, "SP1A", "CQ SP1A JO90", T0 + base + 29); await at(base + 100)
    ok("a station clicked during CQ: the loop leaves nothing behind", b._cq_task is None and not b._cq_calling and "SP1A SQ3MZM JO72" in sent(b), sent(b))

async def hand_report():
    base = soon(); b = app(); rows = real_log(b); b._call_last_heard["SP1A"] = T0 + base + 14; attach(b, Rx([(base + 44.2, dec("SQ3MZM SP1A RR73", snr=-3)), (base + 44.3, stats(1))])); t = asyncio.create_task(b._ft8_rx_loop())
    b._qso_engine.start_qso("SP1A"); await at(base + 14.6); await press(b, "SP1A", "-15", True); await at(base + 70); t.cancel(); ok("report chosen by hand is the one logged", [r["rst_sent"] for r in rows] == ["-15"], rows)
    base = soon(); b = app(); b._call_last_heard["KH7Z"] = T0 + base + 14; await at(base + 14.2); await press(b, "KH7Z", "R-13", isHound=True, audioFreq=400); await at(base + 30); await press(b, "KH7Z", "R-13", isHound=True, audioFreq=700)
    await at(base + 44); n = len(sent(b)); await W._ws_msg(b, {"type": "ft8_tx_stop", "hound": True}, ws, "operator"); await at(base + 100); ok("Hound finished: its waiting message is dropped", n == 1 and len(sent(b)) == 1, sent(b))

def attach(b, rx): b.rust_audio = rx; b._ft8_rx_enabled = True

for c in (periods, switch, late, never_over_partner, newest, replies, after_log, closing, callers, stopped, clicked_end, other_band, given_up, quiet, odd_calls, markers, fake_split, cq_loop, hand_report):
    try: run(c())
    except Exception as e:
        import traceback; ok(c.__name__, False, "".join(traceback.format_exc()[-900:]))
print("ALL OK" if not fails else f"FAILED: {fails}"); sys.exit(bool(fails))
