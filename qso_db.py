"""
qso_db.py — SQLite backend for the QSO Log

One .db file for all users, but every QSO has a user_id — isolation
per user at the SQL query level.

Thread-safe: each connection is created in the thread that uses it
(check_same_thread=False + WAL mode for concurrent reads).
"""

import json
import sqlite3
import uuid
import time
import csv
import io
from datetime import datetime, timezone
from pathlib import Path


# ── Database path ───────────────────────────────────────────────────────────
def _db_path() -> Path:
    """Data directory from config.DATA (APPDATA when installed under Program Files).

    NOTE — THIS IS WHERE A BUG ONCE CAUSED THE LOG TO BE LOST ON UPDATE:
    the code used to import 'DATA_DIR', but config.py exports 'DATA'. The
    import ALWAYS raised ImportError, so the database fell back to a path
    next to the script — i.e. Program Files, from where every new installer
    deleted it. The other modules (cert, config, accounts) used the correct
    name and survived updates — hence the confusing impression that "only
    the log" was disappearing.
    """
    try:
        from config import DATA
        return Path(DATA) / "qso.db"
    except Exception as _e:
        # Fallback next to the script — when installed under Program Files
        # this is the exact location every update will wipe the log from.
        # Loud warning so this situation never goes unnoticed again.
        _p = Path(__file__).parent / "qso.db"
        print(f"[qso_db] WARNING: cannot read the data directory ({_e}). "
              f"QSO database goes to {_p} — when installed under Program "
              f"Files, an update MAY DELETE IT!", flush=True)
        return _p


# ── Schema ────────────────────────────────────────────────────────────────────
_SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous  = FULL;

CREATE TABLE IF NOT EXISTS qso (
    id              TEXT PRIMARY KEY,
    user_id         TEXT NOT NULL,
    call            TEXT NOT NULL,
    qso_date        TEXT NOT NULL,
    time_on         TEXT NOT NULL,
    time_off        TEXT NOT NULL,
    band            TEXT DEFAULT '',
    mode            TEXT DEFAULT '',
    freq            TEXT DEFAULT '',
    rst_sent        TEXT DEFAULT '599',
    rst_rcvd        TEXT DEFAULT '599',
    gridsquare      TEXT DEFAULT '',
    my_call         TEXT DEFAULT '',
    my_gridsquare   TEXT DEFAULT '',
    power           TEXT DEFAULT '',
    comment         TEXT DEFAULT '',
    source          TEXT DEFAULT 'manual',
    created_at      TEXT NOT NULL,
    cloudlog_id     TEXT DEFAULT '',
    prop_mode       TEXT DEFAULT '',
    sat_name        TEXT DEFAULT '',
    sat_mode        TEXT DEFAULT '',
    freq_rx         TEXT DEFAULT '',
    band_rx         TEXT DEFAULT '',
    name            TEXT DEFAULT '',
    qth             TEXT DEFAULT '',
    dxcc            TEXT DEFAULT '',
    country         TEXT DEFAULT '',
    cont            TEXT DEFAULT '',
    cqz             TEXT DEFAULT '',
    ituz            TEXT DEFAULT '',
    state           TEXT DEFAULT '',
    iota            TEXT DEFAULT '',
    qsl_sent        TEXT DEFAULT '',
    qsl_rcvd        TEXT DEFAULT '',
    lotw_qsl_sent   TEXT DEFAULT '',
    lotw_qsl_rcvd   TEXT DEFAULT '',
    lotw_qslsdate   TEXT DEFAULT '',
    lotw_qslrdate   TEXT DEFAULT '',
    eqsl_qsl_sent   TEXT DEFAULT '',
    eqsl_qsl_rcvd   TEXT DEFAULT '',
    pota_ref        TEXT DEFAULT '',
    sota_ref        TEXT DEFAULT '',
    wwff_ref        TEXT DEFAULT ''
);

-- One contest entry of one operator. def = the rules frozen at the start
-- (contest.py), my = own values of the exchange, station = data for the log
-- sent to the organiser, nrs = highest number per band of deleted contacts. Its contacts are the qso rows with this contest_id.
CREATE TABLE IF NOT EXISTS contest (
    id       TEXT PRIMARY KEY,
    user_id  TEXT NOT NULL,
    name     TEXT NOT NULL,
    def      TEXT NOT NULL,
    call     TEXT DEFAULT '',
    grid     TEXT DEFAULT '',
    my       TEXT DEFAULT '{}',
    station  TEXT DEFAULT '{}',
    started  TEXT NOT NULL,
    ended    TEXT DEFAULT '',
    nrs      TEXT DEFAULT ''
);

-- Contest templates made by the operators
CREATE TABLE IF NOT EXISTS contest_tpl (
    user_id  TEXT NOT NULL,
    id       TEXT NOT NULL,
    def      TEXT NOT NULL,
    PRIMARY KEY (user_id, id)
);

-- Uploads to Cloudlog / ClubLog still to be done (see webapp._upload_tick)
CREATE TABLE IF NOT EXISTS qso_upload (
    qso_id    TEXT NOT NULL,
    service   TEXT NOT NULL,
    user_id   TEXT NOT NULL,
    created   REAL NOT NULL,
    tries     INTEGER DEFAULT 0,
    next_try  REAL DEFAULT 0,
    PRIMARY KEY (qso_id, service)
);

CREATE INDEX IF NOT EXISTS idx_qso_user      ON qso(user_id);
CREATE INDEX IF NOT EXISTS idx_qso_user_date ON qso(user_id, qso_date);
CREATE INDEX IF NOT EXISTS idx_qso_user_call ON qso(user_id, call);
CREATE INDEX IF NOT EXISTS idx_qso_user_band ON qso(user_id, band);
CREATE INDEX IF NOT EXISTS idx_qso_user_mode ON qso(user_id, mode);
"""

_conn = None

import threading as _threading

# Lock protecting the shared SQLite connection. Since heavy operations
# (bulk import, delete_all, list_qsos) are called via asyncio.to_thread,
# two threads could write at the same time. SQLite serializes internally,
# but an explicit lock eliminates races at the cursor/transaction level.
_conn_lock = _threading.RLock()


def _locked(f):
    """All calls share one connection between threads; without the lock two at a
    time could fail or come back EMPTY (seen at page start)."""
    import functools
    @functools.wraps(f)
    def w(*args, **kw):
        with _conn_lock:
            return f(*args, **kw)
    return w



def _get_conn() -> sqlite3.Connection:
    global _conn
    with _conn_lock:
        if _conn is None:
            path = _db_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            # Explicitly show WHERE the log lives — so it's immediately
            # visible whether it's in APPDATA (survives updates) or next to
            # the EXE (gets wiped).
            _existed = path.exists()
            print(f"[qso_db] QSO log: {path} "
                  f"({'exists' if _existed else 'new - empty'})", flush=True)
            _conn = sqlite3.connect(str(path), check_same_thread=False,
                                     timeout=10.0)
            _conn.row_factory = sqlite3.Row
            # WAL: much better concurrency (readers don't block the writer)
            # + resilience against corruption on crash.
            try:
                _conn.execute("PRAGMA journal_mode=WAL")
                # FULL: every saved QSO is on the disk before we go on (power cut)
                _conn.execute("PRAGMA synchronous=FULL")
                _conn.execute("PRAGMA busy_timeout=10000")
            except Exception as e:
                print(f"[qso_db] PRAGMA error: {e}", flush=True)
            _conn.executescript(_SCHEMA)
            _conn.commit()
            _migrate(_conn)
        return _conn


# Columns added AFTER the first release — CREATE TABLE IF NOT EXISTS won't
# add them to an already-existing database (SQLite creates the table only
# once), so they have to be added manually via ALTER TABLE. Safe: DEFAULT ''
# on existing rows, no data is touched. See the comment at _db_path() — this
# file is the real contact log, so migration must be additive, never
# destructive.
_NEW_COLUMNS = {
    "prop_mode": "TEXT DEFAULT ''",
    "sat_name":  "TEXT DEFAULT ''",
    "sat_mode":  "TEXT DEFAULT ''",
    "freq_rx":   "TEXT DEFAULT ''",
    "band_rx":   "TEXT DEFAULT ''",
    # NAME/QTH/COUNTRY — filled in manually or (COUNTRY/CONT already now)
    # locally from the prefix table (dxcc.js); DXCC/CQZ/ITUZ/STATE/IOTA are
    # meant to eventually come from a QRZ/HamQTH lookup (not implemented
    # yet - fields are ready for that data).
    "name":          "TEXT DEFAULT ''",
    "qth":           "TEXT DEFAULT ''",
    "dxcc":          "TEXT DEFAULT ''",
    "country":       "TEXT DEFAULT ''",
    "cont":          "TEXT DEFAULT ''",
    "cqz":           "TEXT DEFAULT ''",
    "ituz":          "TEXT DEFAULT ''",
    "state":         "TEXT DEFAULT ''",
    "iota":          "TEXT DEFAULT ''",
    # QSL tracking — fields ready, no UI yet (activation later: needs
    # LoTW/eQSL integration before there's anything real to write here).
    "qsl_sent":      "TEXT DEFAULT ''",
    "qsl_rcvd":      "TEXT DEFAULT ''",
    "lotw_qsl_sent": "TEXT DEFAULT ''",
    "lotw_qsl_rcvd": "TEXT DEFAULT ''",
    "lotw_qslsdate": "TEXT DEFAULT ''",
    "lotw_qslrdate": "TEXT DEFAULT ''",
    "eqsl_qsl_sent": "TEXT DEFAULT ''",
    "eqsl_qsl_rcvd": "TEXT DEFAULT ''",
    # Activation program references — fields ready, no UI yet (activation later).
    "pota_ref":      "TEXT DEFAULT ''",
    "sota_ref":      "TEXT DEFAULT ''",
    "wwff_ref":      "TEXT DEFAULT ''",
    # Contests: contest_id = row in the contest table ('' = the normal log),
    # contest = its name for ADIF, stx/srx = serial numbers, exch = the rest
    # of the received exchange as JSON.
    "contest_id":    "TEXT DEFAULT ''",
    "contest":       "TEXT DEFAULT ''",
    "stx":           "TEXT DEFAULT ''",
    "srx":           "TEXT DEFAULT ''",
    "exch":          "TEXT DEFAULT ''",
}

# Fields added TOGETHER WITH prop_mode/sat_* (satellite) - but the ones
# below don't have UI for manual entry yet (except NAME/QTH/COUNTRY - see
# qsolog.js openNew/openEdit/saveQSO). Kept as a shared list so
# add_qso/update_qso/bulk handle them identically without repeating 20
# field names in every function.
_EXTRA_FIELDS = [
    "name", "qth", "dxcc", "country", "cont", "cqz", "ituz", "state", "iota",
    "qsl_sent", "qsl_rcvd", "lotw_qsl_sent", "lotw_qsl_rcvd",
    "lotw_qslsdate", "lotw_qslrdate", "eqsl_qsl_sent", "eqsl_qsl_rcvd",
    "pota_ref", "sota_ref", "wwff_ref",
]


_CONTEST_FIELDS = ["contest_id", "contest", "stx", "srx", "exch"]


def _contest_value(k, v) -> str:
    if k == "exch" and isinstance(v, dict):
        v = json.dumps(v, ensure_ascii=False) if v else ""
    return str(v or "")[:500]


def _migrate(conn: sqlite3.Connection) -> None:
    existing = {row[1] for row in conn.execute("PRAGMA table_info(qso)").fetchall()}
    for col, decl in _NEW_COLUMNS.items():
        if col not in existing:
            conn.execute(f"ALTER TABLE qso ADD COLUMN {col} {decl}")
            print(f"[qso_db] migration: added column '{col}'", flush=True)
    if "nrs" not in {row[1] for row in conn.execute("PRAGMA table_info(contest)")}:
        conn.execute("ALTER TABLE contest ADD COLUMN nrs TEXT DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_qso_contest ON qso(user_id, contest_id)")
    conn.commit()


def _row(r) -> dict:
    """A contact as stored, its bands always written like "20m"."""
    d = dict(r)
    for k in ("band", "band_rx"):
        d[k] = str(d[k] or "").lower()
    return d


# A filter or a "worked before" question for one of these covers all of them
_MODE_GROUPS = (("SSB", "USB", "LSB"), ("CW", "CW-R"), ("RTTY", "RTTY-R"))


def mode_group(mode) -> tuple:
    m = str(mode or "").upper()
    return next((g for g in _MODE_GROUPS if m in g), (m,))


# ── CRUD ──────────────────────────────────────────────────────────────────────
def export_all_rows() -> list:
    """Every QSO of every operator as plain dicts - for the admin backup
    (2026-11-14). Restored with add_qsos_bulk (duplicate-safe)."""
    with _conn_lock:
        conn = _get_conn()
        cur = conn.execute("SELECT * FROM qso ORDER BY qso_date, time_on")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def add_qsos_bulk(user_id: str, qsos: list) -> dict:
    """
    Insert many QSOs at once — efficient bulk insert.
    Called via asyncio.to_thread (ADIF import takes seconds), so protected
    by a lock against concurrent writes from another thread.
    """
    globals().pop("_WORKED_CACHE", None)   # QSO import — invalidate the worked-calls cache
    import uuid as _uuid
    from datetime import datetime as _dt

    inserted = 0
    skipped  = 0
    dupes    = 0
    now      = _dt.utcnow().strftime("%Y%m%d%H%M%S")

    with _conn_lock, _get_conn() as conn:
        for data in qsos:
            try:
                qso_id   = str(_uuid.uuid4())
                call     = str(data.get("call", "")).upper().strip()
                if not call:
                    skipped += 1
                    continue

                _band = str(data.get("band") or "").strip().lower()
                _mode = str(data.get("mode", "")).upper()
                _date = str(data.get("qso_date", now[:8]))
                _time = str(data.get("time_on", "000000"))

                # DUPLICATE CHECK — don't insert the same contact twice
                # (e.g. when re-importing the same file). A QSO is a
                # duplicate when the call, band, mode, date, and time match
                # within +-2 minutes (different programs record time
                # slightly differently). Time is compared as HHMM, with
                # tolerance.
                _t4 = (_time + "0000")[:4]        # HHMM
                try:
                    _tmin = int(_t4[:2]) * 60 + int(_t4[2:4])
                except ValueError:
                    _tmin = -999
                existing = conn.execute(
                    "SELECT time_on, contest_id, stx FROM qso WHERE user_id=? AND UPPER(call)=? "
                    "AND LOWER(band)=? AND UPPER(mode)=? AND qso_date=?",
                    (user_id, call, _band, _mode, _date)
                ).fetchall()
                is_dupe = False
                for et, _ecid, _estx in existing:
                    # From a backup: the same contact is in the same log and
                    # has the same number (an ADIF file knows neither)
                    if "contest_id" in data and (_ecid, _estx) != (
                            str(data["contest_id"] or ""), str(data.get("stx") or "")):
                        continue
                    _et4 = (str(et) + "0000")[:4]
                    try:
                        _emin = int(_et4[:2]) * 60 + int(_et4[2:4])
                    except ValueError:
                        continue
                    if _tmin != -999 and abs(_emin - _tmin) <= 2:
                        is_dupe = True
                        break
                if is_dupe:
                    dupes += 1
                    continue

                bulk_row = {
                    "id": qso_id, "user_id": user_id, "call": call,
                    "qso_date": _date, "time_on": _time,
                    "time_off": str(data.get("time_off", data.get("time_on", "000000"))),
                    "band": _band, "mode": _mode,
                    "freq":          str(data.get("freq", "")),
                    "rst_sent":      str(data.get("rst_sent", "")),
                    "rst_rcvd":      str(data.get("rst_rcvd", "")),
                    "gridsquare":    str(data.get("gridsquare", "")),
                    "my_call":       str(data.get("my_call", "")),
                    "my_gridsquare": str(data.get("my_gridsquare", "")),
                    "power":         str(data.get("power", "")),
                    "comment":       str(data.get("comment", "")),
                    "source":        str(data.get("source", "adif_import")),
                    "created_at":    now,
                    "prop_mode":     str(data.get("prop_mode", "")).upper(),
                    "sat_name":      str(data.get("sat_name", "")).upper(),
                    "sat_mode":      str(data.get("sat_mode", "")).upper(),
                    "freq_rx":       str(data.get("freq_rx", "")),
                    "band_rx":       str(data.get("band_rx") or "").lower(),
                    **{k: str(data.get(k, "")) for k in _EXTRA_FIELDS},
                    **{k: _contest_value(k, data.get(k)) for k in _CONTEST_FIELDS},
                }
                cols = ", ".join(bulk_row.keys())
                placeholders = ", ".join(f":{k}" for k in bulk_row.keys())
                conn.execute(f"INSERT INTO qso ({cols}) VALUES ({placeholders})", bulk_row)
                inserted += 1
            except Exception:
                skipped += 1
    return {"inserted": inserted, "skipped": skipped, "duplicates": dupes}


_MICROWAVE = {"23cm", "13cm", "9cm", "6cm", "3cm", "1.2cm", "6mm", "4mm", "2.5mm", "2mm", "1mm"}


def _mhz(freq, band=""):
    """Number of MHz from MHz, kHz or Hz, None when it is not a number. The
    band tells 10368 MHz (3cm) from 10120 kHz (30m)."""
    try:
        v = float(str(freq or "").strip())
    except ValueError:
        return None
    if v > 1_000_000:
        return v / 1e6
    band = str(band or "").lower()
    if v > 1000 and band not in _MICROWAVE and not (not band and 1240 <= v <= 1300):
        return v / 1e3
    return v


def _normalize_freq_mhz(freq, band="") -> str:
    """The 'freq' field is stored in MHz ("21.095"), whatever unit came in.
    Anything that is not a plain number is left untouched."""
    v = _mhz(freq, band)
    return str(freq or "").strip() if v is None else f"{v:.6f}".rstrip("0").rstrip(".")


def adif_freq(freq, band="") -> str:
    """MHz for ADIF with at least three decimals: 14.290"""
    v = _mhz(freq, band)
    if not v:
        return ""
    whole, dec = f"{v:.6f}".split(".")
    return f"{whole}.{dec.rstrip('0').ljust(3, '0')}"


@_locked
def add_qso(user_id: str, data: dict) -> dict:
    """Add a QSO to the database. Returns the saved QSO with its id, or the
    one already there with duplicate=True (nothing was saved then)."""
    globals().pop("_WORKED_CACHE", None)   # new QSO — invalidate the worked-calls cache
    conn = _get_conn()
    qso_id    = str(uuid.uuid4())
    now_utc   = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    qso_date  = data.get("qso_date", "")
    time_on   = data.get("time_on", "")
    time_off  = data.get("time_off", time_on)
    call      = (data.get("call") or "").strip().upper()

    if not call or not qso_date or not time_on:
        # NOTE: this message reaches the browser as-is — webapp.py's
        # /api/qsolog POST returns str(e) directly in the error response
        # body, and qsolog.js's saveQSO() displays res.error raw with no
        # I18n lookup. Kept in Polish deliberately, do not translate.
        raise ValueError("Brak wymaganych pól: call, qso_date, time_on")

    # DUPLICATE GUARD (2026-10-20): the auto-QSO engine logs
    # on RR73 (qso_complete=True -> _log_completed_auto_qso -> abort_qso(),
    # see webapp.py) and goes back to IDLE - but the partner's own closing
    # message (R-xx or 73) can still be in flight and arrive a moment
    # later. Since we're IDLE again by then, on_decode() treats it as a
    # FRESH 'new_caller' (see its own comment on this exact failure mode)
    # and the automation logs the "same" QSO a second time - add_qsos_bulk
    # already guards this for CSV/ADIF imports, this single-row path never
    # did. Only suppresses an EXACT call+band+mode repeat within a short
    # window (a genuine second contact with the same station on the same
    # band/mode minutes later is vanishingly rare in practice, and a
    # parsing hiccup here fails OPEN - i.e. still logs the QSO - rather
    # than ever silently dropping a real one).
    band = str(data.get("band") or "").strip().lower()
    mode = data.get("mode") or ""
    contest_id = _contest_value("contest_id", data.get("contest_id"))
    # In a contest only a double click is stopped - a real second contact is
    # kept (marked as a duplicate there), because its number has been sent.
    # The same outside a contest, except FT8/FT4: there the automation and the
    # LOG button may both save one contact.
    _DUP_WINDOW_S = 300 if data.get("source") == "auto" or (
        not contest_id and mode.upper() in ("FT8", "FT4")) else 20
    try:
        _new_dt = datetime.strptime(qso_date + time_on.ljust(6, "0"), "%Y%m%d%H%M%S")
        _dup_row = None
        _candidates = conn.execute(
            "SELECT * FROM qso WHERE user_id=? AND UPPER(call)=? AND LOWER(band)=? AND mode=? "
            "AND contest_id=? ORDER BY qso_date DESC, time_on DESC LIMIT 5",
            (user_id, call, band, mode, contest_id)
        ).fetchall()
        # DIAGNOSTIC (2026-10-21: 3 entries for the same call/band/mode within well under 300s -
        # the guard above SHOULD have caught #2 and #3 but apparently
        # didn't; this logs the exact values compared so the next
        # occurrence shows WHY (case mismatch on band/mode, a band/freq
        # momentarily reading as "" instead of the real band, source=""
        # vs "auto", etc. instead of guessing again).
        print(f"[qso_db] add_qso dup-check: incoming call={call!r} band={band!r} "
              f"mode={mode!r} qso_date={qso_date!r} time_on={time_on!r} "
              f"-> {len(_candidates)} same call+band+mode row(s) found")
        for _r in _candidates:
            try:
                _existing_dt = datetime.strptime(_r["qso_date"] + _r["time_on"].ljust(6, "0"), "%Y%m%d%H%M%S")
            except (ValueError, TypeError):
                print(f"[qso_db] dup-check: existing row {_r['id']} has "
                      f"unparseable qso_date/time_on ({_r['qso_date']!r}/{_r['time_on']!r})")
                continue
            _delta = (_new_dt - _existing_dt).total_seconds()
            print(f"[qso_db] dup-check: existing row {_r['id']} "
                  f"band={_r['band']!r} mode={_r['mode']!r} "
                  f"time_on={_r['time_on']!r} delta={_delta:.0f}s")
            if abs(_delta) <= _DUP_WINDOW_S:
                _dup_row = _r
                break
        if _dup_row is not None:
            print(f"[qso_db] duplicate QSO suppressed: {call} {band} {mode} "
                  f"within {_DUP_WINDOW_S}s of an existing entry ({_dup_row['id']})")
            return {**_row(_dup_row), "duplicate": True}
    except (ValueError, TypeError) as _e:
        print(f"[qso_db] dup-check: skipped (fail-open), could not parse "
              f"qso_date/time_on: {_e}")
        pass  # qso_date/time_on in an unexpected format - fail open, insert normally

    row = {
        "id":            qso_id,
        "user_id":       user_id,
        "call":          call,
        "qso_date":      qso_date,
        "time_on":       time_on,
        "time_off":      time_off,
        "band":          band,
        "mode":          mode,
        "freq":          _normalize_freq_mhz(data.get("freq", ""), band),
        "rst_sent":      data.get("rst_sent", "599"),
        "rst_rcvd":      data.get("rst_rcvd", "599"),
        "gridsquare":    (data.get("gridsquare") or "").upper(),
        "my_call":       (data.get("my_call") or "").upper(),
        "my_gridsquare": (data.get("my_gridsquare") or "").upper(),
        "power":         data.get("power", ""),
        "comment":       data.get("comment", ""),
        "source":        data.get("source", "manual"),
        "created_at":    now_utc,
        "cloudlog_id":   data.get("cloudlog_id", ""),
        # Lacznosc satelitarna (ADIF): PROP_MODE=SAT, SAT_NAME/SAT_MODE opisuja
        # satelite, FREQ_RX/BAND_RX to downlink (istniejace freq/band = uplink).
        "prop_mode":     (data.get("prop_mode") or "").strip().upper(),
        "sat_name":      (data.get("sat_name") or "").strip().upper(),
        "sat_mode":      (data.get("sat_mode") or "").strip().upper(),
        "freq_rx":       data.get("freq_rx", ""),
        "band_rx":       data.get("band_rx", ""),
        # NAME/QTH/geo/QSL/activation refs — see the comment at _NEW_COLUMNS.
        # Values are stored as received (no case-forcing - NAME/QTH/COUNTRY
        # are proper names, uppercasing them would mangle them).
        **{k: data.get(k, "") for k in _EXTRA_FIELDS},
        **{k: _contest_value(k, data.get(k)) for k in _CONTEST_FIELDS},
    }

    # Columns built FROM row ITSELF (not a manually maintained VALUES list) -
    # eliminates a whole class of "forgot to add the new field to VALUES
    # after adding it to row" bugs (exactly what already had to be fixed once
    # during a migration).
    cols = ", ".join(row.keys())
    placeholders = ", ".join(f":{k}" for k in row.keys())
    conn.execute(f"INSERT INTO qso ({cols}) VALUES ({placeholders})", row)
    conn.commit()
    return dict(row)


# ── Rescue: a QSO that could not be written to the database ──────────────────
def _rescue_path() -> Path:
    return _db_path().with_name("qso_rescue.jsonl")


def rescue_qso(user_id: str, data: dict) -> None:
    """Keep the contact in a plain text file; rescue_import() puts it in the
    log as soon as the database works again."""
    import json, os
    with _conn_lock, open(_rescue_path(), "a", encoding="utf-8") as f:
        f.write(json.dumps({**data, "user_id": user_id}, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


@_locked
def rescue_import() -> int:
    """Returns how many contacts came back. The file is kept (renamed)."""
    import json, time
    p = _rescue_path()
    if not p.exists():
        return 0
    n = 0
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue                       # cut-off last line
        try:
            add_qso(d.pop("user_id"), d)   # raises when the database still fails
        except (ValueError, KeyError) as e:
            print(f"[qso_db] rescue: skipped a bad record: {e}", flush=True)
            continue
        n += 1
    p.rename(p.with_name(f"qso_rescue-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"))
    return n


# ── Upload queue (Cloudlog / ClubLog) ─────────────────────────────────────────
UPLOAD_HELD = 9e12      # next_try of uploads waiting for the user to fix the login


@_locked
def upload_add(user_id: str, qso_id: str, service: str, now: float) -> None:
    conn = _get_conn()
    held = conn.execute("SELECT 1 FROM qso_upload WHERE user_id=? AND service=? AND next_try>=?",
                        (user_id, service, UPLOAD_HELD)).fetchone()
    conn.execute("INSERT OR IGNORE INTO qso_upload (qso_id, service, user_id, created, next_try) "
                 "VALUES (?,?,?,?,?)", (qso_id, service, user_id, now, UPLOAD_HELD if held else 0))
    conn.commit()


@_locked
def upload_due(now: float) -> list:
    return [dict(r) for r in _get_conn().execute(
        "SELECT * FROM qso_upload WHERE next_try<=? ORDER BY tries, created LIMIT 200", (now,)).fetchall()]


@_locked
def upload_done(row: dict, sent: bool = True) -> None:
    conn = _get_conn()
    conn.execute("DELETE FROM qso_upload WHERE qso_id=? AND service=?", (row["qso_id"], row["service"]))
    if sent:       # the service works again - the rest needn't wait any longer
        conn.execute("UPDATE qso_upload SET next_try=0 WHERE user_id=? AND service=? AND next_try<?",
                     (row["user_id"], row["service"], UPLOAD_HELD))
    conn.commit()


@_locked
def upload_later(row: dict, next_try: float) -> None:
    """Try this one again later - and don't bother the same service with the
    operator's other waiting contacts before that."""
    conn = _get_conn()
    conn.execute("UPDATE qso_upload SET tries=tries+1 WHERE qso_id=? AND service=?",
                 (row["qso_id"], row["service"]))
    conn.execute("UPDATE qso_upload SET next_try=? WHERE user_id=? AND service=? AND next_try<?",
                 (next_try, row["user_id"], row["service"], next_try))
    conn.commit()


@_locked
def upload_release(user_id: str, service: str) -> None:
    """The user saved the login data again - send everything that waits."""
    conn = _get_conn()
    conn.execute("UPDATE qso_upload SET next_try=0, tries=0 WHERE user_id=? AND service=?",
                 (user_id, service))
    conn.commit()


@_locked
def close() -> None:
    """Clean shutdown: merge the WAL into qso.db and close it."""
    global _conn
    if _conn is not None:
        _conn.commit()
        _conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        _conn.close()
        _conn = None


@_locked
def get_qso(user_id: str, qso_id: str, is_admin: bool = False) -> dict | None:
    """Fetch a single QSO."""
    conn = _get_conn()
    if is_admin:
        row = conn.execute("SELECT * FROM qso WHERE id=?", (qso_id,)).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM qso WHERE id=? AND user_id=?", (qso_id, user_id)).fetchone()
    return _row(row) if row else None


def valid_date(s) -> bool:
    try:
        return len(str(s)) == 8 and bool(datetime.strptime(str(s), "%Y%m%d"))
    except ValueError:
        return False


def valid_time(s) -> bool:
    s = str(s or "")
    try:
        return len(s) in (4, 6) and s.isdigit() and bool(datetime.strptime(s.ljust(6, "0"), "%H%M%S"))
    except ValueError:
        return False


@_locked
def update_qso(user_id: str, qso_id: str, data: dict, is_admin: bool = False) -> bool:
    """Update a QSO. Returns True if it was found and updated."""
    conn  = _get_conn()
    call  = (data.get("call") or "").strip().upper()
    if not call:
        # NOTE: same as in add_qso — this reaches the browser verbatim via
        # the PUT /api/qsolog/<id> error response. Kept in Polish, do not
        # translate.
        raise ValueError("Brak znaku wywoławczego")

    old = get_qso(user_id, qso_id, is_admin)
    if not old:
        return False
    new = {k: str(data.get(k) or "").strip() for k in ("qso_date", "time_on", "band", "mode")}
    if any(new[k] != old[k] and not good for k, good in (
            ("qso_date", valid_date(new["qso_date"])), ("time_on", valid_time(new["time_on"])))):
        raise ValueError("Podaj poprawną datę i godzinę")
    if any(old[k] and not new[k] for k in ("band", "mode")):
        raise ValueError("Podaj pasmo i tryb")

    fields = {
        "call":          call,
        "qso_date":      data.get("qso_date", ""),
        "time_on":       data.get("time_on", ""),
        "time_off":      data.get("time_off", data.get("time_on", "")),
        "band":          new["band"].lower(),
        "mode":          new["mode"],
        "freq":          _normalize_freq_mhz(data.get("freq", ""), data.get("band", "")),
        "rst_sent":      data.get("rst_sent", "599"),
        "rst_rcvd":      data.get("rst_rcvd", "599"),
        "gridsquare":    (data.get("gridsquare") or "").upper(),
        "my_call":       (data.get("my_call") or "").upper(),
        "my_gridsquare": (data.get("my_gridsquare") or "").upper(),
        "power":         data.get("power", ""),
        "comment":       data.get("comment", ""),
        "prop_mode":     (data.get("prop_mode") or "").strip().upper(),
        "sat_name":      (data.get("sat_name") or "").strip().upper(),
        "sat_mode":      (data.get("sat_mode") or "").strip().upper(),
        "freq_rx":       data.get("freq_rx", ""),
        "band_rx":       data.get("band_rx", ""),
        # Only when sent: an edit must not wipe what its window doesn't show
        **{k: data[k] for k in _EXTRA_FIELDS if k in data},
        **{k: _contest_value(k, data[k]) for k in _CONTEST_FIELDS if k in data},
    }
    set_clause = ", ".join(f"{k}=:{k}" for k in fields)
    fields["id"]      = qso_id
    fields["user_id"] = user_id

    if is_admin:
        cur = conn.execute(f"UPDATE qso SET {set_clause} WHERE id=:id", fields)
    else:
        cur = conn.execute(
            f"UPDATE qso SET {set_clause} WHERE id=:id AND user_id=:user_id", fields)
    conn.commit()
    return cur.rowcount > 0


def delete_all(user_id: str, log: str = "") -> int:
    """Delete a user's QSOs - all, or only one part of the log (see _log_where).
    Protected by a lock (called from a thread)."""
    globals().pop("_WORKED_CACHE", None)
    part, params = _log_where(log)
    with _conn_lock, _get_conn() as conn:
        cur = conn.execute("DELETE FROM qso WHERE user_id=?" + (f" AND {part}" if part else ""),
                           [user_id] + params)
        _forget_numbers(conn, user_id)
        return cur.rowcount


def _forget_numbers(conn, user_id):
    """A contest without contacts starts from 001 again."""
    conn.execute("UPDATE contest SET nrs='' WHERE user_id=? AND nrs<>'' AND NOT EXISTS "
                 "(SELECT 1 FROM qso q WHERE q.user_id=contest.user_id AND q.contest_id=contest.id)", (user_id,))


# ── Contests ──────────────────────────────────────────────────────────────────
def _log_where(log):
    """'normal' / 'contest' / 'incomplete' / a contest id / '' = everything."""
    log = str(log or "")
    if log == "normal":
        return "contest_id=''", []
    if log == "contest":
        return "contest_id<>''", []
    if log == "incomplete":
        return "(band='' OR mode='' OR qso_date='' OR time_on='')", []
    return ("contest_id=?", [log]) if log and log != "all" else ("", [])


def _contest_row(r) -> dict:
    d = dict(r)
    for k in ("def", "my", "station", "nrs"):
        d[k] = json.loads(d[k] or "{}")
    return d


@_locked
def contest_add(user_id: str, name: str, rules: dict, call: str, grid: str, my: dict, station: dict) -> str:
    """Start a contest; the one still open (if any) is ended."""
    conn, cid = _get_conn(), str(uuid.uuid4())
    now = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    conn.execute("UPDATE contest SET ended=? WHERE user_id=? AND ended=''", (now, user_id))
    conn.execute("INSERT INTO contest (id, user_id, name, def, call, grid, my, station, started) "
                 "VALUES (?,?,?,?,?,?,?,?,?)",
                 (cid, user_id, name, json.dumps(rules, ensure_ascii=False), call, grid,
                  json.dumps(my, ensure_ascii=False), json.dumps(station, ensure_ascii=False), now))
    conn.commit()
    return cid


@_locked
def contest_get(user_id: str, cid: str = "") -> dict | None:
    """One contest, or - without an id - the open one."""
    if cid:
        r = _get_conn().execute("SELECT * FROM contest WHERE user_id=? AND id=?", (user_id, cid)).fetchone()
    else:
        r = _get_conn().execute("SELECT * FROM contest WHERE user_id=? AND ended='' ORDER BY started DESC",
                                (user_id,)).fetchone()
    return _contest_row(r) if r else None


@_locked
def contest_list(user_id: str) -> list:
    """Newest first, without the rules."""
    return [dict(r) for r in _get_conn().execute(
        "SELECT c.id, c.name, c.call, c.started, c.ended, "
        "(SELECT COUNT(*) FROM qso q WHERE q.user_id=c.user_id AND q.contest_id=c.id) AS qsos "
        "FROM contest c WHERE c.user_id=? ORDER BY c.started DESC", (user_id,)).fetchall()]


@_locked
def contest_set(user_id: str, cid: str, **values) -> bool:
    """Change name/call/grid/my/station; open=True continues it, False ends it."""
    conn, sets = _get_conn(), {}
    for k in ("name", "call", "grid", "my", "station"):
        if k in values:
            v = values[k]
            sets[k] = json.dumps(v, ensure_ascii=False) if isinstance(v, dict) else str(v)
    if not conn.execute("SELECT 1 FROM contest WHERE user_id=? AND id=?", (user_id, cid)).fetchone():
        return False
    if "open" in values:
        now = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        if values["open"]:
            conn.execute("UPDATE contest SET ended=? WHERE user_id=? AND ended='' AND id<>?", (now, user_id, cid))
        sets["ended"] = "" if values["open"] else now
    if sets:
        conn.execute("UPDATE contest SET " + ", ".join(f"{k}=?" for k in sets) + " WHERE user_id=? AND id=?",
                     [*sets.values(), user_id, cid])
    conn.commit()
    return True


@_locked
def contest_delete(user_id: str, cid: str, contacts: bool = False) -> int:
    """Number of deleted contacts, -1 = nothing done. With contacts=False only
    an empty contest is deleted."""
    with _conn_lock, _get_conn() as conn:
        if not conn.execute("SELECT 1 FROM contest WHERE user_id=? AND id=?", (user_id, cid)).fetchone():
            return -1
        if not contacts and conn.execute("SELECT 1 FROM qso WHERE user_id=? AND contest_id=?", (user_id, cid)).fetchone():
            return -1
        globals().pop("_WORKED_CACHE", None)
        n = conn.execute("DELETE FROM qso WHERE user_id=? AND contest_id=?", (user_id, cid)).rowcount
        conn.execute("DELETE FROM contest WHERE user_id=? AND id=?", (user_id, cid))
        return n


@_locked
def contest_qsos(user_id: str, cid: str) -> list:
    """Contacts of one contest in time order, `exch` as a dict."""
    out = []
    for r in _get_conn().execute("SELECT * FROM qso WHERE user_id=? AND contest_id=? "
                                 "ORDER BY qso_date, time_on, created_at, rowid", (user_id, cid)):
        d = _row(r)
        try:
            d["exch"] = json.loads(d["exch"] or "{}")
        except ValueError:
            d["exch"] = {}
        out.append(d)
    return out


@_locked
def contest_tables() -> dict:
    """Everything needed to bring the contests back (backup)."""
    conn = _get_conn()
    return {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in ("contest", "contest_tpl")}


@_locked
def contest_restore(tables: dict) -> None:
    """Add what is missing, never replacing anything."""
    conn = _get_conn()
    for t in ("contest", "contest_tpl"):
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({t})")]
        for row in (tables or {}).get(t) or []:
            if isinstance(row, dict) and row.get("id") and row.get("user_id") and row.get("def"):
                use = [c for c in cols if c in row]
                conn.execute(f"INSERT OR IGNORE INTO {t} ({', '.join(use)}) VALUES ({', '.join('?' * len(use))})",
                             [row[c] for c in use])
    conn.commit()


@_locked
def tpl_list(user_id: str) -> list:
    return [json.loads(r[0]) for r in _get_conn().execute(
        "SELECT def FROM contest_tpl WHERE user_id=? ORDER BY id", (user_id,))]


@_locked
def tpl_save(user_id: str, rules: dict) -> None:
    conn = _get_conn()
    conn.execute("INSERT OR REPLACE INTO contest_tpl (user_id, id, def) VALUES (?,?,?)",
                 (user_id, rules["id"], json.dumps(rules, ensure_ascii=False)))
    conn.commit()


@_locked
def tpl_delete(user_id: str, tid: str) -> bool:
    conn = _get_conn()
    cur = conn.execute("DELETE FROM contest_tpl WHERE user_id=? AND id=?", (user_id, tid))
    conn.commit()
    return cur.rowcount > 0


@_locked
def delete_qso(user_id: str, qso_id: str, is_admin: bool = False) -> bool:
    """Delete a QSO. Returns True if it was deleted."""
    conn = _get_conn()
    q = get_qso(user_id, qso_id, is_admin)
    if not q:
        return False
    conn.execute("DELETE FROM qso WHERE id=?", (qso_id,))
    if q["contest_id"] and str(q["stx"]).isdigit():
        # The number has been sent: it must not be given to another station
        c = contest_get(q["user_id"], q["contest_id"])
        if c and int(q["stx"]) > c["nrs"].get(q["band"], 0):
            conn.execute("UPDATE contest SET nrs=? WHERE user_id=? AND id=?",
                         (json.dumps({**c["nrs"], q["band"]: int(q["stx"])}), q["user_id"], q["contest_id"]))
        _forget_numbers(conn, q["user_id"])
    conn.commit()
    return True


@_locked
def worked_before(user_id: str, call: str, band: str = None, mode: str = None) -> dict:
    """Check whether the given call (optionally band/mode) has already been
    worked by THIS USER, in THEIR OWN log. Returns:
      {
        "worked":       bool,  # True if there's any QSO with this call
        "worked_band":  bool,  # True if there's a QSO on THIS band
        "worked_mode":  bool,  # True if there's a QSO in THIS mode
        "worked_all":   bool,  # True if there's a QSO with this exact call+band+mode
        "count":        int,   # total number of QSOs with this call
        "last_qso":     dict|None,  # most recent QSO {qso_date, band, mode}
      }

    FIX: this used to query across ALL users'
    logs (no user_id filter at all) - "Szybki Log" flagged a call as a
    duplicate in red even if a DIFFERENT operator on this shared server
    had worked it, not the one currently logging. Every other lookup in
    this file (get_qso/update_qso/delete_qso/list_qsos) already scopes by
    user_id; this was the one outlier.
    """
    if not call:
        return {"worked": False, "worked_band": False, "worked_mode": False,
                "worked_all": False, "count": 0, "last_qso": None}
    call = call.upper().strip()
    conn = _get_conn()
    cur = conn.execute(
        "SELECT qso_date, band, mode FROM qso WHERE user_id = ? AND UPPER(call) = ? ORDER BY qso_date DESC",
        (user_id, call)
    )
    rows = cur.fetchall()
    if not rows:
        return {"worked": False, "worked_band": False, "worked_mode": False,
                "worked_all": False, "count": 0, "last_qso": None}
    band = (band or "").lower()
    modes = mode_group(mode) if mode else ()
    on_band = [r for r in rows if band and (r["band"] or "").lower() == band]
    worked_band = bool(on_band)
    worked_mode = any((r["mode"] or "").upper() in modes for r in rows)
    worked_all  = any((r["mode"] or "").upper() in modes for r in on_band)
    last = rows[0]
    return {
        "worked":       True,
        "worked_band":  worked_band,
        "worked_mode":  worked_mode,
        "worked_all":   worked_all,
        "count":        len(rows),
        "last_qso":     {"qso_date": last["qso_date"], "band": last["band"], "mode": last["mode"]},
    }


def _filter_where(user_id, is_admin, filter_uid, _get):
    """WHERE parts shared by the log list and the statistics."""
    where  = []
    params = []

    if not is_admin:
        where.append("user_id=?")
        params.append(user_id)
    elif filter_uid:
        where.append("user_id=?")
        params.append(str(filter_uid))

    if _get("from"):
        where.append("qso_date >= ?")
        params.append(str(_get("from")).replace("-", ""))

    if _get("to"):
        where.append("qso_date <= ?")
        params.append(str(_get("to")).replace("-", ""))

    if _get("call"):
        where.append("call LIKE ?")
        params.append(f"%{str(_get('call')).upper()}%")

    if _get("band"):
        where.append("LOWER(band)=?")
        params.append(str(_get("band")).lower())

    if _get("mode"):
        modes = mode_group(_get("mode"))
        where.append(f"UPPER(mode) IN ({','.join('?' * len(modes))})")
        params.extend(modes)

    part, more = _log_where(_get("log"))
    if part:
        where.append(part)
        params.extend(more)
    return where, params


def _grid_latlon(g):
    """Middle of a 4- or 6-character locator, or None."""
    g = (g or "").strip().upper()
    if len(g) < 4 or not ("A" <= g[0] <= "R" and "A" <= g[1] <= "R" and g[2:4].isdigit()):
        return None
    lon = (ord(g[0]) - 65) * 20 - 180 + int(g[2]) * 2
    lat = (ord(g[1]) - 65) * 10 - 90 + int(g[3])
    if len(g) >= 6 and "A" <= g[4] <= "X" and "A" <= g[5] <= "X":
        return lat + (ord(g[5]) - 64.5) / 24, lon + (ord(g[4]) - 64.5) / 12
    return lat + 0.5, lon + 1.0


def stats(user_id: str, is_admin: bool = False, filter_uid: str = None,
          my_grid: str = "", **filters) -> dict:
    """Numbers for the STATYSTYKI window: totals, per month/band/mode, unique
    (call, band) pairs with counts and the farthest contact. Countries are
    resolved in the browser (newones.js)."""
    import datetime, math
    from collections import Counter
    where, params = _filter_where(user_id, is_admin, filter_uid, filters.get)
    sql = "SELECT call, band, mode, qso_date, gridsquare, my_gridsquare FROM qso"
    if where:
        sql += " WHERE " + " AND ".join(where)
    with _conn_lock:
        rows = _get_conn().execute(sql, params).fetchall()
    months, bands, modes, calls = Counter(), Counter(), Counter(), Counter()
    dists, best = {}, None
    dates = []
    for call, band, mode, date, grid, mine in rows:
        call, band = (call or "").upper(), (band or "").upper()
        date = (date or "").replace("-", "")
        months[date[:6]] += 1; bands[band] += 1
        modes[(mode or "").upper()] += 1; calls[(call, band)] += 1
        if len(date) == 8:
            dates.append(date)
        key = ((grid or "").upper(), (mine or my_grid or "").upper())
        if key not in dists:
            a, b = _grid_latlon(key[0]), _grid_latlon(key[1])
            km = None
            # RR73 looks like a locator but is the FT8 sign-off
            if a and b and not key[0].startswith("RR73"):
                la, lo, lb, lp = map(math.radians, (*a, *b))
                h = math.sin((lb - la) / 2) ** 2 + math.cos(la) * math.cos(lb) * math.sin((lp - lo) / 2) ** 2
                km = round(12742 * math.asin(min(1.0, math.sqrt(h))))
            dists[key] = km
        km = dists[key]
        if km is not None and (best is None or km > best["km"]):
            best = {"km": km, "call": call, "band": band, "grid": key[0]}
    end = max(dates) if dates else datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
    if not filters.get("to"):
        end = max(end, datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d"))
    n = int(end[:4]) * 12 + int(end[4:6]) - 1
    last12 = [f"{m // 12}{m % 12 + 1:02d}" for m in range(n - 11, n + 1)]
    fmt = lambda d: f"{d[:4]}-{d[4:6]}-{d[6:]}" if d else ""
    return {
        "total": len(rows),
        "first": fmt(min(dates) if dates else ""), "last": fmt(max(dates) if dates else ""),
        "months": [[f"{m[:4]}-{m[4:]}", months[m]] for m in last12],
        "bands": [list(x) for x in bands.items()],
        "modes": [list(x) for x in modes.most_common(10)],
        "calls": [[c, b, k] for (c, b), k in calls.items()],
        "farthest": best,
    }


@_locked
def list_qsos(user_id: str, is_admin: bool = False, filter_uid: str = None,
              unbounded: bool = False, **filters) -> dict:
    """
    List QSOs with filtering, sorting, and pagination.

    filters:
        page    int  (default 1)
        per     int  (default 50, max 200 unless unbounded=True)
        sort    str  (default 'qso_date')
        dir     str  'asc'|'desc' (default 'desc')
        from    str  YYYY-MM-DD
        to      str  YYYY-MM-DD
        call    str  (partial match)
        band    str
        mode    str

    unbounded: skips the 200-row cap. That cap protects the PAGINATED
    /api/qsolog list endpoint (a client could otherwise request an
    absurd page size directly via the URL) - export_adif/export_csv are
    server-side-only callers that never take "per" from client input
    (webapp.py's export handler strips it from the allowed filter set),
    so they opt in here to get the FULL matching set instead of silently
    being clamped to the same 200 the paginated view uses. FIX - export_adif/export_csv already passed per=999999 intending
    "no limit", but this function clamped it right back down to 200
    regardless, because both callers shared the exact same cap.
    """
    conn   = _get_conn()
    # query may be a MultiDict (aiohttp) — take the first value
    def _get(key, default=None):
        v = filters.get(key, default)
        return v[0] if isinstance(v, list) else v
    page   = max(1, int(_get("page", 1)))
    if unbounded:
        per = max(1, int(_get("per", 50)))
    else:
        per = min(200, max(1, int(_get("per", 50))))
    sort   = _get("sort", "qso_date")
    direction = "DESC" if str(_get("dir", "desc")).lower() != "asc" else "ASC"

    # Whitelist of sort columns
    _SORT_COLS = {"qso_date", "call", "band", "mode", "freq", "created_at"}
    if sort not in _SORT_COLS:
        sort = "qso_date"
    # Text columns holding numbers: 7.1 comes before 14.2, 70cm before 2m
    order = {"freq": "CAST(freq AS REAL)",
             "band": "CAST(band AS REAL) / CASE WHEN LOWER(band) LIKE '%mm' THEN 1000 "
                     "WHEN LOWER(band) LIKE '%cm' THEN 100 ELSE 1 END"}.get(sort, sort)

    where, params = _filter_where(user_id, is_admin, filter_uid, _get)

    # Filter by specific IDs — for exporting SELECTED QSOs. Comma-separated
    # id list. Takes priority: when given, the other filters still narrow
    # further, but it's normally used on its own (the operator selected
    # rows in the table).
    _ids = _get("ids")
    if _ids:
        id_list = [x.strip() for x in str(_ids).split(",") if x.strip()]
        if id_list:
            placeholders = ",".join("?" * len(id_list))
            where.append(f"id IN ({placeholders})")
            params.extend(id_list)

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    total = conn.execute(
        f"SELECT COUNT(*) FROM qso {where_sql}", params).fetchone()[0]

    rows = conn.execute(
        f"SELECT * FROM qso {where_sql} "
        f"ORDER BY {order} {direction}, time_on {direction}, rowid {direction} "
        f"LIMIT ? OFFSET ?",
        params + [per, (page - 1) * per]
    ).fetchall()

    return {
        "total": total,
        "page":  page,
        "per":   per,
        "qsos":  [_row(r) for r in rows],
    }


# ── Export ────────────────────────────────────────────────────────────────────
@_locked
def worked_calls(user_id: str, is_admin: bool = False,
                 filter_uid: str = None) -> list:
    """Returns the list of UNIQUE calls from the log (to mark 'worked'
    stations in Band Activity). A lightweight SELECT DISTINCT instead of a
    full QSO list — list_qsos caps per<=200, which meant the frontend only
    saw the 200 MOST RECENT entries and older contacts weren't marked as
    worked.

    CACHE: the frontend polls this list periodically (Band Activity), and
    worked calls don't change every second. We hold the result for ~5s —
    eliminates most of the table scans that were blocking the event loop
    (found via looplag)."""
    import time as _t
    _ck = (user_id, is_admin, filter_uid)
    _now = _t.monotonic()
    _cache = globals().setdefault("_WORKED_CACHE", {})
    _hit = _cache.get(_ck)
    if _hit and (_now - _hit[0]) < 5.0:
        return _hit[1]
    where, params = [], []
    if not is_admin:
        where.append("user_id=?")
        params.append(user_id)
    elif filter_uid:
        where.append("user_id=?")
        params.append(str(filter_uid))
    sql = "SELECT DISTINCT call, mode, band FROM qso"
    if where:
        sql += " WHERE " + " AND ".join(where)
    conn = _get_conn()
    rows = conn.execute(sql, params).fetchall()
    # Return call+mode+band tuples, not just calls — FT8 and FT4 are
    # DIFFERENT modes and separate QSOs, so a station worked on FT8 must
    # not be marked as worked on FT4. The frontend matches by call+mode.
    out = []
    for r in rows:
        call = (r[0] or "").upper()
        if not call:
            continue
        out.append({"call": call,
                    "mode": (r[1] or "").upper(),
                    "band": (r[2] or "").upper()})
    _cache[_ck] = (_now, out)
    return out


def adif_mode(mode: str) -> tuple:
    """(MODE, SUBMODE): in ADIF the PSK speeds are submodes of PSK, JTTY of MFSK,
    USB and LSB of SSB. It has no reversed or DATA variants of a mode."""
    m = str(mode or "").upper()
    m = {"CW-R": "CW", "RTTY-R": "RTTY", "USB-D": "USB", "LSB-D": "LSB",
         "PKTUSB": "USB", "PKTLSB": "LSB"}.get(m, m)
    if m in ("CW", "RTTY"):
        return m, ""
    if m in ("USB", "LSB"):
        return "SSB", m
    if m == "JTTY":
        return "MFSK", m
    return ("PSK", m) if m in ("PSK31", "PSK63", "PSK125") else (mode, "")


def _zone(v) -> str:
    """Zone number, "" for the letters of a society in the IARU contest."""
    v = str(v or "").strip()
    return v if v.isdigit() else ""


def contest_adif(q: dict, sent: str = "") -> list:
    """ADIF contest fields of one QSO as (tag, value). sent = our exchange
    without the report and the number."""
    try:
        exch = json.loads(q.get("exch") or "{}")
    except (ValueError, TypeError):
        exch = {}
    out = [("CONTEST_ID", q.get("contest")), ("STX", q.get("stx")), ("SRX", q.get("srx")), ("STX_STRING", sent),
           ("SRX_STRING", " ".join(str(v) for v in exch.values() if v))]
    if not q.get("cqz"):
        out.append(("CQZ", _zone(exch.get("zone"))))
    if not q.get("ituz"):
        out.append(("ITUZ", _zone(exch.get("itu"))))
    if not q.get("state"):
        out.append(("STATE", exch.get("state")))
    return [(t, str(v)) for t, v in out if v]


def export_adif(user_id: str, is_admin: bool = False, contest: dict | None = None, **filters) -> str:
    """Export QSOs to ADIF format (.adi). contest = contest.adif_info()."""
    data   = list_qsos(user_id, is_admin, per=999999, unbounded=True, **filters)
    qsos   = data["qsos"]
    now    = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    lines  = [
        *(contest["header"] if contest else ["Ham Radio CTRL — QSO Log Export"]),
        f"<ADIF_VER:5>3.1.4",
        f"<PROGRAMID:13>HamRadioCtrl",
        f"<CREATED_TIMESTAMP:15>{datetime.now(timezone.utc).strftime('%Y%m%d %H%M%S')}",
        f"<EOH>",
        "",
    ]

    def field(tag: str, val: str) -> str:
        val = str(val or "")
        return f"<{tag}:{len(val)}>{val} " if val else ""

    for q in qsos:
        rec = ""
        rec += field("CALL",          q["call"])
        rec += field("QSO_DATE",      q["qso_date"])
        rec += field("TIME_ON",       q["time_on"])
        rec += field("TIME_OFF",      q["time_off"])
        rec += field("BAND",          q["band"])
        rec += field("MODE",          adif_mode(q["mode"])[0])
        rec += field("SUBMODE",       adif_mode(q["mode"])[1])
        rec += field("FREQ",          adif_freq(q["freq"], q["band"]))
        rec += field("RST_SENT",      q["rst_sent"])
        rec += field("RST_RCVD",      q["rst_rcvd"])
        rec += field("GRIDSQUARE",    q["gridsquare"])
        # STATION_CALLSIGN is the correct ADIF tag for the logging station's
        # call (this used to be "MY_CALL" - not a standard tag, so other
        # programs importing it simply ignored it and had no idea whose log
        # it was). OPERATOR added alongside - same call, but this is the
        # ADIF field for "who was at the key" (relevant when several users
        # share one station/call).
        rec += field("STATION_CALLSIGN", q["my_call"])
        rec += field("OPERATOR",         q["my_call"])
        rec += field("MY_GRIDSQUARE", q["my_gridsquare"])
        rec += field("TX_PWR",        q["power"])
        rec += field("COMMENT",       q["comment"])
        # Satellite contact — ADIF standard: PROP_MODE=SAT, SAT_NAME/
        # SAT_MODE describe the satellite, FREQ_RX/BAND_RX are the downlink
        # (FREQ/BAND above are the uplink). Empty for regular QSOs —
        # field() skips empty values.
        rec += field("PROP_MODE",     q.get("prop_mode", ""))
        rec += field("SAT_NAME",      q.get("sat_name", ""))
        rec += field("SAT_MODE",      q.get("sat_mode", ""))
        rec += field("FREQ_RX",       adif_freq(q.get("freq_rx"), q.get("band_rx")))
        rec += field("BAND_RX",       q.get("band_rx", ""))
        # NAME/QTH/geo for the other station — NAME/QTH entered manually or
        # (COUNTRY/CONT) from the local prefix table (dxcc.js); DXCC/CQZ/
        # ITUZ/STATE/IOTA meant to eventually come from a QRZ/HamQTH lookup
        # (not wired up yet - fields are ready).
        rec += field("NAME",          q.get("name", ""))
        rec += field("QTH",           q.get("qth", ""))
        rec += field("DXCC",          q.get("dxcc", ""))
        rec += field("COUNTRY",       q.get("country", ""))
        rec += field("CONT",          q.get("cont", ""))
        rec += field("CQZ",           q.get("cqz", ""))
        rec += field("ITUZ",          q.get("ituz", ""))
        rec += field("STATE",         q.get("state", ""))
        rec += field("IOTA",          q.get("iota", ""))
        # QSL tracking and activation-program refs — fields ready in the
        # database, no UI for manual entry yet (see the comment at
        # _EXTRA_FIELDS). Exported anyway so a round-trip through ADIF
        # import doesn't lose anything.
        rec += field("QSL_SENT",      q.get("qsl_sent", ""))
        rec += field("QSL_RCVD",      q.get("qsl_rcvd", ""))
        rec += field("LOTW_QSL_SENT", q.get("lotw_qsl_sent", ""))
        rec += field("LOTW_QSL_RCVD", q.get("lotw_qsl_rcvd", ""))
        rec += field("LOTW_QSLSDATE", q.get("lotw_qslsdate", ""))
        rec += field("LOTW_QSLRDATE", q.get("lotw_qslrdate", ""))
        rec += field("EQSL_QSL_SENT", q.get("eqsl_qsl_sent", ""))
        rec += field("EQSL_QSL_RCVD", q.get("eqsl_qsl_rcvd", ""))
        rec += field("POTA_REF",      q.get("pota_ref", ""))
        rec += field("SOTA_REF",      q.get("sota_ref", ""))
        rec += field("WWFF_REF",      q.get("wwff_ref", ""))
        for tag, val in contest_adif({**q, "contest": contest["name"]} if contest else q, contest["sent"].get(q["id"], "") if contest else ""):
            rec += field(tag, val)
        rec += "<EOR>"
        lines.append(rec)

    return "\n".join(lines)


def export_csv(user_id: str, is_admin: bool = False, **filters) -> str:
    """Export QSOs to CSV."""
    data = list_qsos(user_id, is_admin, per=999999, unbounded=True, **filters)
    qsos = data["qsos"]

    out  = io.StringIO()
    cols = ["call","qso_date","time_on","time_off","band","mode","freq",
            "rst_sent","rst_rcvd","gridsquare","my_call","my_gridsquare",
            "power","comment","source",
            "prop_mode","sat_name","sat_mode","freq_rx","band_rx",
            "name","qth","dxcc","country","cont","cqz","ituz","state","iota",
            "qsl_sent","qsl_rcvd","lotw_qsl_sent","lotw_qsl_rcvd",
            "lotw_qslsdate","lotw_qslrdate","eqsl_qsl_sent","eqsl_qsl_rcvd",
            "pota_ref","sota_ref","wwff_ref",
            "contest","stx","srx","exch"]
    writer = csv.DictWriter(out, fieldnames=cols, extrasaction="ignore",
                            lineterminator="\r\n")
    writer.writeheader()
    writer.writerows(qsos)
    return out.getvalue()
