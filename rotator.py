#!/usr/bin/env python3
"""
rotator.py — rotor control over a serial port (pyserial), two protocols:
  - Alfaspid RAK/RAS (SPID) — models "901"/"902"
  - Yaesu GS-232A — models "601"/"603" (see docstring in Rotator._yaesu_*)
Model "1" (Dummy) is a simulated rotor; a real one that does not answer is
shown as disconnected and refuses to move.
"""
import math, re, sys, time, threading

try:
    import serial
    HAS_SERIAL = True
except ImportError:
    HAS_SERIAL = False
    print("[warn] pyserial missing — pip install pyserial")

YAESU_MODELS = {"601", "603"}  # GS-232A / GS-232B (dropdown in admin.js)
DUMMY_MODEL = "1"


def _angle(a: float, b: float) -> float:
    """Distance between two azimuths, 0-180 (359 and 1 are 2 degrees apart)."""
    d = abs(a - b) % 360
    return min(d, 360 - d)


class Rotator:
    """
    Two supported protocols, selected from the 'model' field in config
    (self.protocol = 'yaesu' | 'spid'). The rest of the class (serial
    connection, motion thread, simulation, WS broadcast) is shared by both.

    Alfaspid RAK (Rot1Prog) — SPID protocol, pyserial.
      STATUS TX (13B): 57 00..00 1F 20  →  RX (5B): 57 H1 H2 H3 20  (az = H1*100+H2*10+H3-360)
      SET TX:          57 H1 H2 H3 00 01 00 00 00 00 00 2F 20  (H = az+360, ASCII digits)
      STOP TX (13B):   57 00..00 0F 20  (same fixed frame as STATUS/SET, see _spid_stop_pkt)

    Yaesu GS-232A — ASCII, commands terminated with CR (\\r), 8N1.
      STATUS TX: "C\\r"      →  RX: "+0ddd\\r" (sign + 4-digit azimuth, e.g. "+0180")
      SET TX:    "Mddd\\r"   (3-digit azimuth 000-360, unsigned)
      STOP TX:   "S\\r"
    NOTE: based on the commonly documented GS-232A command set (Hamlib,
    PstRotator, N1MM all use the same C/M/S + "+0ddd" format).
    UNVERIFIED against physical hardware — before connecting a real Yaesu
    controller, confirm the framing in YOUR model's manual (GS-232 firmware
    revisions vary in framing details). Use simulation mode (sim=True, see
    connect()) until confirmed.
    """

    STALL_S   = 4.0      # no movement for this long: send the command again
    MAX_TRIES = 6
    RETRY_S   = 60.0     # reconnecting to a controller that doesn't answer

    STATUS_PKT = bytes([0x57, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x1F, 0x20])  # SPID

    def __init__(self, cfg: dict, broadcast_fn=None):
        self.id         = int(cfg.get("id", 1))
        self.name       = cfg.get("name", "Rotator")
        self.port       = cfg.get("port", "COM8")
        self.speed      = int(cfg.get("speed", 1200))
        self.model      = str(cfg.get("model", "901"))
        self.protocol   = "yaesu" if self.model in YAESU_MODELS else "spid"
        self.enabled    = bool(cfg.get("enabled", True))
        self.az         = 0.0
        self.el         = 0.0
        self.taz        = 0.0
        self.moving     = False
        self.connected  = False
        self.sim        = False
        self._ser       = None
        self._lock      = threading.Lock()
        self._stop_ev   = threading.Event()   # of the current move, new for each one
        self._hurry     = threading.Event()   # STOP is waiting for the port
        self._closed    = False
        self.last_err   = ""
        self._misses    = 0                   # unanswered polls in a row
        self._retry_at  = 0.0
        self._broadcast = broadcast_fn

    def bcast(self):
        if self._broadcast:
            self._broadcast({"type": "rotator_update", "rotator": self.state()})

    def state(self) -> dict:
        return {
            "id": self.id, "name": self.name, "model": self.model,
            "port": self.port, "speed": self.speed, "enabled": self.enabled,
            "azimuth":    round(self.az,  1),
            "elevation":  round(self.el,  1),
            "target_az":  round(self.taz, 1),
            "moving":     self.moving,
            "connected":  self.connected,
            "sim":        self.sim,
        }

    # ── SPID protocol ────────────────────────────────────────────────────────
    def _spid_set_pkt(self, az: float) -> bytes:
        """SET 13B: 57 H1 H2 H3 00 01 00 00 00 00 00 2F 20 (H = az+360, ASCII)."""
        A = str(int(round(az + 360)) % 1000).zfill(3)
        return bytes([0x57,
                      ord(A[0]), ord(A[1]), ord(A[2]),
                      0x00, 0x01,
                      0x00, 0x00, 0x00, 0x00, 0x00,
                      0x2F, 0x20])

    def _spid_stop_pkt(self) -> bytes:
        """STOP 13B: 57 00*10 0F 20 - SAME fixed 13-byte frame as STATUS/SET
        (only the command byte at offset 11 differs: 0x1F status/0x2F set/
        0x0F stop), per the Rot1Prog/Rot2Prog protocol spec (confirmed
        against the Chalmers Rot2Prog protocol v2.0 reference, salsa.oso.
        chalmers.se). FOUND 2026-10-18: this used to be a truncated 6-byte
        packet (57 00 00 00 0F 20) - the controller expects every command
        as a complete 13-byte frame, so a 6-byte STOP either got dropped as
        an incomplete frame or desynced the controller's frame parser
        ahead of the next legitimate SET the move loop sends a few seconds
        later - so pressing STOP
        almost always made the rotor carry on (or resume) toward its last
        commanded azimuth instead of stopping."""
        return bytes([0x57, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x0F, 0x20])

    def _spid_decode(self, buf: bytes) -> float | None:
        """Find and decode the 5B frame: 57 H1 H2 H3 20"""
        for i in range(len(buf) - 4):
            if buf[i] == 0x57 and buf[i + 4] == 0x20:
                az = buf[i+1] * 100 + buf[i+2] * 10 + buf[i+3] - 360
                if -5 <= az <= 365:
                    return float(az)
        return None

    # ── Yaesu GS-232A protocol ───────────────────────────────────────────────
    def _yaesu_status_pkt(self) -> bytes:
        return b"C\r"

    def _yaesu_set_pkt(self, az: float) -> bytes:
        """SET: "Mddd\\r" — 3-digit azimuth 000-360, unsigned."""
        A = str(int(round(az)) % 360).zfill(3)
        return f"M{A}\r".encode("ascii")

    def _yaesu_stop_pkt(self) -> bytes:
        return b"S\r"

    def _yaesu_decode(self, buf: bytes) -> float | None:
        """Parse the "+0ddd\\r" reply (sign + 4-digit azimuth)."""
        try:
            txt = buf.decode("ascii", errors="ignore")
        except Exception:
            return None
        m = re.search(r'([+-]\d{4})', txt)
        if m:
            az = int(m.group(1))
            if -5 <= az <= 365:
                return float(az)
        return None

    # ── Protocol dispatcher (used by _write/_read_pos/_move_worker) ────────────
    def _set_pkt(self, az: float) -> bytes:
        return self._yaesu_set_pkt(az) if self.protocol == "yaesu" else self._spid_set_pkt(az)

    def _stop_pkt(self) -> bytes:
        return self._yaesu_stop_pkt() if self.protocol == "yaesu" else self._spid_stop_pkt()

    def _decode(self, buf: bytes) -> float | None:
        return self._yaesu_decode(buf) if self.protocol == "yaesu" else self._spid_decode(buf)

    def _status_pkt(self) -> bytes:
        return self._yaesu_status_pkt() if self.protocol == "yaesu" else self.STATUS_PKT

    # ── Serial I/O ────────────────────────────────────────────────────────────
    def _write(self, pkt: bytes, ev=None) -> bool:
        """`ev`: skip the write if that move has been cancelled meanwhile."""
        with self._lock:
            if ev is not None and ev.is_set():
                return False
            try:
                if self._ser and self._ser.is_open:
                    self._ser.write(pkt)
                    return True
            except Exception as e:
                print(f"[rot:{self.name}] write error: {e}")
        return False

    def _read_pos(self, timeout: float = 2.5) -> float | None:
        """Send STATUS, read the reply (format depends on protocol - see
        _status_pkt/_decode). Returns self.az in simulation mode."""
        if self.sim:
            return self.az
        if not self._ser or not self._ser.is_open:
            return None
        with self._lock:
            try:
                self._ser.reset_input_buffer()
                self._ser.write(self._status_pkt())
                buf      = bytearray()
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline and not self._hurry.is_set():
                    n = self._ser.in_waiting
                    if n:
                        buf.extend(self._ser.read(n))
                        if len(buf) >= 5:
                            az = self._decode(bytes(buf))
                            if az is not None:
                                return az
                    else:
                        time.sleep(0.05)
            except Exception as e:
                print(f"[rot:{self.name}] read error: {e}")
        return None

    # ── Connect ───────────────────────────────────────────────────────────────
    def connect(self) -> bool:
        """Blocking (up to ~3 s) - call it in a thread."""
        self._retry_at = time.monotonic() + self.RETRY_S
        if self.model == DUMMY_MODEL:
            self.sim, self.connected = True, False
            return True
        ser = None
        try:
            if not HAS_SERIAL:
                raise IOError("pyserial unavailable")
            # Windows: COM1..COM9 work as-is, COM10+ needs \\.\COMx
            p = ("\\\\.\\"+self.port
                 if sys.platform == "win32" and re.match(r"^COM[0-9]+$", self.port, re.I)
                 else self.port)
            self._ser = ser = serial.Serial(
                port=p, baudrate=self.speed,
                bytesize=8, parity="N", stopbits=1, timeout=0.1)
            az = self._read_pos(3.0)
            if az is None:
                raise IOError("no response to STATUS (3s timeout)")
            if self._closed:
                raise IOError("closed")
            self.az        = az
            self._misses   = 0
            self.last_err  = ""
            self.connected = True
            proto_label = "Yaesu GS-232A" if self.protocol == "yaesu" else "SPID"
            print(f"[rotator] {self.name} {proto_label} @ {self.port} {self.speed}bd - az={self.az:.0f}deg")
            return True
        except Exception as e:
            if str(e) != self.last_err:       # retried once a minute
                print(f"[rotator] {self.name}: {e} -> not connected")
            self.last_err  = str(e)
            if ser:
                try: ser.close()
                except: pass
            self._ser      = None
            self.connected = False
            return False

    # ── Go To ─────────────────────────────────────────────────────────────────
    def go_to(self, az: float) -> bool:
        """False: the rotor is not connected, nothing was started."""
        az = float(az)
        if not math.isfinite(az):
            raise ValueError("azimuth")
        if not (self.sim or self.connected):
            return False
        self._stop_ev.set()                   # ends the previous move, if any
        self._stop_ev = ev = threading.Event()
        self.taz = az % 360
        self.moving = True
        self.bcast()
        threading.Thread(target=self._sim_worker if self.sim else self._move_worker,
                         args=(ev,), daemon=True).start()
        return True

    def _done(self, ev):
        if self._stop_ev is ev:               # not when a newer move has started
            self.moving = False
            self.bcast()

    def _move_worker(self, ev):
        """STOP -> SET, then read the position every 0.5 s until the target.
        The command is repeated only when the rotor has stood still (or has
        not answered) for STALL_S, at most MAX_TRIES times."""
        for step in range(1, self.MAX_TRIES + 1):
            if ev.is_set() or _angle(self.az, self.taz) < 2.0:
                break
            print(f"[rotator] {self.name} try {step}/{self.MAX_TRIES}: "
                  f"az={self.az:.0f}° → target={self.taz:.0f}°")
            self._write(self._stop_pkt(), ev)
            if ev.wait(0.5): break
            self._write(self._set_pkt(self.taz), ev)
            seen, seen_at = self.az, time.monotonic()
            while time.monotonic() - seen_at < self.STALL_S and not ev.wait(0.5):
                pos = self._read_pos(1.0)
                if pos is None or ev.is_set():
                    continue
                self.az = pos
                self.bcast()
                if _angle(pos, seen) >= 1.0:
                    seen, seen_at = pos, time.monotonic()
                if _angle(pos, self.taz) < 2.0:
                    break
        if not ev.is_set():
            print(f"[rotator] {self.name} az={self.az:.0f}° (target {self.taz:.0f}°)")
        self._done(ev)

    def _sim_worker(self, ev):
        """Motion simulation ~3°/s, updated every 100ms for smoothness."""
        while not ev.is_set():
            diff = self.taz - self.az
            if abs(diff) < 0.5:
                self.az = self.taz
                break
            # 3°/s at a 0.1s update interval = 0.3° per step
            self.az += 3.0 * (1 if diff > 0 else -1) * 0.1
            self.bcast()
            ev.wait(0.1)
        self._done(ev)

    def stop(self) -> bool:
        """Returns True if the stop command was actually written to the
        port. FIX - this used to call
        _write() and ignore its return value entirely, then UNCONDITIONALLY
        set self.moving=False and broadcast "stopped" to every client - so
        if the port write silently failed (not open, or a transient
        error - _write() swallows exceptions and just returns False), the
        UI confidently showed "stopped" while the rotor never received
        anything and kept turning to its last target. Now retries once
        (a single failed write is often transient - lock contention with
        the poll happening in the SAME instant) and reports failure back
        to the caller instead of pretending it worked."""
        self._stop_ev.set()
        self.moving = False
        ok = True
        if not self.sim:
            self._hurry.set()       # a position read gives up the port at once
            try:
                ok = self._write(self._stop_pkt())
                if not ok:
                    print(f"[rotator] {self.name} STOP write FAILED, retrying once")
                    ok = self._write(self._stop_pkt())
            finally:
                self._hurry.clear()
        self.bcast()
        if ok:
            print(f"[rotator] {self.name} STOP az={self.az:.0f}°")
        else:
            print(f"[rotator] {self.name} STOP write FAILED (port not open?) - "
                     f"rotor may still be turning despite UI showing stopped")
        return ok

    def poll(self):
        """Called every 2 s while the rotor stands still (blocking): reads the
        position; a silent controller is closed and retried every RETRY_S."""
        if self.sim or self.moving or self._closed:
            return
        if not self.connected:
            if time.monotonic() >= self._retry_at:
                self.connect()
            return
        pos = self._read_pos(1.5)
        if pos is not None:
            self.az, self._misses = pos, 0
        elif not (self.moving or self._hurry.is_set()):
            self._misses += 1
            if self._misses >= 5:
                print(f"[rotator] {self.name}: controller does not answer -> not connected")
                self.last_err  = "no answer"
                self.connected = False
                self._retry_at = time.monotonic() + self.RETRY_S
                ser, self._ser = self._ser, None
                if ser:
                    try: ser.close()
                    except: pass

    def close(self):
        self._closed = True
        self._stop_ev.set()
        if self._ser:
            try: self._ser.close()
            except: pass
            self._ser = None
