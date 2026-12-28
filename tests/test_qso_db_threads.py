"""The QSO log is read from several threads at once (page start: worked
calls, own calls, mini-log, statistics). Every read must return the full
result - without a lock SQLite gave "bad parameter" or an EMPTY log.

Run: PYTHONIOENCODING=utf-8 python tests/test_qso_db_threads.py   (a few seconds)
"""
import _root
import collections, pathlib, sys, tempfile, threading
import qso_db as q
_dir = pathlib.Path(tempfile.mkdtemp())
q._db_path = lambda: _dir / "t.db"
N = 400
q.add_qsos_bulk("u", [{"call": f"DL{i%10}{chr(65+i//26)}{chr(65+i%26)}", "qso_date": "20260101",
                       "time_on": f"{i//60%24:02d}{i%60:02d}", "band": "20m", "mode": "FT8"} for i in range(N)])
total = q.list_qsos("u")["total"]; assert total == N, total
bad = collections.Counter()
jobs = {"calls": lambda: len(q.worked_calls("u", False)), "calls admin": lambda: len(q.worked_calls("u", True)),
        "list": lambda: q.list_qsos("u", per=8)["total"], "stats": lambda: q.stats("u")["total"],
        "worked_before": lambda: N if q.worked_before("u", "DL0AA", "20m")["worked"] else 0}
def run(name, f):
    for _ in range(150):
        getattr(q, "_WORKED_CACHE", {}).clear()
        try: r = f()
        except Exception as e: bad[f"{name}: {type(e).__name__} {e}"] += 1; continue
        if r != N: bad[f"{name}: {r} instead of {N}"] += 1
th = [threading.Thread(target=run, args=j) for j in list(jobs.items()) * 2]
[t.start() for t in th]; [t.join() for t in th]
print("ALL OK" if not bad else f"FAILED {dict(bad)}"); sys.exit(bool(bad))
