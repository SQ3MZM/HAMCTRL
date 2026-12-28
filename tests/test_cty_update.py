"""The weekly country list update must never replace a good list with a bad one.

Run: PYTHONIOENCODING=utf-8 python tests/test_cty_update.py   (no network needed)
"""
import _root
import pathlib, sys, tempfile
import cty_update as c
B = pathlib.Path(_root.ROOT) / "public/js/cty_data.js"
ver, rows = c.load(B); bad = 0
def ok(name, cond):
    global bad
    print(("OK    " if cond else "FAIL  ") + name); bad += not cond
def dat(rows, v):       # the list written back in cty.dat form
    out = ""
    for n, m, k, p, e, cq, itu, own in rows:
        z = {x.split(":")[0]: "({})[{}]".format(*x.split(":")[1:]) for x in own.split()}
        calls = [a + z.get(a, "") for a in p.split() + ["=" + x for x in e.split()]] + (["=VER" + v] if m == "SP" else [])
        out += f"{n}: {cq}: {itu}: {k}: 0: 0: 0: {m}:\n {','.join(calls)};\n"
    return out
D = pathlib.Path(tempfile.mkdtemp()); L = c.CtyList(B, D)
ok(f"shipped list {ver}, {len(rows)} countries", L.path == B and len(rows) > 330 and L.due())
good = dat(rows, "20990101")
ok("list survives the round trip", c.parse(good) == ("20990101", rows))
ok("same version: nothing replaced, next check in a week", not L.update(lambda: dat(rows, ver)) and L.path == B and not L.due())
def refused(name, text):
    try: L.update(lambda: text); r = False
    except Exception: r = True
    ok("refused: " + name, r and L.path == B and not L.own.exists())
refused("web page instead of the list", "<html>404</html>")
refused("cut-off file", good[:len(good) // 2])
refused("half of the countries", dat(rows[:200] + [r for r in rows[200:] if r[1] in c.KNOWN], "20990101"))
refused("script in a name", good.replace("Mauritius", "</script><script>x"))
refused("Poland's prefix elsewhere", dat([[("Germany" if r[1] == "SP" else r[0])] + r[1:] for r in rows], "20990101"))
refused("few prefixes", dat([[*r[:3], (r[3] if r[1] in c.KNOWN else r[3].split(" ")[0]), *r[4:]] if len(r[3]) < 200 or r[1] in c.KNOWN
                              else [*r[:3], "", *r[4:]] for r in rows], "20990101"))
ok("newer list taken", L.update(lambda: dat([[*r[:3], r[3] + (" ZZ9" if r[1] == "SP" else ""), *r[4:]] for r in rows], "20990101"))
   and L.path == L.own and L.version == "20990101" and "ZZ9" in L.own.read_text())
ok("still used after a restart", c.CtyList(B, D).path == L.own)
L.own.write_text(L.own.read_text()[:5000]); ok("damaged file: back to the shipped list", c.CtyList(B, D).path == B)
L.own.write_text(c.render("20200101", rows)); ok("newer program version wins over an old download", c.CtyList(B, D).path == B)
L.own.write_text(c.render("20990101", [r[:5] for r in rows])); ok("newer list without zones: the shipped one is used", c.CtyList(B, D).path == B)
print("ALL OK" if not bad else f"FAILED: {bad}"); sys.exit(bool(bad))
