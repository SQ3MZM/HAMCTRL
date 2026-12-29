#!/usr/bin/env python3
"""
launcher.py — entry point for the bundled EXE (HAM RADIO CTRL).

Responsibilities:
  1. Start the server (server.main()) in a background thread.
  2. Wait until the server starts responding on the HTTPS port.
  3. Open a browser at https://localhost:<port>.
  4. Keep the process alive (the server runs in the background); Ctrl+C /
     closing the window ends the run.

Behaves the same in dev mode (python launcher.py) as in the bundled EXE.
"""
import sys
import time
import socket
import threading
import webbrowser
import os

# CRITICAL, must run before ANY print() anywhere in this process (server.py,
# webapp.py, civ.py, ...): when stdout/stderr aren't a real Windows console -
# redirected to a log file, piped, run under a service wrapper/NSSM, a
# scheduled task with output capture, or even just `> log.txt` - Python falls
# back to the OEM/ANSI codepage (e.g. cp1250) instead of UTF-8. Any print()
# with a box-drawing character, emoji or accented letter then raises
# UnicodeEncodeError, which is UNCAUGHT at the top level and kills the whole
# server outright (found live 2026-10-08 while redirecting this EXE's output
# to a file for a build smoke-test - the crash hit server.py's own startup
# banner, a plain, unconditional print() every single startup reaches).
# Interactive use from a real console (the normal way an operator runs this)
# was never affected - only output redirection was. errors='replace' means a
# future stray Unicode character degrades to a replacement glyph in the log
# instead of crashing the process.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _in_session0():
    """True for a service or a scheduled task running as SYSTEM: nobody sees
    its window. isatty() can't tell, such a process gets a hidden console."""
    try:
        import ctypes
        sid = ctypes.c_ulong(1)
        return bool(ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid))) and sid.value == 0
    except Exception:
        return False


def _pause_if_interactive():
    """input("Press Enter to close...") but only when there's actually a
    console attached to read it from. FIX: the "--gen-cert" scheduled task
    (Task Scheduler, /RU SYSTEM, no interactive session - see
    HAMCTRL-installer.iss) calls this same code path after finishing, and
    reinstalling (the full installer is run again on every update)
    recreates that task with no explicit /ST, so Windows' "run as soon as
    possible after a missed start" behavior fires it almost immediately.
    With a bare input(), that scheduled run then blocks forever waiting for
    an Enter keypress nothing will ever send - showing up as an inert,
    permanently-running HAM-RADIO-CTRL.exe process in Task Manager. Skipping the pause when stdin isn't a real interactive
    terminal fixes that without touching the scheduled task itself."""
    try:
        if sys.stdin is not None and sys.stdin.isatty() and not _in_session0():
            input("\nPress Enter to close...")
    except Exception:
        pass

# ── BLAS/numpy thread limit — CRITICAL for audio smoothness ──────────────────
# numpy/scipy launch BLAS on ALL cores by default. A single FFT operation
# (CW filter, waterfall, resampling) could briefly pin the whole CPU (100%
# in /perf) and stall the audio path — causing momentary audio glitches.
# Capping it at 2 threads: FFT stays fast, but CPU is left for audio/network.
# MUST run before numpy's first import (otherwise BLAS has already initialized).
for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
           "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
    os.environ.setdefault(_v, "2")


def _setup_dll_path():
    """
    In the bundled EXE (PyInstaller), native DLLs (libopus, opus) end up in
    _MEIPASS, which is NOT on the system PATH. opuslib loads libopus via
    ctypes, searching PATH - so without this it won't find the DLL and
    audio will fail. Add the DLL directory to the search path (Windows).
    """
    if not getattr(sys, "frozen", False):
        # Dev mode: DLLs (libopus.dll etc.) live in the repo root alongside
        # this file, not on the system PATH by default - same reason the
        # bundled EXE below needs _MEIPASS added. Without this, running
        # `python launcher.py` straight from the repo fails to find opus
        # unless the caller manually prepends the repo dir to PATH.
        base = os.path.dirname(os.path.abspath(__file__))
    else:
        base = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    try:
        # Python 3.8+ on Windows: the official way to add a DLL search path
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(base)
        # Also add to PATH (for ctypes.util.find_library and older mechanisms)
        os.environ["PATH"] = base + os.pathsep + os.environ.get("PATH", "")
    except Exception as e:
        print(f"[launcher] Warning: could not set the DLL path: {e}",
              flush=True)


_setup_dll_path()


def _wait_for_port(host: str, port: int, timeout: float = 30.0) -> bool:
    """Wait until the port starts accepting connections (the server is up)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return True
        except (OSError, ConnectionRefusedError):
            time.sleep(0.3)
    return False


def _open_browser_when_ready(https_port: int, http_port: int):
    """
    In a separate thread: wait until the server is up, then open a browser.
    Prefer HTTPS (the TX microphone requires a secure context), falling
    back to HTTP if HTTPS doesn't start.
    """
    # Try HTTPS first
    if _wait_for_port("127.0.0.1", https_port, timeout=30.0):
        url = f"https://localhost:{https_port}"
    elif _wait_for_port("127.0.0.1", http_port, timeout=5.0):
        url = f"http://localhost:{http_port}"
    else:
        print("[launcher] The server didn't come up in the expected time — "
              "open the browser manually.", flush=True)
        return

    print(f"[launcher] Server ready — opening the browser: {url}", flush=True)
    print(f"[launcher] If it didn't open, go here manually: {url}", flush=True)
    # Brief pause so the server fully initializes its handlers
    time.sleep(0.5)
    try:
        webbrowser.open(url)
    except Exception as e:
        print(f"[launcher] Could not open the browser: {e}", flush=True)


def _reset_admin():
    """
    Emergency password reset of ONE administrator account: a new random
    password is shown on the screen. The account named "admin" is taken, or
    the first active administrator. The accounts file is not touched if it
    can't be read.

    Invocation: HAM-RADIO-CTRL.exe --reset-admin
    """
    import json
    import secrets
    import shutil
    try:
        from config import USR_F, PORT
        from auth import hash_pw_secure
    except Exception as e:
        print(f"[reset] Could not load config: {e}", flush=True)
        return 1

    print("=" * 56, flush=True)
    print("  ADMIN PASSWORD RESET", flush=True)
    print("=" * 56, flush=True)
    print(f"Users file: {USR_F}", flush=True)

    # A running server keeps the accounts in memory and would write them back.
    if _wait_for_port("127.0.0.1", PORT, timeout=1.0):
        print("\n[reset] The program is running. Close it, then start this reset again.", flush=True)
        return 1

    users = []
    if USR_F.exists():
        try:
            users = json.loads(USR_F.read_text(encoding="utf-8-sig"))
            if not isinstance(users, list) or not all(isinstance(u, dict) for u in users):
                raise ValueError("not a list of accounts")
        except Exception as e:
            print(f"\n[reset] users.json can't be read ({e}). NOTHING WAS CHANGED.", flush=True)
            print(f"        An earlier version: {USR_F.name}.bak or the zip files in the backups folder.", flush=True)
            return 1

    pw = "-".join("".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(4)) for _ in range(3))
    admins = [u for u in users if u.get("role") == "admin"]
    u = (next((x for x in admins if str(x.get("username", "")).lower() == "admin"), None)
         or next((x for x in admins if x.get("active", True)), None)
         or (admins[0] if admins else None))
    if u is None:
        name = "admin"
        while any(str(x.get("username", "")).lower() == name for x in users):
            name += "1"
        u = {"id": str(int(time.time() * 1000)), "username": name, "role": "admin"}
        users.append(u)
        print("[reset] No administrator account - creating one", flush=True)
    u["password"] = hash_pw_secure(pw)
    u["active"] = True
    u["pw_changed"] = True
    u["pw_ver"] = int(u.get("pw_ver", 0)) + 1  # invalidate old tokens

    try:
        if USR_F.exists():
            shutil.copy2(USR_F, str(USR_F) + ".bak")
        tmp = USR_F.with_name(USR_F.name + ".tmp")
        tmp.write_text(json.dumps(users, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, USR_F)
    except Exception as e:
        print(f"[reset] WRITE ERROR: {e}", flush=True)
        return 1
    print("\n[reset] DONE. Log in:", flush=True)
    print(f"        username: {u['username']}", flush=True)
    print(f"        password: {pw}", flush=True)
    print("\n        Write it down now, then set your own password in the profile.", flush=True)
    if u.get("twofa"):
        print("        Two-step login stays on for this account.", flush=True)
    return 0


class _Tee:
    """Console output that also goes to a log file, without the given secrets."""
    def __init__(self, out, log, secrets):
        self.out, self.log, self.secrets = out, log, secrets

    def write(self, s):
        try:
            self.out.write(s)
        except Exception:
            pass
        for x in self.secrets:
            s = s.replace(x, "***")
        self.log.write(s)
        return len(s)

    def flush(self):
        try:
            self.out.flush()
        except Exception:
            pass
        self.log.flush()


def _gen_cert(data=None):
    """
    Generate/renew a Let's Encrypt certificate - STANDALONE mode (as admin).
    Kept separate from the normal server startup: win-acme requires admin
    rights, but the server itself does NOT. This way the server runs
    normally (no admin, no Defender warnings), and the cert is generated
    separately roughly every ~90 days with this shortcut.

    Invocation: HAM-RADIO-CTRL.exe --gen-cert   (run as administrator)
    """
    import asyncio
    print("=" * 56, flush=True)
    print("  GENERATING LET'S ENCRYPT CERTIFICATE", flush=True)
    print("=" * 56, flush=True)

    # win-acme must run elevated on this setup. If we are NOT admin,
    # re-launch this same command through UAC so the user just clicks
    # "Yes" instead of hitting a cryptic win-acme error. This makes
    # the Start-menu shortcut work even without an elevation flag.
    if sys.platform == "win32":
        try:
            import ctypes
            _is_admin = ctypes.windll.shell32.IsUserAnAdmin()
        except Exception:
            _is_admin = 0
        if not _is_admin:
            print("No administrator rights — requesting elevation (UAC)...",
                  flush=True)
            try:
                import ctypes
                # Keep an explicit --data <dir> across the elevation.
                _data = os.environ.get("HAMCTRL_DATA", "")
                _extra = f' --data "{_data}"' if _data else ""
                if getattr(sys, "frozen", False):
                    _exe, _params = sys.executable, "--gen-cert" + _extra
                else:
                    _exe, _params = sys.executable, f'"{os.path.abspath(sys.argv[0])}" --gen-cert' + _extra
                # ShellExecute with "runas" = UAC prompt; relaunches as admin
                _rc = ctypes.windll.shell32.ShellExecuteW(
                    None, "runas", _exe, _params, None, 1)
                if _rc <= 32:
                    print(f"Could not elevate (code {_rc}). "
                          "Right-click the shortcut → Run as administrator.",
                          flush=True)
                    if getattr(sys, "frozen", False):
                        _pause_if_interactive()
                    return 1
                # The elevated instance takes over — this one exits quietly.
                return 0
            except Exception as e:
                print(f"Elevation error: {e}", flush=True)
                print("Right-click the shortcut -> Run as administrator.",
                      flush=True)
                if getattr(sys, "frozen", False):
                    _pause_if_interactive()
                return 1

    print("Administrator mode OK — generating the certificate.", flush=True)
    print("", flush=True)

    # Every attempt is kept in cert_renewal.log: the scheduled task has no
    # window, its only other trace is the result code in Task Scheduler.
    import time
    from tunnel_manager import load_cfg
    log = None
    out = sys.stdout
    try:
        if data is None:
            from config import DATA as data
        path = os.path.join(str(data), "cert_renewal.log")
        if os.path.exists(path) and os.path.getsize(path) > 200_000:
            with open(path, "rb") as _f:
                _f.seek(-100_000, 2)
                _tail = _f.read()
            with open(path, "wb") as _f:
                _f.write(_tail)
        log = open(path, "a", encoding="utf-8", errors="replace")
        sys.stdout = _Tee(out, log, [x for x in (load_cfg().get("duckToken", ""),) if x])
        print(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    except Exception as e:
        print(f"[gen-cert] no log file: {e}", flush=True)

    class _DummyHub:
        """Minimal hub - gen_cert_task only broadcasts status."""
        async def broadcast(self, msg):
            t = msg.get("type", "")
            if t == "tunnel_msg" or "msg" in msg:
                print(f"  {msg.get('msg', msg)}", flush=True)

    async def _run():
        try:
            from tunnel_manager import TunnelManager
            tm = TunnelManager(_DummyHub())
            if await tm.gen_cert_task() is False:
                return 1
        except Exception as e:
            print(f"[gen-cert] ERROR: {e}", flush=True)
            return 1
        return 0

    try:
        code = asyncio.run(_run())
        print(f"[gen-cert] result: {code}", flush=True)
    finally:
        sys.stdout = out
        if log:
            log.close()
    print("", flush=True)
    if code == 0:
        print("DONE. Now start the server NORMALLY (without admin) -", flush=True)
        print("it will automatically use the new certificate.", flush=True)
    if getattr(sys, "frozen", False):
        _pause_if_interactive()
    return code


def main():
    # --data <dir>: use this data directory (must be handled BEFORE anything
    # imports config). Used by the scheduled cert-renewal task, which runs
    # as SYSTEM and would otherwise look in SYSTEM's own %APPDATA%.
    if "--data" in sys.argv:
        _i = sys.argv.index("--data")
        if _i + 1 < len(sys.argv):
            os.environ["HAMCTRL_DATA"] = sys.argv[_i + 1]

    # Emergency admin password reset: HAM-RADIO-CTRL.exe --reset-admin
    if "--reset-admin" in sys.argv:
        code = _reset_admin()
        if getattr(sys, "frozen", False):
            _pause_if_interactive()
        sys.exit(code)

    # Generate a Let's Encrypt cert (as admin): HAM-RADIO-CTRL.exe --gen-cert
    if "--gen-cert" in sys.argv:
        sys.exit(_gen_cert())

    # Ports: defaults from config (HTTP 8000, HTTPS 8001). Imported AFTER
    # so config detects the paths (frozen/not frozen) and generates .env on
    # the first run.
    try:
        from config import PORT
    except Exception:
        PORT = 8000
    http_port  = PORT
    https_port = PORT + 1  # server.py: HTTPS = PORT+1 (8001 when PORT=8000)

    print("=" * 56, flush=True)
    print("  HAM RADIO CTRL — starting the server...", flush=True)
    print("=" * 56, flush=True)

    # Thread that opens the browser once the server is up
    t = threading.Thread(
        target=_open_browser_when_ready,
        args=(https_port, http_port),
        daemon=True,
    )
    t.start()

    # Start the server (blocks until shutdown). server.main() runs its own asyncio.run.
    try:
        import server
        server.main()
    except KeyboardInterrupt:
        print("\n[launcher] Stopped (Ctrl+C).", flush=True)
    except Exception as e:
        print(f"[launcher] SERVER ERROR: {e}", flush=True)
        import traceback
        traceback.print_exc()
        # In EXE mode the console window would close immediately - let the user see the error
        if getattr(sys, "frozen", False):
            _pause_if_interactive()
        sys.exit(1)


if __name__ == "__main__":
    main()
