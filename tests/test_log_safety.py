"""Nothing may lose the QSO log: automatic copies, restore, rescue file and
the Cloudlog/ClubLog upload queue. Works on a temporary folder only.

Run: PYTHONIOENCODING=utf-8 python tests/test_log_safety.py
"""
import _root
import asyncio, os, pathlib, sqlite3, sys, tempfile, time, zipfile
import qso_db as q
import webapp
from auto_backup import AutoBackup, BackupError

D = pathlib.Path(tempfile.mkdtemp(prefix="hamctrl-test-"))
q._db_path = lambda: D / "qso.db"
(D / "config.json").write_text("{}"); (D / "users.json").write_text("[]")
bad = 0
def ok(name, cond):
    global bad
    print(("OK    " if cond else "FAIL  ") + name)
    bad += not cond

def qsos(n, a=0):
    return [{"call": f"DL{i%10}{chr(65+i//26%26)}{chr(65+i%26)}", "qso_date": "20260101", "comment": "ąę",
             "time_on": f"{i//60%24:02d}{i%60:02d}00", "band": "20m", "mode": "FT8"} for i in range(a, a + n)]

# ── copies ─────────────────────────────────────────────────────────────
q.add_qsos_bulk("u1", qsos(300)); q.add_qsos_bulk("u2", qsos(50))
b = AutoBackup(D)
b.on_start("B1"); ok("copy at the first start of a new version", len(b.list()) == 1 and b.list()[0]["qso"] == 350)
b.on_start("B1"); ok("no second copy for the same version", len(b.list()) == 1)
with zipfile.ZipFile(b.dir / b.list()[0]["name"]) as z:
    ok("copy holds log, config and accounts", set(z.namelist()) == {"qso.db", "config.json", "users.json"})
q.add_qso("u1", {"call": "3B8AA", "qso_date": "20260202", "time_on": "101010", "band": "20m", "mode": "FT8"})
r = b.snapshot("manual"); ok("newest QSO (still in the WAL) is in the copy", r["qso"] == 351)

n = q.delete_all("u1"); ok("log deleted", n == 301 and q.list_qsos("u1")["total"] == 0)
class A(webapp.App):
    def __init__(self): pass
app = A()
rows = b.read_log(r["name"])
ins, dup, sk = asyncio.run(app._merge_log(rows))
ok("restore brings back the deleted log only", (ins, dup, sk) == (301, 50, 0) and q.list_qsos("u1")["total"] == 301
   and q.list_qsos("u2")["total"] == 50)
ok("restored contact is complete", q.list_qsos("u1", per=1)["qsos"][0]["call"] == "3B8AA"
   and any(x["comment"] == "ąę" for x in q.export_all_rows()))
ok("restoring twice adds nothing", asyncio.run(app._merge_log(rows))[0] == 0)
for evil in ("../qso.db", "..\\users.json", "C:/x.zip", "", None, "hamctrl-x.zip"):
    try: b.path(evil); ok(f"name {evil!r} refused", False)
    except BackupError: pass
ok("names outside the folder are refused", True)

# ── damaged / missing database ─────────────────────────────────────────
D2 = pathlib.Path(tempfile.mkdtemp(prefix="hamctrl-test-")); b2 = AutoBackup(D2)
src = sqlite3.connect(str(D / "qso.db")); dst = sqlite3.connect(str(D2 / "qso.db")); src.backup(dst); dst.close(); src.close()
good = b2.snapshot("daily")
raw = bytearray((D2 / "qso.db").read_bytes()); raw[4096:4096 * 12] = os.urandom(4096 * 11); (D2 / "qso.db").write_bytes(raw)
try: b2.snapshot("manual"); ok("damaged database is reported", False)
except BackupError as e: ok(f"damaged database is reported ({e})", True)
ok("good copy still there, no rubbish left", [x["name"] for x in b2.list()] == [good["name"]] and not list(b2.dir.glob("tmp-*")))
(D2 / "qso.db").unlink(); before = b2.list(); res = b2.snapshot("manual")
ok("missing database raises the alarm", res["qso"] == 0 and "zmalał" in b2.shrink_warning(before, 0)[0] and "shrank" in b2.shrink_warning(before, 0)[1])
ok("no alarm after deleting in the program", b2.shrink_warning([{"reason": "delete", "qso": 351}] + before, 0) == ())
ok("no alarm when the log grows", b2.shrink_warning(before, 360) == ())

# ── what is kept ───────────────────────────────────────────────────────
D3 = pathlib.Path(tempfile.mkdtemp(prefix="hamctrl-test-")); b3 = AutoBackup(D3); b3.dir.mkdir()
for i in range(400):
    t = time.strftime("%Y%m%d", time.localtime(time.time() - i * 86400))
    (b3.dir / f"hamctrl-{t}-030000-daily-q{9999 if i == 390 else 500 - i}.zip").write_bytes(b"x")
(b3.dir / "moje.zip").write_bytes(b"x")
b3._prune(); L = b3.list()
ok(f"14 days + 12 months + the fullest log ({len(L)} copies)", 24 <= len(L) <= 27 and any(x["qso"] == 9999 for x in L))
ok("other files are never deleted", (b3.dir / "moje.zip").exists())
day = time.mktime((2026, 5, 5, 2, 0, 0, 0, 0, -1))
ok("daily copy: not before 3:00, then due", not b3.daily_due(day) and b3.daily_due(day + 7200))

# ── QSO that can't be written ──────────────────────────────────────────
q.rescue_qso("u1", {"call": "VK9NS", "qso_date": "20260303", "time_on": "101010", "band": "15m", "mode": "FT8"})
ok("rescued QSO goes to the log", q.rescue_import() == 1 and q.worked_before("u1", "VK9NS")["worked"] and q.rescue_import() == 0)

# ── uploads ────────────────────────────────────────────────────────────
async def uploads():
    app._upload_lock = asyncio.Lock(); app.cfg = {"clublogApiKey": "k"}; toasts = []
    app.users = [{"id": "u1", "cloudlog": {"url": "x", "apiKeyQso": "y"}, "clublog": {"email": "a", "password": "b", "callsign": "c"}}]
    async def toast(uid, t, level="warning"): toasts.append(t)
    app._toast_user = toast
    ans = {"cloudlog": "retry", "clublog": "done"}; sent = []
    async def cl(uid, qso): sent.append(("cloudlog", qso["call"])); return ans["cloudlog"], "x"
    async def cb(uid, qso): sent.append(("clublog", qso["call"])); return ans["clublog"], "x"
    app._cloudlog_push_qso, app._clublog_push_qso = cl, cb
    def new(call, t):
        x = q.add_qso("u1", {"call": call, "qso_date": "20260404", "time_on": t, "band": "20m", "mode": "FT8"})
        app._upload_qso("u1", x); return x
    waiting = lambda: q._get_conn().execute("SELECT COUNT(*) FROM qso_upload").fetchone()[0]
    x1 = new("K1AAA", "100000"); await app._upload_task
    ok("Cloudlog down: QSO waits, ClubLog got it", waiting() == 1 and ("clublog", "K1AAA") in sent)
    sent.clear(); await app._upload_tick(); ok("no hammering before the time", sent == [])
    q.close(); ok("the queue survives a restart", waiting() == 1)
    ans["cloudlog"] = "done"; new("K1BBB", "110000"); await app._upload_task; await app._upload_tick()
    ok("service back: both sent, once each", waiting() == 0 and sent.count(("cloudlog", "K1AAA")) == 1 and sent.count(("cloudlog", "K1BBB")) == 1)
    ans["clublog"] = "login"; sent.clear(); new("K1CCC", "120000"); await app._upload_task; new("K1DDD", "130000"); await app._upload_task
    ok("wrong password: asked once, user told once", sent.count(("clublog", "K1CCC")) == 1 and ("clublog", "K1DDD") not in sent
       and len(toasts) == 1 and waiting() == 2)
    ans["clublog"] = "done"; q.upload_release("u1", "clublog"); await app._upload_tick(); ok("password corrected: waiting ones sent", waiting() == 0)
    ans["cloudlog"] = "rejected"; toasts.clear(); new("K1EEE", "140000"); await app._upload_task
    ok("rejected: user told, not repeated", waiting() == 0 and len(toasts) == 1)
    ans["cloudlog"] = "retry"; x = new("K1FFF", "150000"); await app._upload_task; q.delete_qso("u1", x["id"])
    q.upload_release("u1", "cloudlog"); sent.clear(); await app._upload_tick(); ok("deleted QSO is not sent", waiting() == 0 and sent == [])
asyncio.run(uploads())
ok("HTTP codes", [webapp.App._upload_state(c) for c in (200, 201, 400, 401, 403, 404, 429, 500, 503)] ==
   ["done", "done", "rejected", "login", "login", "retry", "retry", "retry", "retry"])

# ── editing ────────────────────────────────────────────────────────────
marks = {"qsl_rcvd": "Y", "lotw_qsl_rcvd": "Y", "eqsl_qsl_sent": "Y", "pota_ref": "SP-0001", "dxcc": "269"}
base = {"call": "SP7ZZZ", "qso_date": "20260303", "time_on": "101112", "band": "20m", "mode": "SSB"}
e = q.add_qso("u1", {**base, **marks})["id"]
q.update_qso("u1", e, {**base, "comment": "x"}); g = q.get_qso("u1", e)
ok("an edit keeps confirmations and references it did not send", g["comment"] == "x" and {k: g[k] for k in marks} == marks)
q.update_qso("u1", e, {**base, "pota_ref": ""}); ok("a field sent empty is cleared", q.get_qso("u1", e)["pota_ref"] == "")
for bad_edit in ({"qso_date": ""}, {"time_on": "00"}, {"band": ""}, {"mode": ""}, {"qso_date": "20261341"}):
    try: q.update_qso("u1", e, {**base, **bad_edit}); ok(f"edit refused: {bad_edit}", False)
    except ValueError: ok(f"edit refused: {bad_edit}", True)
q._get_conn().execute("UPDATE qso SET mode='', band='' WHERE id=?", (e,))
ok("contacts with something missing are listed", [x["id"] for x in q.list_qsos("u1", log="incomplete")["qsos"]] == [e])
ok("... and can be completed", q.update_qso("u1", e, base) and q.list_qsos("u1", log="incomplete")["total"] == 0)

# ── bands and modes ────────────────────────────────────────────────────
v = lambda call, **k: {"call": call, "qso_date": "20260505", "time_on": "1200", "band": "20M", "mode": "SSB", "freq": "14.2", **k}
q.add_qsos_bulk("u5", [v("DL1A"), v("DL2A", band="70CM", freq="432.2"), v("DL3A", band="40m", mode="LSB", freq="7.1")])
q._get_conn().execute("UPDATE qso SET band='20M' WHERE call='DL1A'")            # as older versions stored it
calls = lambda **k: [x["call"] for x in q.list_qsos("u5", **k)["qsos"]]
ok("band filter and lists: always 20m", calls(band="20m") == ["DL1A"] and q.list_qsos("u5", call="DL1A")["qsos"][0]["band"] == "20m")
ok("SSB means USB and LSB too", len(calls(mode="SSB")) == 3 and calls(mode="CW") == [])
w = q.worked_before("u5", "DL1A", "20m", "USB"); ok("imported contact counts as worked", w["worked_band"] and w["worked_all"])
ok("sorted as numbers", calls(sort="freq", dir="asc") == ["DL3A", "DL1A", "DL2A"] and calls(sort="band", dir="asc") == ["DL2A", "DL1A", "DL3A"])
ok("importing again adds nothing", q.add_qsos_bulk("u5", [v("DL1A"), v("DL1A", band="20m")])["duplicates"] == 2)

# ── the same station again ─────────────────────────────────────────────
s = lambda t, **k: q.add_qso("u5", v("SP2B", time_on=t, mode="USB", **k))
a = s("130000"); ok("double click: not saved, and said so", s("130010")["duplicate"] and "duplicate" not in a)
ok("two minutes later: a new contact", "duplicate" not in s("130200", rst_sent="57"))
s2 = lambda t, src: q.add_qso("u5", v("SP3B", time_on=t, mode="FT8", source=src))
s2("140000", "auto"); ok("FT8: LOG after the automation saves nothing", s2("140200", "manual").get("duplicate"))
print("ALL OK" if not bad else f"FAILED: {bad}"); sys.exit(bool(bad))
