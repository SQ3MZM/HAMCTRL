"""The pages must show what the radio really does. The real CI-V driver and
message handlers run against an emulated IC-7300 - nothing is transmitted.

Run: PYTHONIOENCODING=utf-8 python tests/test_rig_sync.py   (about 20 s)
"""
import _root
import asyncio, sys, threading, time, types
from unittest.mock import AsyncMock, MagicMock
import webapp, civ, rigcat, qso_db
W = webapp.App
fails = 0
def check(name, ok, info=""):
    global fails
    fails += not ok
    print(("OK  " if ok else "FAIL"), name, info if not ok else "", flush=True)

class Radio:
    """freq[0]=VFO A, [1]=VFO B"""
    def __init__(s):
        s.f=[14074000,14200000]; s.sel=0; s.m=[(1,1),(1,1)]; s.data=0; s.split=0; s.ptt=0; s.pre=0; s.att=0; s.tun=0; s.fn={}; s.lv={}; s.off=False
        s.q=bytearray(); s.l=threading.Lock(); s.mute=set(); s.ng=set(); s.dtr=s.rts=False; s.log=[]
    def out(s,p,to=0xE0):
        with s.l: s.q+=bytes([0xFE,0xFE,to,0x94])+p+b"\xfd"
    def read(s,n):
        for _ in range(5):
            with s.l:
                if s.q: d=bytes(s.q[:n]); del s.q[:n]; return d
            time.sleep(.004)
        return b""
    def write(s,fr):
        if s.off: return
        i=fr.find(b"\xfe\xfe\x94"); p=fr[i+4:-1]; c=p[0]; d=p[1:]; ok=lambda:s.out(b"\xfb"); ng=lambda:s.out(b"\xfa")
        if len(d)>0 and c not in(0x15,0x14,0x27): s.log.append(p.hex())
        if c in s.mute and d: return
        if c in s.ng and d: return ng()
        F=civ.freq_to_bcd
        if c==3: s.out(b"\x03"+F(s.f[s.sel]))
        elif c==5:
            if s.ptt: return ng()
            s.f[s.sel]=civ.bcd_to_freq(d); ok()
        elif c==4: s.out(bytes([4,*s.m[s.sel]]))
        elif c==6:
            if s.ptt: return ng()
            s.m[s.sel]=(d[0],d[1]); ok()
        elif c==0x25:
            k=s.sel^d[0]
            if len(d)>1: s.f[k]=civ.bcd_to_freq(d[1:]); ok()
            else: s.out(bytes([0x25,d[0]])+F(s.f[k]))
        elif c==7:
            if s.ptt: return ng()
            if d[0]<2: s.sel=d[0]
            elif d[0]==0xB0: s.f.reverse(); s.m.reverse()
            elif d[0]==0xA0: s.f[1-s.sel]=s.f[s.sel]; s.m[1-s.sel]=s.m[s.sel]
            ok()
        elif c==0x0F:
            if d: s.split=d[0]; ok()
            else: s.out(bytes([0x0F,s.split]))
        elif c==0x1C:
            if d[0]==0:
                if len(d)>1: s.ptt=d[1]; ok()
                else: s.out(bytes([0x1C,0,s.ptt]))
            elif len(d)>1: s.tun=d[1]; ok()
            else: s.out(bytes([0x1C,1,s.tun]))
        elif c==0x1A and d[0]==6:
            if len(d)>1: s.data=d[1]; ok()
            else: s.out(bytes([0x1A,6,s.data,1]))
        elif c==0x1A and d[0]==3 and len(d)==1: s.out(b"\x1a\x03\x36")
        elif c==0x16:
            if len(d)>1: s.fn[d[0]]=d[1]; ok()
            else: s.out(bytes([0x16,d[0],s.fn.get(d[0],0)]))
        elif c==0x11:
            if d: s.att=d[0]; ok()
            else: s.out(bytes([0x11,s.att]))
        elif c==0x14:
            if len(d)>1: s.lv[d[0]]=d[1:]; ok()
            else: s.out(bytes([0x14,d[0]])+s.lv.get(d[0],b"\x01\x28"))
        elif c==0x15: s.out(bytes([0x15,d[0],0,0x50]))
        else: ok()
    def close(s): pass
    def reset_input_buffer(s): pass
    reset_output_buffer=flush=reset_input_buffer

RADIOS = {}
civ.HAS_SERIAL = True
civ.serial = types.SimpleNamespace(Serial=lambda port, *a, **k: RADIOS[port])

async def up(port):
    """A connected radio, the application around it and one page that holds the TRX."""
    R = RADIOS[port] = Radio()
    b = MagicMock(); b.sent = []
    cfg = {"rigs": [{"id": "1", "model": "3073", "port": port, "speed": 115200}]}
    async def bc(m, skip=None, **k): b.sent.append((m, skip is not None))
    b.hub.broadcast = bc; b.hub.broadcast_sync = lambda m, **k: b.sent.append((m, False)); b.hub._loop = None
    b.rig = civ.CivRig(cfg, lambda m: W._rig_bcast(b, m), log=lambda *a: None)
    await b.rig.connect(cfg)
    for m in ("_rig_set", "_vfo_guard", "_vfo_refused", "_get_band_for_freq", "_is_split_cross_band", "_handle_rig_action", "_handle_rig_slider"):
        setattr(b, m, types.MethodType(getattr(W, m), b))
    b._hz = W._hz
    b._can_control_radio = lambda *a: (True, ""); b._has_perm = b._feature_allowed = lambda *a: True; b._is_band_allowed = lambda *a: True
    b._dynamic_allowed = AsyncMock(return_value=True); b._start_tx_watchdog = AsyncMock(); b._verify_radio_awake_and_start_scope = AsyncMock()
    b._rig_power_on = True; b._cw_tx_busy = False; b._cw_until = 0.0; b._vfo_refused_toast_at = 0; b._ptt_owner = None; b.cfg = {}; b.audio._webrtc_pcm_queue = None; b.audio.tx_active = False
    b.ws = MagicMock(); b.ws.send_json = AsyncMock()
    b.online_users = {b.ws: {"user_id": "u", "username": "u"}}
    b.say = lambda **m: W._ws_msg(b, m, b.ws, "operator")
    b.got = lambda t: [m for m, _ in b.sent if m.get("type") == t]
    b.told = lambda txt: any(txt in str(c.args[0].get("msg", "")) for c in b.ws.send_json.await_args_list)
    await asyncio.sleep(2)
    return R, b.rig, b

async def t_mode():
    R, rig, b = await up("P1")
    for want, mode, data in (("PKTLSB", 0, 1), ("PKTUSB", 1, 1), ("CW-R", 7, 0), ("USB-D", 1, 1), ("LSB", 0, 0)):
        await b.say(type="mode", mode=want)
        check(f"mode {want} reaches the radio", (R.m[0][0], R.data) == (mode, data), (R.m[0], R.data))
    await b.say(type="mode", mode="FOO"); check("an unknown mode changes nothing and is reported", rig.mode == "LSB" and R.m[0][0] == 0 and b.told("FOO"))
    R.ng.add(6); b.sent.clear(); await b.say(type="mode", mode="CW", filterNum=3)
    check("refused mode: everybody gets the real one", rig.mode == "LSB" and rig.filter_num != 3 and b.told("CW") and [(m["mode"], s) for m, s in b.sent if m["type"] == "mode"] == [("LSB", False)], b.sent)

async def t_freq():
    R, rig, b = await up("P2")
    for v in ("abc", None, -5, 0, 5, 1e15, [1], float("nan")):
        await b.say(type="freq", freq=v); await b.say(type="freqB", freqB=v)
    check("nonsense frequencies are ignored", rig.freq == R.f[0] == 14074000 and rig.freq_b == R.f[1] == 14200000)
    R.f[1] = 14200000; await b.say(type="split", split=True, freqB=14250000); await asyncio.sleep(.1)
    check("split: the radio gets the VFO B seen on the page", R.split == 1 and rig.split and R.f[1] == rig.freq_b == 14250000)
    R.ptt = 1; rig.ptt = True; await b.say(type="freq", freq=14090000); await asyncio.sleep(1.1); b.ws.send_json.reset_mock()
    await b.say(type="freq_get"); check("a page can ask for the real frequency", b.ws.send_json.await_args.args[0] == {"type": "freq", "freq": 14074000}, b.ws.send_json.await_args)

async def t_switches():
    R, rig, b = await up("P3")
    R.fn[0x46] = 1; await asyncio.sleep(7)
    check("VOX switched on at the radio is announced", {"type": "func_state", "id": "func_vox", "value": True} in b.got("func_state"), b.got("func_state"))
    caps = await rig.get_capabilities(); check("a new page gets the switches too", [a["id"] for a in caps["actions"] if a.get("on")] == ["func_vox"])
    b.sent.clear(); await b.say(type="rig_action", id="func_nb", value=True)
    check("NB from a page reaches everybody", R.fn[0x22] == 1 and b.got("func_state")[-1:] == [{"type": "func_state", "id": "func_nb", "value": True}])
    for name, sub, msg in (("P.AMP", 0x16, dict(type="preamp", value=2)), ("ATT", 0x11, dict(type="attenuator", value=True)), ("TUNER", 0x1C, dict(type="tuner", value=True))):
        await b.say(**msg); ok = b.got(msg["type"])[-1]["value"] == msg["value"]
        R.ng.add(sub); await b.say(**{**msg, "value": 0}); check(f"{name}: accepted, then a refusal is reported", ok and b.told(name) and b.got(msg["type"])[-1]["value"] == msg["value"])
    R.ng.add(0x16); await b.say(type="rig_action", id="func_nb", value=False); check("refused NB: the button goes back", b.got("func_state")[-1]["value"] is True and b.told("NB"))
    await b.say(type="rig_slider", id="level_rfpower", value=.5); R.ng.add(0x14); b.sent.clear(); await b.say(type="rig_slider", id="level_rfpower", value=.9)
    check("refused slider: nobody is shown the new value", not b.got("rig_slider_ack") and abs(rig.level_values["RFPOWER"] - .5) < .01 and b.told("RFPOWER"))

async def t_ptt():
    R, rig, b = await up("P4")
    R.ng.add(0x1C); await b.say(type="ptt", ptt=True)
    check("PTT not confirmed: reported, off, and OFF is still to be sent", not rig.ptt and b._ptt_owner is None and rig.ptt_off_pending and b.told("nie potwierdzi"))
    R.ng.clear(); await b.say(type="freq", freq=14090000); await b.say(type="ptt", ptt=True)
    check("PTT right after tuning", R.ptt == 1 and rig.ptt)
    await b.say(type="ptt", ptt=False); check("PTT off", R.ptt == 0 and not rig.ptt and not rig.ptt_off_pending)

async def t_power():
    R, rig, b = await up("P5")
    R.off = True; await asyncio.sleep(7.5)
    check("switched off at the front panel: the pages know", not b._rig_power_on and rig._disconnected_since and {"type": "power_state", "value": False} in b.got("power_state"))
    b.hub._loop = asyncio.get_running_loop(); R.off = False; R.f[0] = 7050000; await asyncio.sleep(5)
    check("switched on again: reading resumes", b._rig_power_on and rig._disconnected_since is None and rig.freq == 7050000 and b._verify_radio_awake_and_start_scope.await_count == 1, (rig.freq, rig._disconnected_since))

async def t_panel():
    R, rig, b = await up("P6")
    await b.say(type="rig_action", id="power_toggle", value=False); rig._probe_at = time.time() + 1; R.f[0] = 7060000; await asyncio.sleep(3.5)
    check("off from the page, on at the front panel: reading resumes", rig.powered and rig.freq == 7060000, (rig.powered, rig.freq))
    b.sent.clear(); await b.say(type="vfo_op", op="swap"); check("A/B swapped once", R.f == [14200000, 7060000], R.f)

async def t_hamlib():
    r = rigcat.RigCAT(); r.sim = False; r.connected = True; r._POLL_S = .01; log = []; r.dead = False; r.spl = "0"
    async def cmd(c, timeout=0):
        log.append(c)
        if r.dead: raise asyncio.TimeoutError()
        return {"f": "7010000", "m": "USB\n2400", "l STRENGTH": "0", "s": r.spl + "\nVFOB"}.get(c, "")
    r._cmd = cmd; r.freq, r.freq_b = 7010000, 7020000
    await r.set_vfo("VFOB"); check("Hamlib: VFO B selected", (r.vfo, r.freq, r.freq_b) == ("VFOB", 7020000, 7010000))
    log.clear(); await r.set_freq_b(7030000); check("Hamlib: the other VFO is set, the selected one returns", log == ["V VFOA", "F 7030000", "V VFOB"], log)
    await r.vfo_equalize(); check("Hamlib: A=B", r.freq_b == r.freq)
    r.spl = "1"; t = asyncio.ensure_future(r._poll_loop()); await asyncio.sleep(.6); check("Hamlib: split read", r.split)
    r.dead = True; await asyncio.sleep(.4); a = r._disconnected_since; r.dead = False; await asyncio.sleep(.3)
    check("Hamlib: a lost radio is announced, and its return", a and r._disconnected_since is None); r.connected = False; await t
    n = []; r = rigcat.RigCAT()
    async def once(c, t): raise IOError("RPRT -11")
    async def respawn(): n.append(1); return True
    r._cmd_once = once; r._respawn_rigctld = respawn
    try: await r._cmd("l ALC")
    except IOError: pass
    check("Hamlib: a refused command doesn't restart rigctld", not n)

def t_adif():
    got = [qso_db.adif_mode(m) for m in ("CW-R", "RTTY-R", "USB-D", "LSB", "PKTLSB", "FT8", "PSK31", "CW")]
    check("ADIF knows no reversed or DATA modes", got == [("CW", ""), ("RTTY", ""), ("SSB", "USB"), ("SSB", "LSB"), ("SSB", "LSB"), ("FT8", ""), ("PSK", "PSK31"), ("CW", "")], got)

async def main():
    await asyncio.gather(t_mode(), t_freq(), t_switches(), t_ptt(), t_power(), t_panel(), t_hamlib())

asyncio.run(main()); t_adif()
print("FAILED" if fails else "ALL OK", fails)
sys.stdout.flush(); import os; os._exit(bool(fails))
