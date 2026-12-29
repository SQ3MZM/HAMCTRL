"""Certificate renewal: the scheduled task must end by itself, report the real
result and leave a log. win-acme is replaced by a stand-in; temporary folder only.

Run: PYTHONIOENCODING=utf-8 python tests/test_cert_renewal.py
"""
import _root
import asyncio, ctypes, datetime, io, json, os, pathlib, subprocess, sys, tempfile
D = pathlib.Path(tempfile.mkdtemp(prefix="hamctrl-test-"))
import tunnel_manager as tm, launcher
from cryptography import x509
from cryptography.x509.oid import NameOID
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
bad = 0
def ok(name, cond, extra=""):
    global bad
    print(("OK    " if cond else "FAIL  ") + name, "" if cond else extra); bad += not cond

tm._DATA = D; tm.CFG_FILE = D / "tunnel_config.json"
TOKEN = "11111111-2222-3333-4444-555555555555"
PEM = D / "letsencrypt" / "pem"; PEM.mkdir(parents=True)
CERT, KEY = PEM / "test.duckdns.org-chain.pem", PEM / "test.duckdns.org-key.pem"
def cert(days):
    k = ec.generate_private_key(ec.SECP256R1()); n = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    c = (x509.CertificateBuilder().subject_name(n).issuer_name(n).public_key(k.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(days=60)).not_valid_after(now + datetime.timedelta(days=days, hours=1)).sign(k, hashes.SHA256()))
    CERT.write_bytes(c.public_bytes(serialization.Encoding.PEM))
    KEY.write_bytes(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))

calls = []
def acme(result, new_days=None):
    def run(cmd, **k):
        if cmd[0] == "taskkill": return subprocess.CompletedProcess(cmd, 0, "", "")
        calls.append(k.get("timeout"))
        if result == "timeout": raise subprocess.TimeoutExpired(cmd, k["timeout"])
        if new_days: cert(new_days)
        return subprocess.CompletedProcess(cmd, result, f"output with {TOKEN}", "")
    subprocess.run = run
async def wacs(self): return "wacs.exe"
tm.TunnelManager._ensure_wacs = wacs
tm.TunnelManager._create_duckdns_dns_scripts = lambda *a: ("c.bat", "d.bat")
ctypes.windll.shell32.IsUserAnAdmin = lambda: 1
LOG = D / "cert_renewal.log"
def go(session0=True):
    launcher._in_session0 = lambda: session0
    calls.clear(); return launcher._gen_cert(D)
def config(**k): tm.CFG_FILE.write_text(json.dumps({"mode": "duckdns", "duckDomain": "test", "duckToken": TOKEN, **k}))

config(); cert(68); acme(0, 64)
ok("plenty of time left: nothing renewed, success", go() == 0 and not calls, calls)
cert(20); acme(0, 64); r = go(); ok("renewed below 30 days", r == 0 and len(calls) == 1 and tm._cert_days_left(CERT) > 60, (r, calls))
ok("the DNS wait (2 min) fits in the time limit well", calls[0] >= 900, calls)
cert(20); acme(1); ok("win-acme error: result 1", go() == 1)
cert(20); acme(0); ok("win-acme fine but no new file: result 1", go() == 1)
cert(20); acme("timeout"); ok("time limit reached: result 1", go() == 1)
ok("the old certificate stays in the configuration", json.loads(tm.CFG_FILE.read_text())["certPath"] == str(CERT))
t = LOG.read_text(encoding="utf-8"); ok("every attempt is in the log, with its result", t.count("=== ") == 5 and t.count("result: 0") == 2 and t.count("result: 1") == 3, t)
ok("no DuckDNS token in the log", TOKEN not in t)
config(duckDomain=""); ok("no DuckDNS configured: nothing to do is not an error", go() == 0)
LOG.write_text("x" * 400_000); go(); ok("the log does not grow forever", LOG.stat().st_size < 150_000)

class Tty(io.StringIO):
    def isatty(self): return True
asked = []; launcher.input = lambda *a: asked.append(1); sys.stdin = Tty()
launcher._in_session0 = lambda: True; launcher._pause_if_interactive(); ok("scheduled task never waits for Enter", not asked)
launcher._in_session0 = lambda: False; launcher._pause_if_interactive(); ok("the shortcut's window still waits for Enter", asked)
print("ALL OK" if not bad else f"FAILED: {bad}"); sys.exit(bool(bad))
