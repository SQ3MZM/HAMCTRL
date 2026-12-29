"""Every message the server can show to a user must have an English version
in public/js/srvmsg.js (the server itself always speaks Polish).

Run: PYTHONIOENCODING=utf-8 python tests/test_server_messages.py   (needs node)
"""
import _root
import ast, json, pathlib, re, subprocess, sys

KEYS = ("msg", "message", "error", "warning", "reason", "text", "testMsg")
# Already English, or not a sentence
SKIP = {"not authenticated", "user not found", "HTTP {}: {}", "HTTP {}", "pyaudio unavailable",
        "bad name {}", "{}: {}", "{} +{} QSO", "{}", "⛔ {}", "", "?"}

def variants(n):
    """All texts an expression can give, {} = something variable."""
    if isinstance(n, ast.Constant): return [n.value] if isinstance(n.value, str) else []
    if isinstance(n, ast.JoinedStr):
        return ["".join(v.value if isinstance(v, ast.Constant) else "{}" for v in n.values)]
    if isinstance(n, ast.IfExp): return variants(n.body) + variants(n.orelse)
    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
        return [a + b for a in (variants(n.left) or ["{}"]) for b in (variants(n.right) or ["{}"])]
    return []

def collect(path):
    out = {}
    def add(n, e):
        for s in variants(e): out.setdefault(s, n.lineno)
    for n in ast.walk(ast.parse(open(path, encoding="utf-8").read())):
        if isinstance(n, ast.Dict):
            for k, v in zip(n.keys, n.values):
                if isinstance(k, ast.Constant) and k.value in KEYS: add(n, v)
        elif isinstance(n, ast.Return) and isinstance(n.value, ast.Tuple) and len(n.value.elts) == 2 \
                and isinstance(n.value.elts[0], ast.Constant) and n.value.elts[0].value in (False, None):
            add(n, n.value.elts[1])
        elif isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "msg_err" for t in n.targets): add(n, n.value)
        elif isinstance(n, ast.Return) and path == "digi.py" and isinstance(n.value, ast.Constant): add(n, n.value)
        elif isinstance(n, ast.Call) and getattr(n.func, "id", "") == "fail": add(n, n.args[0])
        elif isinstance(n, ast.Raise) and isinstance(n.exc, ast.Call) and n.exc.args: add(n, n.exc.args[0])
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            if n.func.attr == "_drop_ptt": add(n, n.args[0])
            elif n.func.attr in ("_toast_user", "_admin_alert"): add(n, n.args[1])
            elif n.func.attr == "add" and getattr(n.func.value, "attr", "") == "_audit" and len(n.args) > 3: add(n, n.args[3])
            elif n.func.attr == "append" and getattr(n.func.value, "id", "") == "restored": add(n, n.args[0])
    return out

def wanted():
    want = {}
    for f in ("webapp.py", "dxcluster.py", "auto_backup.py", "contest.py", "digi.py", "tunnel_manager.py"):
        for s, line in collect(f).items():
            if s not in SKIP: want.setdefault(s, f"{f}:{line}")
    return want

JS = """
global.window=global; global.document={documentElement:{lang:'en'}}; global.Response=function(){};
Response.prototype.json=async()=>({}); require(process.argv[1]); let d='';
process.stdin.on('data',c=>d+=c).on('end',()=>console.log(JSON.stringify(JSON.parse(d).map(s=>SrvMsg.text(s)))));
"""

if __name__ == "__main__":
    want = wanted()
    samples = [s.replace("{}", "Q7") for s in want]
    r = subprocess.run(["node", "-e", JS, str(pathlib.Path("public/js/srvmsg.js").resolve())], timeout=60,
                       input=json.dumps(samples), capture_output=True, text=True, encoding="utf-8")
    if r.returncode: sys.exit(r.stderr)
    bad = 0
    for (s, where), a, b in zip(want.items(), samples, json.loads(r.stdout)):
        if a == b or a.count("Q7") != b.count("Q7") or re.search(r"[ąćęłńóśźż]", b):
            bad += 1; print(f"FAIL {where} {s!r} -> {b!r}")
    print(f"ALL OK ({len(want)} messages)" if not bad else f"FAILED: {bad} of {len(want)}")
    sys.exit(bool(bad))
