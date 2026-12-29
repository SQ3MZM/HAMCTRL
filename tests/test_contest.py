"""Contest module: separate log, numbering, scoring, export, backup.
Works on a temporary folder only.

Run: PYTHONIOENCODING=utf-8 python tests/test_contest.py
"""
import _root
import os, pathlib, sqlite3, sys, tempfile, types
os.environ["WEBRTC_UPNP"] = "0"
import contest as c
import cty_update
import qso_db as q
from auto_backup import AutoBackup

D = pathlib.Path(tempfile.mkdtemp(prefix="hamctrl-test-"))
q._db_path = lambda: D / "qso.db"
bad = 0
def ok(name, cond, info=""):
    global bad
    print(("OK    " if cond else "FAIL  ") + name + ("" if cond else f"  -> {info}"))
    bad += not cond

# ── a log from before the contests ─────────────────────────────────────
old = sqlite3.connect(str(D / "qso.db"))
base = q._SCHEMA[:q._SCHEMA.index("CREATE TABLE IF NOT EXISTS contest (")].split("-- One contest entry")[0]
old.executescript(base)
old.execute("INSERT INTO qso (id,user_id,call,qso_date,time_on,time_off,band,mode,created_at) "
            "VALUES ('a','u1','DL1ABC','20250101','120000','120000','20m','RTTY','x')")
old.commit(); old.close()
L = q.list_qsos("u1")
ok("old log opens, contact kept", L["total"] == 1 and L["qsos"][0]["contest_id"] == "")
ok("old contact is in the normal log", q.list_qsos("u1", log="normal")["total"] == 1
   and q.list_qsos("u1", log="contest")["total"] == 0)

# ── two logs in one database ───────────────────────────────────────────
rules = c.check_def({"id": "t", "name": "Test", "cabrillo": "TEST-RTTY", "bands": ["40m", "20m"], "modes": ["RY"],
                     "fields": [{"k": "rst"}, {"k": "nr"}, {"k": "zone", "opt": True}], "sent": "{RST} {NR}",
                     "points": [{"p": 1}], "serial": "all"})
A = q.contest_add("u1", "TEST 2027", rules, "SP1AA", "JO72", {}, {})
base_q = {"call": "DL1ABC", "qso_date": "20270102", "time_on": "180000", "band": "20m", "mode": "RTTY",
          "contest_id": A, "contest": "TEST-RTTY"}
r1 = q.add_qso("u1", {**base_q, "stx": 1, "srx": "015", "exch": {"zone": "14"}})
ok("contest contact saved with number and exchange", r1["stx"] == "1" and r1["srx"] == "015" and "14" in r1["exch"])
ok("double click saves nothing", q.add_qso("u1", {**base_q, "time_on": "180005", "stx": 2})["id"] == r1["id"])
r2 = q.add_qso("u1", {**base_q, "time_on": "180100", "stx": 2, "srx": "016"})
ok("second contact a minute later is kept", r2["id"] != r1["id"])
r3 = q.add_qso("u1", {**base_q, "time_on": "180110", "contest_id": "", "contest": ""})
ok("same station in the normal log is independent", r3["id"] not in (r1["id"], r2["id"]))
ok("views: normal / contest / one contest / all", [q.list_qsos("u1", log=x)["total"] for x in ("normal", "contest", A, "")]
   == [2, 2, 2, 4])
ok("statistics follow the view", q.stats("u1", log="normal")["total"] == 2 and q.stats("u1")["total"] == 4)
ok("worked-before counts both logs", q.worked_before("u1", "DL1ABC")["count"] == 4)
ok("contacts come back in order, exchange as data", [x["stx"] for x in q.contest_qsos("u1", A)] == ["1", "2"]
   and q.contest_qsos("u1", A)[0]["exch"] == {"zone": "14"})
edit = {k: r1[k] for k in ("call", "qso_date", "time_on", "band", "mode")}
q.update_qso("u1", r1["id"], {**edit, "comment": "ok"})
g = q.get_qso("u1", r1["id"])
ok("editing in the log window keeps the contest data", (g["contest_id"], g["stx"], g["srx"], g["comment"]) == (A, "1", "015", "ok"))
adif = q.export_adif("u1", log=A)
ok("ADIF has the contest fields", all(x in adif for x in ("<CONTEST_ID:9>TEST-RTTY", "<STX:1>1", "<SRX:3>015", "<CQZ:2>14")), adif)
ok("other operators see nothing", q.contest_get("u2", A) is None and q.contest_list("u2") == []
   and not q.contest_set("u2", A, name="x") and q.contest_delete("u2", A) < 0)

# ── starting, ending, deleting ─────────────────────────────────────────
B = q.contest_add("u1", "SECOND", rules, "SP1AA", "JO72", {}, {})
ok("only one contest is open", q.contest_get("u1")["id"] == B and q.contest_get("u1", A)["ended"] != "")
q.contest_set("u1", A, open=True, my={"ZONE": "15"})
ok("an older one can be continued", q.contest_get("u1")["id"] == A and q.contest_get("u1", B)["ended"] != ""
   and q.contest_get("u1")["my"] == {"ZONE": "15"})
ok("a contest with contacts can't be deleted", q.contest_delete("u1", A) < 0 and q.contest_delete("u1", B) == 0)
q.tpl_save("u1", {**rules, "id": "my-1"}); ok("own template kept", [t["id"] for t in q.tpl_list("u1")] == ["my-1"])

# ── backup and restore ─────────────────────────────────────────────────
b = AutoBackup(D); snap = b.snapshot("manual"); rows, tabs = b.read_log(snap["name"]), b.read_contests(snap["name"])
ok("deleting the normal log leaves the contest", q.delete_all("u1", "normal") == 2 and q.list_qsos("u1")["total"] == 2)
q.delete_all("u1"); q._get_conn().execute("DELETE FROM contest"); q._get_conn().execute("DELETE FROM contest_tpl"); q._get_conn().commit()
ok("all gone", q.contest_list("u1") == [] and q.list_qsos("u1")["total"] == 0)
q.contest_restore(tabs); res = q.add_qsos_bulk("u1", rows)
got = q.contest_qsos("u1", A)
ok("contest is back with its rules", q.contest_get("u1", A)["def"] == rules and q.tpl_list("u1")[0]["id"] == "my-1")
ok("contacts are back in the right log", len(got) >= 1 and got[0]["stx"] == "1" and got[0]["exch"] == {"zone": "14"}
   and len(got) + q.list_qsos("u1", log="normal")["total"] == res["inserted"], res)
ok("nothing lost on restore", res["inserted"] == 4, res)

# ── callsigns, locators ────────────────────────────────────────────────
cc = c.Countries(cty_update.load(pathlib.Path(c.__file__).parent / "public/js/cty_data.js")[1])
ok("countries", [cc.get(x)[0] for x in ("SP3AA", "DL/SP3AA", "K1ABC/P", "3Z0X", "EA8ABC", "UA9AA")]
   == ["SP", "DL", "K", "SP", "EA8", "UA9"], [cc.get(x) for x in ("SP3AA", "UA9AA")])
ok("WPX prefixes", [c.wpx_prefix(x) for x in ("SP1ABC", "DL/SP1ABC", "SP1ABC/4", "3Z100ABC", "N8BJQ/P", "PA/N8BJQ", "RAEM")]
   == ["SP1", "DL0", "SP4", "3Z100", "N8", "PA0", "RA0"], [c.wpx_prefix(x) for x in ("SP1ABC/4", "3Z100ABC", "RAEM")])
ok("mode classes", [c.mode_class(m) for m in ("CW-R", "LSB", "FM", "RTTY-R", "PSK31", "FT8")] == ["CW", "PH", "PH", "RY", "DG", "DG"])

# ── scoring: a real SPAC 144 MHz evening, checked by the organiser ─────
def qso(call, loc="", band="2m", mode="SSB", t="1700", **k):
    return {"call": call, "gridsquare": loc, "band": band, "mode": mode, "time_on": t + "00", "qso_date": "20250506",
            "rst_sent": "59", "rst_rcvd": "59", "stx": k.pop("stx", ""), "srx": k.pop("srx", ""), "exch": k}
vhf = c.check_def({"id": "v", "name": "Activity", "bands": ["2m", "70cm"], "modes": ["CW", "PH"], "total": "band",
                   "fields": [{"k": "rst"}, {"k": "nr", "opt": True}, {"k": "loc"}], "sent": "{RST} {NR} {LOC}",
                   "points": [{"km": "plus1"}], "bonus": [{"by": "grid4", "per": "band", "p": 500}], "dupe_suffix": True})
ev = [("JN99UU", 444), ("JN89GF", 399), ("JO71PD", 177), ("JO91SS", 309), ("JO83WR", 205), ("JO51XN", 262), ("JO51WP", 263)]
log = [qso(f"DL{i}AAA", g) for i, (g, _) in enumerate(ev)]
s = c.score(vhf, log, "SP3AAA", "JO72PR", cc)
ok("distance points of every contact", [p["points"] for p in s["per_qso"]] == [p for _, p in ev], [p["points"] for p in s["per_qso"]])
ok("6 large squares, 5059 points", (s["bonus"], s["points"], s["total"]) == (3000, 2059, 5059), s)
s2 = c.score(vhf, log + [qso("DL0AAA/P", "JN99UU"), qso("OK1AA", ""), qso("DL0AAA", "JN99UU", "70cm")], "SP3AAA", "JO72PR", cc)
ok("/P is the same station: duplicate, 0 points", s2["per_qso"][7]["dupe"] and s2["per_qso"][7]["points"] == 0)
ok("no locator: not counted and pointed out", s2["per_qso"][8]["missing"] == ["loc"] and s2["per_qso"][8]["points"] == 0)
ok("another band is a new contact and a new square", s2["bands"]["70cm"]["total"] == 944 and s2["total"] == 5059 + 944)
e = c.edi(vhf, {"call": "sp3aaa", "grid": "JO72PR", "station": {"city": "Łódź", "operators": "SP3AAA SP3BBB"}}, log + [qso("DL0AAA/P", "JN99UU")],
          c.score(vhf, log + [qso("DL0AAA/P", "JN99UU")], "SP3AAA", "JO72PR", cc), "2m")
ok("EDI file", e.startswith("[REG1TEST;1]\r\n") and e.isascii() and "[QSORecords;8]\r\n" in e and "CQSOs=7;1\r\n" in e
   and "CQSOP=2059\r\nCWWLs=6;500;1\r\nCWWLB=3000\r\n" in e and "CToSc=5059\r\n" in e and "RCity=Lodz" in e
   and "250506;1700;DL0AAA;1;59;;59;;;JN99UU;444;;N;;\r\n" in e and "DL0AAA/P;1;59;;59;;;JN99UU;0;;;;D\r\n" in e, e)

# ── scoring: DX contest with countries, zones and three-way points ─────
dx = c.check_def({"id": "w", "name": "World", "cabrillo": "WORLD-CW", "bands": ["20m", "40m"], "modes": ["CW"],
                  "fields": [{"k": "rst"}, {"k": "zone"}], "sent": "{RST} {ZONE}",
                  "points": [{"if": {"same_dxcc": True}, "p": 0}, {"if": {"same_cont": True}, "p": 1}, {"p": 3}],
                  "mult": [{"by": "dxcc", "per": "band"}, {"by": "zone", "per": "band"}]})
def w(call, zone, band="20m", mode="CW"): return qso(call, "", band, mode, zone=zone)
s = c.score(dx, [w("SP2BB", "15"), w("DL1AA", "14"), w("K1AA", "05"), w("K2BB", "5"), w("K1AA", "05"), w("K1AA", "5", "40m")], "SP1AA", "", cc)
ok("points by country and continent", [p["points"] for p in s["per_qso"]] == [0, 1, 3, 3, 0, 3], s)
ok("multipliers per band, 05 = 5", (s["bands"]["20m"]["mults"], s["bands"]["40m"]["mults"], s["total"]) == (6, 2, 10 * 8), s)
ses = {"call": "SP1AA", "grid": "JO72PR", "my": {"ZONE": "15"}, "station": {"name": "Żółć", "email": "a@b.c"}}
cb = c.cabrillo(dx, ses, [w("K1AA", "05")], c.score(dx, [w("K1AA", "05")], "SP1AA", "", cc))
ok("Cabrillo file", cb.startswith("START-OF-LOG: 3.0\r\nCONTEST: WORLD-CW\r\n") and cb.isascii() and "NAME: Zolc" in cb
   and "CATEGORY-BAND: 20M" in cb and "QSO: 14000 CW 2025-05-06 1700 SP1AA         59 15          K1AA          59 05\r\n" in cb, cb)

# ── built-in templates: examples worked out by hand from the rules ─────
import contest_templates
T = {d["id"]: c.check_def(d) for d in contest_templates.TEMPLATES}
ok("templates: unique ids, nothing dropped", len(T) == len(contest_templates.TEMPLATES) and all(
   len(T[d["id"]][k]) == len(d.get(k, T[d["id"]][k])) for d in contest_templates.TEMPLATES for k in ("bands", "modes", "fields", "points", "mult", "bonus")))
ok("every placeholder and group is known", all(d["group"] in ("RTTY", "DIGI", "VHF", "VHF-PL", "EME", "HF", "HF-PL") and d["fields"] for d in T.values()))
def sc(id_, *rows, my="SP3AA", grid="JO72PR", **kw):
    """rows: (call, band, mode, {fields})"""
    qs = [qso(a, x.pop("loc", ""), b, m, **x) for a, b, m, x in rows]
    return c.score(T[id_], qs, my, grid, cc, kw)
def res(s): return [p["points"] for p in s["per_qso"]], s["mults"], s["factor"], s["total"]
def chk(name, s, want): ok(name, res(s) == want, (res(s), [p["missing"] for p in s["per_qso"]]))
R = "RTTY"
chk("ARRL RTTY: state once, K is no country", sc("arrl-rtty", ("K1AA", "20m", R, dict(state="NY")), ("K2AA", "40m", R, dict(state="NY")),
    ("VE3AA", "20m", R, dict(state="ON")), ("DL1AA", "20m", R, dict(srx="1"))), ([1, 1, 1, 1], 3, 1, 12))
ok("either a number or a state is needed", sc("arrl-rtty", ("K1AA", "20m", R, {}))["per_qso"][0]["missing"] == ["nr"])
chk("BARTG HF: countries + areas, times continents", sc("bartg-hf", ("K1AA", "20m", R, dict(srx="1", text="1200")), ("K2AA", "20m", R, dict(srx="1", text="1200")),
    ("DL1AA", "20m", R, dict(srx="1", text="1200"))), ([1, 1, 1], 4, 2, 24))
chk("BARTG Sprint: areas once regardless of band", sc("bartg-sprint", ("JA1AA", "20m", R, dict(srx="1")), ("JA1BB", "40m", R, dict(srx="1"))), ([1, 1], 2, 1, 4))
chk("SP DX RTTY 2/5/10, UA = 0 and no multiplier", sc("sp-dx-rtty", ("SP1AA", "20m", R, dict(state="PO")), ("DL1AA", "20m", R, dict(srx="1")),
    ("K1AA", "20m", R, dict(srx="1")), ("UA3AA", "20m", R, dict(srx="1"))), ([2, 5, 10, 0], 4, 2, 136))
chk("JARTS: VK areas instead of the country", sc("jarts", ("VK3AA", "20m", R, dict(text="50")), ("VK4AA", "20m", R, dict(text="50")), ("DL1AA", "20m", R, dict(text="50"))), ([3, 3, 2], 3, 1, 24))
chk("WPX RTTY: double on 40 m, prefix once", sc("cq-wpx-rtty", ("K1AA", "20m", R, dict(srx="1")), ("K1AA", "40m", R, dict(srx="1")), ("SP1AA", "40m", R, dict(srx="1"))), ([3, 6, 2], 2, 1, 22))
chk("CQ WPX: own country 1 on any band", sc("cq-wpx-cw", ("SP1AA", "40m", "CW", dict(srx="1")), ("DL1AA", "40m", "CW", dict(srx="1")), ("K1AA", "80m", "CW", dict(srx="1"))), ([1, 2, 6], 3, 1, 27))
chk("SARTG New Year: Scandinavia by areas", sc("sartg-ny", ("SM3AA", "80m", R, dict(srx="1")), ("SK5AA", "80m", R, dict(srx="1")), ("DL1AA", "80m", R, dict(srx="1"))), ([1, 1, 1], 3, 1, 9))
chk("OK DX RTTY: every OK station", sc("ok-rtty", ("OK1AA", "80m", R, dict(zone="15")), ("OK2AA", "80m", R, dict(zone="15")), ("K1AA", "20m", R, dict(zone="5"))), ([3, 3, 2], 4, 1, 32))
chk("DARC: NM is no multiplier", sc("darc-rtty", ("DL1AA", "80m", R, dict(state="NM")), ("DL1BB", "80m", R, dict(state="A01"))), ([1, 1], 2, 1, 4))
chk("WAE: Europe 0, W areas, 80 m counts four times", sc("wae-cw", ("DL1AA", "80m", "CW", dict(srx="1")), ("K1AA", "80m", "CW", dict(srx="1")), ("K3AA", "20m", "CW", dict(srx="1"))), ([0, 1, 1], 6, 1, 12))
F = "FT8"
chk("WW Digi: 1 + 1 per full 3000 km, fields", sc("ww-digi", ("DL1AA", "20m", F, dict(loc="JO62")), ("K1AA", "20m", F, dict(loc="FN42"))), ([1, 3], 2, 1, 8))
chk("ARRL Digital: 1 + 1 per started 500 km", sc("arrl-digi", ("DL1AA", "20m", F, dict(loc="JO62")), ("EA1AA", "20m", F, dict(loc="IN80"))), ([2, 5], 0, 1, 7))
chk("CQ WW: own country 0 but a multiplier", sc("cq-ww-cw", ("SP1AA", "20m", "CW", dict(zone="15")), ("K1AA", "20m", "CW", dict(zone="05"))), ([0, 3], 4, 1, 12))
chk("IARU: HQ 1, own zone 1, Europe 3, DX 5", sc("iaru-hf", ("SN0HQ", "20m", "CW", dict(itu="PZK")), ("OK1AA", "20m", "CW", dict(itu="28")),
    ("F5AA", "20m", "CW", dict(itu="27")), ("K1AA", "20m", "CW", dict(itu="08")), ITU="28"), ([1, 1, 3, 5], 4, 1, 40))
chk("SP DX from Poland", sc("sp-dx", ("DL1AA", "20m", "CW", dict(srx="1")), ("K1AA", "20m", "SSB", dict(srx="1")), ("SP1AA", "20m", "CW", dict(srx="1"))), ([1, 3, 0], 2, 1, 8))
chk("SAC: only Scandinavia, by areas", sc("sac-cw", ("SM3AA", "20m", "CW", dict(srx="1")), ("7S3AA", "20m", "CW", dict(srx="1")), ("DL1AA", "20m", "CW", dict(srx="1"))), ([1, 1, 0], 1, 1, 2))
chk("WAG: first letter of the DOK", sc("wag", ("DL1AA", "20m", "CW", dict(state="A01")), ("DL2AA", "20m", "CW", dict(state="A25")), ("DL3AA", "20m", "CW", dict(state="NM"))), ([3, 3, 3], 1, 1, 9))
chk("LZ: zones and districts", sc("lz-dx", ("LZ1AA", "20m", "CW", dict(state="SF")), ("DL1AA", "20m", "CW", dict(itu="28")), ("K1AA", "20m", "CW", dict(itu="8"))), ([10, 1, 3], 3, 1, 42))
chk("UBA: section and prefix from one contact", sc("uba-dx-cw", ("ON4AA", "20m", "CW", dict(state="ACC")), ("DL1AA", "20m", "CW", dict(srx="1")), ("K1AA", "20m", "CW", dict(srx="1"))), ([10, 3, 1], 3, 1, 42))
chk("SPAC microwaves: factor on km, not on the bonus", sc("spac-shf", ("DL1AA", "3cm", "SSB", dict(loc="JO51WP"))), ([263 * 5], 0, 1, 263 * 5 + 500))
chk("R1 MGM: own square 50, times squares", sc("r1-mgm-50", ("SP3BB", "6m", F, dict(loc="JO72")), ("DL1AA", "6m", F, dict(loc="JO62"))), ([50, 136], 2, 1, 372))
chk("Polish EME: SP +100, 10 GHz twice", sc("sp-eme", ("SP1AA", "3cm", "CW", {}), ("DL1AA", "23cm", "Q65", {}), ("K1AA", "3cm", "SSB", {})), ([500, 100, 400], 0, 1, 1000))
chk("CQ VHF: 1 and 2 points, squares per band", sc("cq-vhf", ("DL1AA", "6m", F, dict(loc="JO62")), ("DL1AA", "2m", F, dict(loc="JO62"))), ([1, 2], 2, 1, 6))
ok("time in the BARTG exchange", c.sent_exchange(T["bartg-hf"], qso("K1AA", t="1234", stx="7"), {}) == "59 007 1234")

# ── zones filled in from the call ──────────────────────────────────────
Z = {"SP3ABC": (15, 28), "K1ABC": (5, 8), "W6XX": (3, 6), "N5AA": (4, 7), "K0ABC": (4, 7), "VE3XX": (4, 4), "VE7XX": (3, 2), "VO2AA": (2, 9), "VK6AA": (29, 58), "VK4AA": (30, 55),
     "UA9AAA": (17, 30), "UA9OAA": (18, 31), "UA0ZZ": None, "DL/SP1ABC": (14, 28), "W1ABC/6": (3, 6), "KL7AA": (1, 1), "LU1ZA": (13, 73), "SP1ABC/MM": None}
ok("usual CQ and ITU zones", {k: cc.zones(k) for k in Z} == Z, {k: cc.zones(k) for k in Z if cc.zones(k) != Z[k]})
g = lambda id_, call: c.zone_guess(T[id_], call, cc)
ok("only where the contest needs them", (g("cq-ww-cw", "K1AA"), g("iaru-hf", "K1AA"), g("sp-dx", "K1AA")) == ({"zone": "05"}, {"itu": "08"}, {}))
ok("not for headquarters, nor for stations sending a state or district", (g("iaru-hf", "SN0HQ"), g("cq-160-cw", "K1AA"), g("cq-160-cw", "DL1AA"), g("lz-dx", "LZ1AA"), g("lz-dx", "DL1AA"))
   == ({}, {}, {"zone": "14"}, {}, {"itu": "28"}))

# ── files for the sponsor and with the description ─────────────────────
log = [dict(qso("K1AA", "", "20m", "SSB", itu="08"), id="a", rst_sent="59"), dict(qso("SN0HQ", "", "20m", "SSB", itu="PZK"), id="b", rst_sent="59")]
ses = {"name": "Moje zawody", "call": "SP1AA", "grid": "JO72PR", "my": {"ITU": "28"}, "station": {"cat_power": "LOW", "cat_operator": "MULTI-OP", "cat_transmitter": "ONE", "remarks": "x " * 60}}
s = c.score(T["iaru-hf"], log, "SP1AA", "JO72PR", cc, ses["my"])
ok("value of every multiplier", [p["vals"] for p in s["per_qso"]] == [["8"], ["PZK"]], s["per_qso"])
cb = c.cabrillo(T["iaru-hf"], ses, log, s, "SP").split("\r\n")
ok("LOCATION: DX, long lines divided, transmitter number", "LOCATION: DX" in cb and sum(x.startswith("SOAPBOX: ") for x in cb) == 2 and max(map(len, cb)) < 100
   and [x for x in cb if x.startswith("QSO:")][0].endswith("59 08          0"), cb)
ok("USA without a section: no wrong LOCATION", "LOCATION" not in c.cabrillo(T["iaru-hf"], ses, log, s, "K"))
info = c.adif_info(T["iaru-hf"], ses, log, s)
ok("ADIF description in English", info["name"] == "IARU-HF" and "Contest: IARU HF Championship" in info["header"] and "Exchange sent: 59 28" in info["header"]
   and any(x.startswith("Claimed score: 12 (6 points x 2 multipliers)") for x in info["header"]) and "Moje" not in str(info) and info["sent"]["a"] == "28", info)
ok("Polish contest names in English in the files", all(c.file_id(T[i]) == n for i, n in (("subreg-1", "POLISH-VHF-SUBREGIONAL-I"), ("sp6lb", "SP6LB-MEMORIAL-VHF-CONTEST")))
   and all((d.get("en") or d["name"]).isascii() for d in T.values()))
F1 = q.contest_add("u7", "Moje zawody", T["iaru-hf"], "SP1AA", "JO72PR", {"ITU": "28"}, {})
for x in log: q.add_qso("u7", {**x, "contest_id": F1, "contest": "IARU-HF", "my_call": "SP1AA", "country": ""})
rows = q.contest_qsos("u7", F1); a = q.export_adif("u7", log=F1, dir="asc", contest=c.adif_info(T["iaru-hf"], q.contest_get("u7", F1), rows, s))
ok("ADIF file", a.startswith("HAMCTRL contest log\n") and a.index("K1AA") < a.index("SN0HQ") and a.count("<CONTEST_ID:7>IARU-HF") == 2 and a.count("<STX_STRING:2>28") == 2
   and a.count("<ITUZ:") == 1 and "<SRX_STRING:3>PZK" in a and "<" not in a[:a.index("<ADIF_VER")], a)

# ── one, three or all bands; the SP DX category line ───────────────────
mix = [dict(qso("DL1AA", "", "20m", "SSB", srx="1"), id="a"), dict(qso("K1AA", "", "40m", "CW", srx="1"), id="b"), dict(qso("OK1AA", "", "20m", "SSB", srx="1"), id="c")]
def head(id_, rows=mix, **st):
    on = c.entry_bands(st); s = c.score(T[id_], [x for x in rows if not on or c.cat_band(x["band"]) in on], "SP1AA", "JO72PR", cc)
    return c.cabrillo(T[id_], {"call": "SP1AA", "grid": "JO72PR", "station": st}, rows, s, "SP").split("\r\n")
def spdx(**st): return next(x for x in head("sp-dx", **st) if x.startswith("CATEGORY"))
ok("SP DX categories", [spdx(cat_power="LOW"), spdx(cat_power="QRP", cat_mode="CW"), spdx(cat_band="20M"), spdx(cat_band="160M 40M 20M"), spdx(cat_operator="MULTI-OP", cat_power="HIGH"), spdx(cat_operator="CHECKLOG")]
   == ["CATEGORY: SOAB MIXED LP", "CATEGORY: SOAB CW LP", "CATEGORY: SOSB PHONE 20M", "CATEGORY: SOTB MIXED 160M 40M 20M", "CATEGORY: MOAB MIXED HP", "CATEGORY: CHECKLOG"])
h = head("sp-dx", cat_band="20M", city="Gorzow")
ok("SP DX file as in the sponsor's example", h[:3] == ["START-OF-LOG: 2.0", "CONTEST: SPDX", "CALLSIGN: SP1AA"] and "ADDRESS: Gorzow" in h and not any(x.startswith(("LOCATION", "CATEGORY-")) for x in h), h)
ok("one band entered: only it counts, the log stays complete", "CLAIMED-SCORE: 4" in h and sum(x.startswith("QSO:") for x in h) == 3, h)
ok("HA-DX: three bands, others: one band, all", ["CATEGORY-BAND: SO3BAND" in head("ha-dx", cat_band="80M 40M 20M"), "CATEGORY-BAND: 40M" in head("cq-wpx-cw", cat_band="40M"),
   "CATEGORY-BAND: ALL" in head("cq-wpx-cw"), "CATEGORY-BAND: 20M" in head("cq-wpx-cw", mix[:1]), c.cat_band("2m"), c.cat_band("70cm")] == [True] * 4 + ["2M", "432"])

ok("kHz in Cabrillo", [x.split()[1] for x in head("cq-wpx-cw", [dict(qso("K1AA", "", "20m", "CW"), id=str(i), freq=i) for i in ("14.029", "14.03", "14.0581", "")]) if x.startswith("QSO:")]
   == ["14029", "14030", "14058", "14000"])
h = head("sp-dx", cat_lines="category: SOTB MIXED 20M 15M 10M|QSO: 1|nonsense")
ok("category line typed in by hand", "CATEGORY: SOTB MIXED 20M 15M 10M" in h and sum("CATEGORY" in x for x in h) == 1 and "CLAIMED-SCORE: 4" in h and "nonsense" not in str(h), h)
ok("bands of lines typed in by hand", [c.entry_bands({"cat_lines": x, "cat_band": "20M"}) for x in ("CATEGORY: SOAB CW LP", "CATEGORY-BAND: ALL", "CATEGORY-BAND: 40M", "CATEGORY-BAND: SO3BAND")] == [[], [], ["40M"], ["20M"]])
D1, D2 = (q.contest_add("u6", n, T["sp-dx"], "SP1AA", "JO72PR", {}, {}) for n in ("A", "B"))
for i, cid in enumerate((D1, D1, D2, "")): q.add_qso("u6", {**mix[i % 2], "contest_id": cid, "contest": "SPDX"})
ok("contest deleted with its contacts, nothing else", q.contest_delete("someone", D1, True) < 0 and q.contest_delete("u6", D1, True) == 2 and q.contest_get("u6", D1) is None
   and len(q.contest_qsos("u6", D2)) == 1 and q.list_qsos("u6")["total"] == 2)

# ── templates from the browser ─────────────────────────────────────────
for name, d in (("no bands", {"name": "x", "modes": ["CW"]}), ("unknown field", {"name": "x", "bands": ["20m"], "modes": ["CW"], "fields": [{"k": "os"}]}),
                ("unknown multiplier", {"name": "x", "bands": ["20m"], "modes": ["CW"], "mult": [{"by": "a"}]}), ("not a template", 5)):
    try: c.check_def(d); ok("refused: " + name, False)
    except ValueError: ok("refused: " + name, True)
t = c.check_def({"id": "../X", "name": "<img src=x>", "bands": ["20m"], "modes": ["CW"], "url": "javascript:alert(1)"})
ok("no HTML or scripts get through", t["name"] == "img src=x" and t["url"] == "" and t["id"] == "x", t)

# ── which log a contact goes to (webapp) ───────────────────────────────
import webapp
W = types.SimpleNamespace(_next_serial=webapp.App._next_serial)
def fill(**k):
    b = {"call": "OK1AA", "contest_id": "auto", **k}; webapp.App._contest_fill(W, "u9", b); return b
ok("no contest open: normal log", "contest_id" not in fill(band="20m", mode="RTTY"))
N = q.contest_add("u9", "T", rules, "SP9X", "JO90", {}, {})
b1 = fill(band="20m", mode="RTTY", srx="5", exch={"zone": "15", "bad": "x"})
ok("open contest takes the contact", (b1["contest_id"], b1["stx"], b1["my_call"], b1["exch"]) == (N, 1, "SP9X", {"zone": "15"}), b1)
q.add_qso("u9", {**b1, "qso_date": "20270102", "time_on": "100000"})
ok("next number after it", fill(band="40m", mode="RTTY")["stx"] == 2)
ok("other band or mode: normal log", "contest_id" not in fill(band="30m", mode="RTTY") and "contest_id" not in fill(band="20m", mode="FT8"))
last = q.add_qso("u9", {**fill(band="40m", mode="RTTY"), "call": "OK2AA", "band": "40m", "mode": "RTTY", "qso_date": "20270102", "time_on": "100500"})
q.delete_qso("u9", last["id"]); ok("a number once sent is not given again", (last["stx"], fill(band="20m", mode="RTTY")["stx"]) == ("2", 3))
q.delete_all("u9", N); ok("empty contest starts from 001", fill(band="20m", mode="RTTY")["stx"] == 1)
q.contest_set("u9", N, open=False)
ok("contest ended: normal log", "contest_id" not in fill(band="20m", mode="RTTY"))

# ── FT8 with locators instead of reports ───────────────────────────────
ok("only the locator contests", [i for i, d in T.items() if c.grid_exchange(d) and "DG" in d["modes"]] == ["ww-digi", "arrl-digi", "cq-vhf"],
   [i for i, d in T.items() if c.grid_exchange(d) and "DG" in d["modes"]])
W.rig, W._get_band_for_freq = types.SimpleNamespace(freq=14074000), lambda hz: "20m" if hz == 14074000 else "30m"
grid = lambda: webapp.App._grid_contest(W, "u8")
ok("no contest: reports", not grid() and not webapp.App._grid_contest(W, None))
G = q.contest_add("u8", "WW", T["ww-digi"], "SP9X", "JO90", {}, {})
ok("WW Digi open: locators", grid())
W.rig.freq = 10136000; ok("band outside the contest: reports", not grid())
W.rig.freq = 14074000; q.contest_set("u8", G, open=False); ok("ended: reports", not grid())

# ── ADIF of PSK ────────────────────────────────────────────────────────
ok("JTTY is a submode of MFSK in ADIF", "<mode:4>MFSK<submode:4>JTTY" in webapp.qso_to_adif({"call": "OK1AA", "mode": "JTTY"}).replace(" ", "") and c.mode_class("JTTY") == "DG")
ok("PSK63 is a submode in ADIF", "<mode:3>PSK<submode:5>PSK63" in webapp.qso_to_adif({"call": "OK1AA", "mode": "PSK63"})
   and "submode" not in webapp.qso_to_adif({"call": "OK1AA", "mode": "FT8"}))
ok("USB is SSB in ADIF", "<mode:3>SSB<submode:3>USB" in webapp.qso_to_adif({"call": "OK1AA", "mode": "USB"}).replace(" ", ""))
FR = {("14.2900", "20m"): "14.290", ("14290000", "20m"): "14.290", ("14290", "20m"): "14.290", ("14.07615", "20m"): "14.07615", ("10120", "30m"): "10.120", ("10368.1", "3cm"): "10368.100",
      ("2320.1", "13cm"): "2320.100", ("1296.2", "23cm"): "1296.200", ("1296.2", ""): "1296.200", ("144.3", "2m"): "144.300", ("", "20m"): "", ("abc", ""): ""}
ok("frequencies in ADIF, microwaves too", {k: q.adif_freq(*k) for k in FR} == FR and q._normalize_freq_mhz("2320.1", "13cm") == "2320.1" and "<freq:8>2320.100" in webapp.qso_to_adif({"call": "OK1AA", "band": "13cm", "freq": "2320.1"}),
   {k: q.adif_freq(*k) for k in FR})

q.close()
print("ALL OK" if not bad else f"FAILED: {bad}"); sys.exit(bool(bad))
