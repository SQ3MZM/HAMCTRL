#!/usr/bin/env python3
"""Rotator, relays, DX cluster, DuckDNS, HTTPS certificate choice and the
administrator password reset - on simulated devices. Run as a script."""
import asyncio
import contextlib
import io
import json
import os
import pathlib
import ssl
import sys
import tempfile
import textwrap
import threading
import time
import types
from unittest.mock import MagicMock

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE if (HERE / "webapp.py").exists() else HERE.parent
sys.path.insert(0, str(ROOT))

FAILED = []


def check(name, ok, info=""):
    with LOCK:
        print(("ok   " if ok else "FAIL ") + name + (f"  [{info}]" if info != "" and not ok else ""))
        if not ok:
            FAILED.append(name)


LOCK = threading.Lock()
import rotator                       # noqa: E402
import dxcluster                     # noqa: E402
import tunnel_manager                # noqa: E402


class Spid:
    """SPID controller; `rate` deg/s, starts turning 0.3 s after SET."""
    def __init__(self, az=100, rate=30, north360=False, dead=False, **_):
        self.az, self.rate, self.n360, self.dead = float(az), rate, north360, dead
        self.target = None; self.at = 0; self.buf = b""; self.is_open = True
        self.log = []; self.last = time.monotonic()

    def write(self, p):
        now = time.monotonic(); dt = now - self.last; self.last = now
        if self.target is not None and now >= self.at:
            e = self.target - self.az
            self.az += max(-self.rate * dt, min(self.rate * dt, e))
        if p[11] == 0x1F and not self.dead:
            v = round(self.az); v = 360 if self.n360 and v == 0 else v
            v += 360; self.buf = bytes([0x57, v // 100, v // 10 % 10, v % 10, 0x20])
        elif p[11] == 0x2F:
            self.target = int(bytes(p[1:4])) - 360; self.at = now + 0.3; self.log.append(self.target)
        elif p[11] == 0x0F:
            self.target = None; self.log.append("STOP")

    in_waiting = property(lambda s: len(s.buf))
    def read(self, n): b, self.buf = self.buf, b""; return b
    def reset_input_buffer(self): self.buf = b""
    def close(self): self.is_open = False


def rotor(**k):
    r = rotator.Rotator({"name": "t"})
    r._ser = Spid(**k); r.connected = True; r.az = float(k.get("az", 100))
    return r


def until(f, s):
    t = time.monotonic()
    while not f() and time.monotonic() - t < s:
        time.sleep(0.02)
    return time.monotonic() - t


def t_rotor_long():
    r = rotor(az=10, rate=10)
    r.go_to(170); until(lambda: not r.moving, 25)
    check("rotor: a 16 s turn is one STOP and one SET", r._ser.log == ["STOP", 170], r._ser.log)
    check("rotor: target reached", abs(r.az - 170) <= 2, r.az)


def t_rotor_new_target():
    r = rotor(az=100, rate=10)
    r.go_to(250); time.sleep(3); r.go_to(60); time.sleep(0.8)
    check("rotor: still turning after a new target", r.moving)
    until(lambda: not r.moving, 20)
    check("rotor: goes to the new target", abs(r.az - 60) <= 2 and r._ser.log == ["STOP", 250, "STOP", 60],
          (r.az, r._ser.log))
    r.go_to(200); time.sleep(1.2); r.stop(); r.go_to(90); time.sleep(0.1)
    n = sum(t.is_alive() and "_move_worker" in t.name for t in threading.enumerate())
    check("rotor: STOP and a new target at once", r.moving and r.taz == 90, n)
    r.stop()


def t_rotor_edges():
    r = rotor(az=0, north360=True); r.az = 360.0
    r.go_to(0)
    check("rotor: 360 is 0", until(lambda: not r.moving, 5) < 1)
    try:
        r.go_to(float("nan")); ok = False
    except ValueError:
        ok = True
    check("rotor: NaN refused", ok and not r.moving)
    worst = 0
    for d in (0.1, 0.3, 0.6, 0.9):
        r = rotor(); r.go_to(300); time.sleep(1.2); r._ser.dead = True; time.sleep(d)
        t = time.monotonic(); r.stop(); worst = max(worst, time.monotonic() - t)
        check("rotor: STOP is the last command", r._ser.log[-1] == "STOP", r._ser.log)
    check("rotor: STOP does not wait for an unanswered read", worst < 0.2, worst)


def t_rotor_stall():
    r = rotor(az=100, rate=0); r.MAX_TRIES, r.STALL_S = 2, 1.0
    r.go_to(200); t = until(lambda: not r.moving, 12)
    check("rotor: blocked rotor - tried again, then given up", r._ser.log == ["STOP", 200] * 2 and t < 6, (t, r._ser.log))


def t_rotor_link():
    with contextlib.redirect_stdout(io.StringIO()):
        r = rotor(dead=True)
        r._read_pos = lambda timeout=1.5: None
        for _ in range(5): r.poll()
        lost = not r.connected and not r.sim
        refused = r.go_to(90) is False and not r.moving
        made = []
        rotator_serial, rotator.serial = rotator.serial, types.SimpleNamespace(
            Serial=lambda **k: made.append(1) or Spid(az=77))
        try:
            del r._read_pos
            r.poll(); early = len(made)
            r._retry_at = 0; r.poll()
        finally:
            rotator.serial = rotator_serial
    check("rotor: silent controller = not connected", lost)
    check("rotor: no pretended turning without a controller", refused)
    check("rotor: reconnects by itself", early == 0 and r.connected and r.az == 77, (early, r.connected, r.az))
    d = rotator.Rotator({"model": "1"}); d.connect()
    check("rotor: Dummy still simulates", d.sim and d.go_to(5) is True); d.stop()


async def t_cluster():
    conns, got = [], []

    async def h(rd, w):
        conns.append(w)
        with contextlib.suppress(Exception):
            w.write(b"login:\r\n")
            while line := await rd.readline():
                got.append(line)
        w.close()
    s = await asyncio.start_server(h, "127.0.0.1", 0)
    port = s.sockets[0].getsockname()[1]
    dns = [True]

    async def ip(_h, _p): return (True, "", "127.0.0.1") if dns[0] else (False, "Nie mozna rozwiazac x", "")
    async def safe(_h, _p):
        await asyncio.sleep(0.02)
        return (True, "") if dns[0] else (False, "Nie mozna rozwiazac x")
    old = dxcluster._log_line, dxcluster._resolve_safe_ip, dxcluster._resolve_and_check_safe
    dxcluster._log_line, dxcluster._resolve_safe_ip, dxcluster._resolve_and_check_safe = (lambda *a: None), ip, safe
    try:
        m = dxcluster.ClusterManager(lambda u, x: None)
        a = lambda u, auto=True, call="SP3AAA": m.connect_user(u, "x", port, call, auto=auto)
        await asyncio.gather(a("1"), a("1"), a("1")); await asyncio.sleep(0.8)
        check("cluster: pages opened at once make one connection", len(conns) == 1, len(conns))
        await a("2", call="SP3BBB"); await asyncio.sleep(0.7)
        check("cluster: another user has an own connection", len(conns) == 2 and not conns[0].is_closing())
        await m.send_command("2", "DX 14200 SP1ABC Łódź"); await asyncio.sleep(0.1)
        check("cluster: Polish letters sent as plain ones", b"DX 14200 SP1ABC Lodz\r\n" in got, got)
        await a("1", auto=False); await asyncio.sleep(0.7)
        check("cluster: CONNECT makes a fresh connection", len(conns) == 3 and conns[0].is_closing())
        await m.disconnect_user("1"); await m.disconnect_user("2"); await asyncio.sleep(0.2)
        check("cluster: nothing left after DISCONNECT", all(c.is_closing() for c in conns))
        dns[0] = False
        c = await a("3")
        check("cluster: no DNS at start - keeps trying", c is not None and c.is_running())
        check("cluster: wrong address typed by hand - reported", await a("4", auto=False) is None)
        await m.shutdown_all()
    finally:
        dxcluster._log_line, dxcluster._resolve_safe_ip, dxcluster._resolve_and_check_safe = old
        s.close()


async def t_tunnel():
    class Hub:
        async def broadcast(self, m): pass
    tunnel_manager.save_cfg = lambda c: None
    t = tunnel_manager.TunnelManager(Hub())
    t._cfg = {"mode": "duckdns", "duckDomain": "x", "duckToken": "a" * 36, "certPath": str(ROOT / "webapp.py"), "keyPath": "k"}
    t.DUCK_RETRY_S = 0.05
    n = [0]

    async def upd():
        n[0] += 1
        return n[0] >= 3
    t._duckdns_update_ip = upd
    await t.start()
    first = t._status
    await asyncio.sleep(0.4)
    check("DuckDNS: retried until the router is ready", (first, t._status, n[0]) == ("error", "connected", 3),
          (first, t._status, n[0]))
    await t.stop()

    async def fail(*a): return "", ""
    t._get_letsencrypt_cert = fail
    before = t._cfg["certPath"]
    await t.gen_cert_task()
    check("certificate: a failed attempt keeps the old path", t._cfg["certPath"] == before)


def t_https():
    src = (ROOT / "server.py").read_text(encoding="utf-8")
    b = src.rindex("    # Start HTTP (always on PORT)")
    code = textwrap.dedent(src[src.index("    _ssl_ctx = None\n"):b])
    d0 = pathlib.Path(tempfile.mkdtemp())
    (d0 / "bad.pem").write_text("x")
    for name, cfg in (("without a certificate", {"mode": "quick"}),
                      ("with an empty path", {"certPath": "", "keyPath": ""}),
                      ("with a damaged file", {"certPath": str(d0 / "bad.pem"), "keyPath": str(d0 / "bad.pem")})):
        d = pathlib.Path(tempfile.mkdtemp())
        (d / "tunnel_config.json").write_text(json.dumps(cfg))
        ns = dict(DATA=d, app=types.SimpleNamespace(), _ssl=ssl, _pl=pathlib, _json=json)
        with contextlib.redirect_stdout(io.StringIO()):
            exec(code, ns)
        check(f"HTTPS works, tunnel settings {name}", ns["_ssl_ctx"] is not None)


def t_reset():
    import auth
    import config
    import launcher
    d = pathlib.Path(tempfile.mkdtemp()); f = d / "users.json"
    config.USR_F = f
    busy = [False]
    launcher._wait_for_port = lambda *a, **k: busy[0]

    def run():
        o = io.StringIO()
        with contextlib.redirect_stdout(o):
            return launcher._reset_admin(), o.getvalue()
    users = [{"id": "1", "username": "A", "role": "admin", "password": "x"},
             {"id": "2", "username": "B", "role": "admin", "active": False, "password": "y"},
             {"id": "3", "username": "op", "role": "operator", "password": "z"}]
    f.write_bytes(b"\xef\xbb\xbf" + json.dumps(users).encode())
    busy[0] = True; rc, _ = run()
    check("reset: refused while the server runs", rc == 1 and json.loads(f.read_text("utf-8-sig")) == users)
    busy[0] = False; rc, out = run()
    u = json.loads(f.read_text("utf-8"))
    pw = out.split("password: ")[1].split()[0]
    check("reset: one account, others untouched", rc == 0 and u[1:] == users[1:] and u[0]["pw_ver"] == 1, u)
    check("reset: random password that works", auth.verify_pw(pw, u[0]["password"]) and pw != config.ADMIN_PW and len(pw) >= 14)
    f.write_text("{broken"); rc, _ = run()
    check("reset: unreadable file left alone", rc == 1 and f.read_text() == "{broken")


async def t_relay():
    import relay_controller as R

    class Port:
        is_open = True
        def __init__(self, fail=False): self.log, self.fail, self.buf = [], fail, b""
        in_waiting = property(lambda s: len(s.buf))
        def write(self, b):
            if self.fail: raise OSError("gone")
            assert self.is_open; self.log.append(b.decode().strip())
        def flush(self): pass
        def read(self, n): b, self.buf = self.buf, b""; return b
        def close(self): self.is_open = False

    def ctl(p):
        r = R.RelayController("x"); r._serial, r._connected = p, True; return r
    p = Port(); r = ctl(p)
    await r.pulse(2, 5); await asyncio.sleep(0.2); await r.disconnect()
    check("relay: an interrupted pulse switches off", p.log == ["SK2", "RK2"] and not p.is_open, p.log)
    r = ctl(Port(True))
    check("relay: cable out - no false ON", not await r.toggle(1) and not r.get_state(1) and not r.is_connected())
    check("relay: silent board seen", await ctl(Port()).read_all_states() is False)
    p = Port(); r = ctl(p)
    await r.pulse(1, 0.4); await asyncio.sleep(0.2); await r.pulse(1, 0.4); await asyncio.sleep(0.2)
    on = r.get_state(1); await asyncio.sleep(0.6)
    check("relay: a repeated pulse starts again and ends", on and not r.get_state(1) and p.log[-1] == "RK1", p.log)


async def t_startup():
    """Saving the rotator settings doesn't touch the port on the server's loop."""
    import webapp
    App = next(c for c in vars(webapp).values() if isinstance(c, type) and hasattr(c, "init_rotators"))
    o = types.SimpleNamespace(rotators=[], cfg={"rotators": [{"id": 1, "port": "COM_NONE"}]}, hub=MagicMock())
    t = time.monotonic(); App.init_rotators(o)
    check("rotor: settings saved without stopping the server", time.monotonic() - t < 0.1 and len(o.rotators) == 1)


def main():
    out = threading.Thread
    ths = [out(target=f) for f in (t_rotor_long, t_rotor_new_target, t_rotor_edges, t_rotor_stall)]
    for t in ths: t.start()
    for t in ths: t.join()
    t_rotor_link()
    asyncio.run(t_cluster())
    asyncio.run(t_tunnel())
    t_https()
    t_reset()
    if (ROOT / "relay_controller.py").exists():
        asyncio.run(t_relay())
    asyncio.run(t_startup())
    print(f"\n{len(FAILED)} failed" if FAILED else "\nall passed")
    sys.exit(bool(FAILED))


if __name__ == "__main__":
    main()
