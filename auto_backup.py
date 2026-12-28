#!/usr/bin/env python3
"""
auto_backup.py - automatic safety copies of the QSO log, accounts and settings.

DATA/backups/hamctrl-<date>-<time>-<reason>-q<QSO count>.zip holds qso.db
(a consistent copy made by SQLite itself, checked before it is accepted),
config.json, users.json and .env. Made every night after 3:00 local time,
at the first start of a new program version and before anything that removes
or adds many contacts. Restoring only ADDS missing contacts to the log.
"""
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from pathlib import Path

_NAME = re.compile(r"^hamctrl-(\d{8}-\d{6})-(daily|update|manual|delete|restore|import)-q(\d+)\.zip$")
_FILES = ("config.json", "users.json", ".env")


class BackupError(Exception):
    def __init__(self, text, en=None):
        super().__init__(text)
        self.en = en or text        # for e-mails in English


class AutoBackup:
    KEEP_DAILY = 14      # days
    KEEP_OTHER = 10      # of each other kind
    KEEP_MONTHS = 12     # plus the newest copy of each month
    HOUR = 3

    def __init__(self, data_dir, db_path=None):
        self.data = Path(data_dir)
        self.db = Path(db_path) if db_path else self.data / "qso.db"
        self.dir = self.data / "backups"
        self.last_error = ""
        self._lock = threading.Lock()

    # ── list ──────────────────────────────────────────────────────────
    def list(self) -> list:
        """Newest first."""
        out = []
        if self.dir.is_dir():
            for f in self.dir.iterdir():
                m = _NAME.match(f.name)
                if m:
                    out.append({"name": f.name, "time": m.group(1), "reason": m.group(2),
                                "qso": int(m.group(3)), "size": f.stat().st_size})
        out.sort(key=lambda b: (b["time"], b["name"]), reverse=True)
        return out

    def path(self, name: str) -> Path:
        """Only a real backup name - never a path from outside the folder."""
        if not _NAME.match(str(name or "")):
            raise BackupError("Nie ma takiej kopii")
        p = self.dir / name
        if not p.is_file():
            raise BackupError("Nie ma takiej kopii")
        return p

    # ── create ────────────────────────────────────────────────────────
    def snapshot(self, reason: str) -> dict:
        """Make one copy. Raises BackupError if a GOOD copy can't be made;
        nothing older is removed in that case."""
        with self._lock:
            try:
                r = self._snapshot(reason)
                self.last_error = ""
            except BackupError as e:
                self.last_error = str(e)
                raise
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
                raise BackupError(self.last_error) from e
            try:
                self._prune()
            except Exception as e:
                print(f"[backup] cleanup error: {e}", flush=True)
            print(f"[backup] {r['name']} ({r['qso']} QSO)", flush=True)
            return r

    def _snapshot(self, reason):
        self.dir.mkdir(parents=True, exist_ok=True)
        for old in self.dir.glob("tmp-*"):          # left by a killed process
            shutil.rmtree(old, ignore_errors=True)
        tmp = Path(tempfile.mkdtemp(prefix="tmp-", dir=self.dir))
        try:
            count = 0
            files = [(self.data / n, n) for n in _FILES if (self.data / n).is_file()]
            if self.db.is_file():
                count = self._copy_db(self.db, tmp / "qso.db")
                files.insert(0, (tmp / "qso.db", "qso.db"))
            name = f"hamctrl-{time.strftime('%Y%m%d-%H%M%S')}-{reason}-q{count}.zip"
            if not _NAME.match(name):
                raise BackupError(f"bad name {name}")
            z = tmp / "out.zip"
            with open(z, "wb") as f:
                with zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as zf:
                    for src, arc in files:
                        zf.write(src, arc)
                f.flush()
                os.fsync(f.fileno())
            with zipfile.ZipFile(z) as zf:
                if zf.testzip() is not None:
                    raise BackupError("Kopia nie przeszla kontroli", "The copy failed the check")
            os.replace(z, self.dir / name)
            return {"name": name, "qso": count}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    @staticmethod
    def _copy_db(src_path: Path, dst_path: Path) -> int:
        src = sqlite3.connect(src_path.resolve().as_uri() + "?mode=rw", uri=True, timeout=10)
        dst = sqlite3.connect(str(dst_path))
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise BackupError("Baza logu QSO jest uszkodzona", "The QSO log database is damaged")
            return dst.execute("SELECT COUNT(*) FROM qso").fetchone()[0]
        except sqlite3.DatabaseError as e:
            raise BackupError("Baza logu QSO jest uszkodzona", "The QSO log database is damaged") from e
        finally:
            dst.close()
            src.close()

    # ── what to keep ──────────────────────────────────────────────────
    def _prune(self):
        all_ = self.list()
        keep, seen, months = set(), {}, {}
        for b in all_:                                  # newest first
            n = seen[b["reason"]] = seen.get(b["reason"], 0) + 1
            if n <= (self.KEEP_DAILY if b["reason"] == "daily" else self.KEEP_OTHER):
                keep.add(b["name"])
            months.setdefault(b["time"][:6], b["name"])
        keep.update(list(months.values())[:self.KEEP_MONTHS])
        if all_:                                        # the fullest log stays for good
            keep.add(max(all_, key=lambda b: b["qso"])["name"])
        for b in all_:
            if b["name"] not in keep:
                (self.dir / b["name"]).unlink()

    # ── schedule ──────────────────────────────────────────────────────
    def daily_due(self, now=None) -> bool:
        t = time.localtime(now)
        today = time.strftime("%Y%m%d", t)
        return t.tm_hour >= self.HOUR and not any(
            b["reason"] == "daily" and b["time"].startswith(today) for b in self.list())

    def on_start(self, build: str):
        """First start of another program version: copy before it changes anything."""
        mark = self.dir / "last_build.txt"
        try:
            if mark.is_file() and mark.read_text(encoding="utf-8").strip() == build:
                return
            if self.db.is_file():
                self.snapshot("update")
            self.dir.mkdir(parents=True, exist_ok=True)
            mark.write_text(build, encoding="utf-8")
        except Exception as e:
            print(f"[backup] copy at start failed: {e}", flush=True)

    def shrink_warning(self, before: list, count: int) -> tuple:
        """The log lost contacts although nobody deleted them in the program.
        `before` = list() from before the newest copy. Returns (pl, en) or ()."""
        for b in before:
            if b["reason"] == "delete":
                return ()
            if b["reason"] in ("daily", "update"):
                if b["qso"] >= 10 and count < b["qso"] * 0.9:
                    return (f"Log QSO nagle zmalał: jest {count} łączności, poprzednio było {b['qso']}. "
                            f"Kopie są w ADMIN -> BACKUP",
                            f"The QSO log suddenly shrank: {count} contacts now, {b['qso']} before. "
                            f"The copies are in ADMIN -> BACKUP")
                return ()
        return ()

    # ── restore ───────────────────────────────────────────────────────
    def read_log(self, name: str) -> list:
        """All contacts from one copy, as dicts."""
        return self._read(name, ("qso",))["qso"]

    def read_contests(self, name: str) -> dict:
        """Contest tables from one copy (empty when it is from before them)."""
        return self._read(name, ("contest", "contest_tpl"))

    def _read(self, name, tables) -> dict:
        out = {t: [] for t in tables}
        tmp = Path(tempfile.mkdtemp(prefix="hamctrl-restore-"))
        try:
            with zipfile.ZipFile(self.path(name)) as zf:
                if "qso.db" not in zf.namelist():
                    return out
                with zf.open("qso.db") as i, open(tmp / "qso.db", "wb") as o:
                    shutil.copyfileobj(i, o)
            c = sqlite3.connect(str(tmp / "qso.db"))
            try:
                c.row_factory = sqlite3.Row
                there = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for t in there.intersection(tables):
                    out[t] = [dict(r) for r in c.execute(
                        f"SELECT * FROM {t}" + (" ORDER BY qso_date, time_on" if t == "qso" else ""))]
                return out
            finally:
                c.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
