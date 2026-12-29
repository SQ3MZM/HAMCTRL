#!/usr/bin/env python3
"""
digi.py - the DIGI window (RTTY, PSK, JTTY) on the server: receiving, audio
waterfall and transmitting. The modems are in digi_modem.py and jtty_modem.py.

There is one radio, so there is one receiver: the tuning belongs to whoever
holds the TRX, everybody else with the window open sees the same text. It
runs only while somebody has the window open. Transmitting takes the same
path as FT8 and TUNE (digi TX level, _ft8_tx_lock, PTT, TX time limit).
"""
import asyncio
import base64
import re
import time

import numpy as np

import digi_modem as dm
import jtty_modem as jt
import waterfall

MODES = {"RTTY": None, "PSK31": 31.25, "PSK63": 62.5, "PSK125": 125.0, "JTTY": 0}   # PSK speed
SPLIT_NEAR = (-3000, 10000) # VFO B this far from A was set for a split
BAUDS, SHIFTS = (45.45, 50.0, 75.0), (170, 200, 450)
WF_LO, WF_HI, WF_N = 200, 3000, 8192
RATE, FRAME = 48000, 960                       # 20 ms
MAX_QUEUE = 1500                               # characters waiting to be sent


def lower_sideband(mode: str) -> bool:
    """The audio spectrum is upside down on LSB (and in the radio's own RTTY)."""
    m = (mode or "").upper()
    return m.startswith(("LSB", "PKTLSB", "DIGL")) or m == "RTTY"


def is_data_mode(mode: str) -> bool:
    m = (mode or "").upper()
    return m.endswith("-D") or m.startswith(("PKT", "DIG", "DATA"))


class LevelFinder:
    """Search for the digital TX level: from a quiet tone upwards until the ALC
    starts to work, then back in smaller steps until it rests again."""

    LIMIT, TOP, LOW = 5.0, 8.0, 0.05           # ALC in %, highest and lowest level

    def __init__(self, level):
        self.level = min(1.0, max(0.1, level / 8))
        self.down = False
        self.done = self.error = ""

    def reading(self, alc):
        """ALC measured at the present level. Changes the level, or ends."""
        if alc > self.LIMIT:
            self.down = True
            self.level /= 1.122                 # 1 dB
            if self.level < self.LOW:
                self.error = "high"
        elif self.down:
            self.done = "ok"
        elif self.level >= self.TOP:
            self.error = "low"
        else:
            self.level = min(self.TOP, self.level * 1.26)   # 2 dB


class Digi:
    def __init__(self, app):
        self.app = app
        self.viewers = set()
        self.cfg = {"mode": "RTTY", "f": 1500.0, "baud": 45.45, "shift": 170,
                    "rev": False, "afc": True, "sql": True,
                    "lock": False, "txf": 1500.0}
        self.text = ""                         # for a window opened later
        self._last_tx = None
        self.rx = None
        self._lsb = None
        self._task = None
        self._recent = np.zeros(0)
        self._wf_pow = self._wf_level = None
        self.tx_on, self.tx_stop = False, False
        self._queue = ""
        self._tx_ws, self._tx_uid = None, None
        self.tx_task = None
        self._ending = False                   # this transmission takes no more text

    # ── state ────────────────────────────────────────────────────────
    def tx_f(self):
        """Centre of our transmission: the receive frequency unless locked."""
        return self.cfg["txf"] if self.cfg["lock"] else self.cfg["f"]

    def tones(self, f=None):
        """(mark, space) in the audio."""
        f, half = f or self.cfg["f"], self.cfg["shift"] / 2
        up = lower_sideband(self.app.rig.mode) == self.cfg["rev"]    # mark is the upper tone
        return (f + half, f - half) if up else (f - half, f + half)

    def data_ok(self) -> bool:
        """Is the modulation taken from the computer? Only an Icom with a DATA
        mode can be checked; other radios work on plain USB, as in FT8."""
        rig, p = self.app.rig, getattr(self.app.rig, "profile", None)
        if is_data_mode(rig.mode):
            return True
        return (p is None or not p.get("data_mode_supported", True)) and rig.mode in ("USB", "LSB")

    def state(self) -> dict:
        m, s = self.tones()
        return {"type": "digi_state", **self.cfg, "mark": round(m), "space": round(s), "tx": self.tx_on, "txf": round(self.tx_f(), 1),
                "lsb": lower_sideband(self.app.rig.mode), "data": self.data_ok()}

    async def send_state(self):
        await self.app.hub.broadcast(self.state())

    def _retune(self):
        self.rx = None

    def set(self, d: dict):
        """Change of settings from the window; anything odd is ignored."""
        c = self.cfg
        old = dict(c)
        if d.get("mode") in MODES:
            c["mode"] = d["mode"]
        try:
            if "f" in d:
                c["f"] = float(min(2900, max(300, float(d["f"]))))
                if d.get("snap") and len(self._recent):
                    psk = MODES[c["mode"]]
                    c["f"] = round(jt.snap(self._recent, self._fs, c["f"]) if c["mode"] == "JTTY" else dm.snap(self._recent, self._fs, c["f"], "psk" if psk else "rtty", psk or 0, c["shift"]), 1)
            if float(d.get("baud", 0)) in BAUDS:
                c["baud"] = float(d["baud"])
            if int(d.get("shift", 0)) in SHIFTS:
                c["shift"] = int(d["shift"])
        except (TypeError, ValueError):
            pass
        if d.get("lock") and not c["lock"]:
            c["txf"] = c["f"]
        for k in ("rev", "afc", "sql", "lock"):
            if k in d:
                c[k] = bool(d[k])
        if c != old or "f" in d:              # the same again would only break the text being received
            self._retune()

    # ── receiving ────────────────────────────────────────────────────
    def open(self, ws):
        self.viewers.add(ws)
        if not self._task or self._task.done():
            self._last_tx = None                # new text starts on a new line
            self._task = asyncio.ensure_future(self._loop())

    def close(self, ws):
        self.viewers.discard(ws)

    def _receiver(self, fs):
        lsb = lower_sideband(self.app.rig.mode)
        if self.rx is None or lsb != self._lsb or self.rx.fs != fs:
            self._lsb = lsb
            c = self.cfg
            if c["mode"] == "RTTY":
                self.rx = dm.RttyRx(fs, *self.tones(), c["baud"], afc=c["afc"])
            elif c["mode"] == "JTTY":
                self.rx = jt.JttyRx(fs, c["f"], afc=c["afc"], lsb=lsb)
            else:
                self.rx = dm.PskRx(fs, c["f"], MODES[c["mode"]], afc=c["afc"])
            if not c["sql"]:
                self.rx.squelch = -1.0
        return self.rx

    def _row(self, x, fs):
        """One waterfall line, 0-255 per bin (see waterfall.Leveler)"""
        p = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2 + 1e-12
        a, b = (int(f * len(x) / fs) for f in (WF_LO, WF_HI))
        p = p[a:b]
        if self._wf_pow is None or len(self._wf_pow) != len(p):
            self._wf_pow, self._wf_level = p, waterfall.Leveler(fs / len(x), 0.13, edge=4)
        self._wf_pow = self._wf_pow + 0.5 * (p - self._wf_pow)      # calmer noise
        return base64.b64encode(self._wf_level.column(10 * np.log10(self._wf_pow)).tobytes()).decode()

    def _work(self, pcm, fs, wf):
        """Everything heavy, in a thread. -> (text, waterfall line or None)"""
        rx = self._receiver(fs)
        text = rx.feed(pcm)
        n = int(WF_N * fs / 48000)
        row = self._row(self._recent[-n:], fs) if wf and len(self._recent) >= n else None
        return text, row

    async def _loop(self):
        audio, app = self.app.audio, self.app
        q = audio.subscribe_rx_pcm(asyncio.get_running_loop(), maxsize=100)
        last_wf = last_info = 0.0
        mode, failed = app.rig.mode, False
        try:
            while self.viewers:
                self.viewers = {w for w in self.viewers if w in app.online_users}
                if app.rig.mode != mode:        # USB/LSB, DATA on/off
                    mode = app.rig.mode
                    await self.send_state()
                parts = []
                try:
                    parts.append(await asyncio.wait_for(q.get(), 0.5))
                except asyncio.TimeoutError:
                    continue
                await asyncio.sleep(0.08)
                while not q.empty():
                    parts.append(q.get_nowait())
                if app.rig.ptt:                 # our own transmission is not decoded
                    self.rx = None
                    continue
                self._fs = fs = int(audio._rx_rate)
                pcm = np.frombuffer(b"".join(parts), "<i2").astype(np.float64) / 32768
                self._recent = np.concatenate([self._recent, pcm])[-2 * fs:]
                now = time.monotonic()
                wf = now - last_wf > 0.12
                rx = self.rx
                text, row = await asyncio.to_thread(self._work, pcm, fs, wf)
                if row:
                    last_wf = now
                    await app.hub.broadcast({"type": "digi_wf", "lo": WF_LO, "hi": WF_HI, "row": row})
                if text:
                    await self._show(text)
                if now - last_info > 0.5 and self.rx is rx and rx is not None:
                    last_info = now
                    off = (rx.mark - self.tones()[0]) if self.cfg["mode"] == "RTTY" else rx.f - self.cfg["f"]
                    await app.hub.broadcast({"type": "digi_info", "off": round(off, 1), "q": round(float(rx.quality), 2),
                                             "open": bool(rx.quality >= (0.53 if self.cfg["mode"] == "RTTY" else 0.5))})
                    # AFC has moved: the markers and our own transmission follow
                    if abs(off) >= 3 and self.cfg["afc"]:
                        self.cfg["f"] = round(self.cfg["f"] + off, 1)
                        await self.send_state()
        except Exception as e:
            failed = True
            print(f"[digi] receiver stopped: {type(e).__name__}: {e}", flush=True)
        finally:
            audio.unsubscribe_rx_pcm(q)
            self.rx = None
        if failed:                              # the window is still open: start again
            await asyncio.sleep(1)
            if self.viewers:
                self._task = asyncio.ensure_future(self._loop())

    async def _show(self, text, tx=False):
        if tx != self._last_tx and self.text and not self.text.endswith("\n"):
            self.text += "\n"
        self._last_tx = tx
        self.text = (self.text + text)[-6000:]
        await self.app.hub.broadcast({"type": "digi_text", "text": text, "tx": tx})

    # ── split ────────────────────────────────────────────────────────
    async def split(self, on: bool) -> str:
        """Split for working a station that listens elsewhere: receive on VFO
        A, transmit on B. VFO B has a mode of its own, so A is copied to it
        first and only then B gets its frequency: the one it had when it was
        near, otherwise 1 kHz up. Split goes on only when the radio confirms
        both. Returns the reason when it can't be done."""
        rig = self.app.rig
        if self.tx_on or rig.ptt:
            return "Trwa nadawanie — najpierw je zatrzymaj"
        if on:
            a, b = int(rig.freq), int(rig.freq_b or 0)
            if b == a or not SPLIT_NEAR[0] <= b - a <= SPLIT_NEAR[1]:
                b = a + 1000
            if hasattr(rig, "read_vfo_b") and await rig.read_vfo_b() is None:
                return "To radio nie pozwala ustawić VFO B z programu — włącz split na radiu"
            await rig.vfo_equalize()
            await rig.set_freq_b(b)
            why = await self.split_wrong(b)
            if why:
                return why
        if await rig.set_split(on) is False:
            return "Radio nie przyjęło zmiany: SPLIT"
        await self.app.hub.broadcast({"type": "split", "split": on, "freqB": rig.freq_b})
        return ""

    async def split_wrong(self, want=None) -> str:
        """Reason not to transmit on VFO B: another mode than on A, or not
        the frequency it was set to."""
        rig = self.app.rig
        if not hasattr(rig, "read_vfo_b"):
            return ""                           # Hamlib: nothing to ask
        got = await rig.read_vfo_b()
        if got is None:
            return "Radio nie potwierdziło ustawienia VFO B"
        rig.freq_b = got[0]
        if want is not None and abs(got[0] - want) > 10:
            return "Radio nie potwierdziło ustawienia VFO B"
        return "" if got[1] else "VFO B ma inny tryb niż A — wyłącz i włącz SPLIT w tym oknie"

    # ── transmitting ─────────────────────────────────────────────────
    def halt(self):
        self._queue = ""
        self.tx_stop = True

    async def send(self, ws, uid, text: str) -> str:
        """Send the text (added to the end when already transmitting).
        Returns the reason when it can't be done. The caller has checked who
        may transmit."""
        app = self.app
        clean = re.sub(r"\r\n?", "\n", str(text or ""))[:MAX_QUEUE]
        mode = self.cfg["mode"]
        clean = {"RTTY": dm.rtty_text, "JTTY": jt.text}.get(mode, dm.psk_text)(clean)
        if not clean.strip():
            return "Nie ma nic do nadania"
        if self.tx_on:
            if uid != self._tx_uid:
                return "Trwa nadawanie"
            if self._ending or self.tx_stop:   # too late for this one: a new transmission right after it
                await asyncio.wait({self.tx_task})
                return "Trwa nadawanie" if self.tx_on else await self.send(ws, uid, text)
            if len(self._queue) + len(clean) <= MAX_QUEUE:
                self._queue += ("\n" if mode == "JTTY" else " ") + clean     # a JTTY message has an end
            return ""
        if not self.data_ok():
            return "Przełącz radio w tryb DATA (USB-D)"
        if app._qso_engine.is_active() or getattr(app, "_cq_task", None):
            return "Automat FT8 jest włączony — najpierw go zatrzymaj"
        if app.rig.ptt or app._ft8_tx_lock.locked() or app._tune_active or getattr(app, "_vk_playing", None):
            return "Trwa nadawanie — najpierw je zatrzymaj"
        if getattr(app.rig, "split", False):
            why = await self.split_wrong()      # also reads VFO B afresh
            if why:
                return why
            if (await app._is_split_cross_band())[0]:
                return "TX zablokowany — split między pasmami"
            if self.tx_on or app.rig.ptt:       # somebody was faster
                return "Trwa nadawanie — najpierw je zatrzymaj"
        self._queue, self._tx_ws, self._tx_uid = clean, ws, uid
        self.tx_on, self.tx_stop, self._ending = True, False, False
        self.tx_task = asyncio.ensure_future(self._transmit())
        return ""

    def _frames(self):
        """Audio in 20 ms frames, with the characters that start in them."""
        if self.cfg["mode"] == "JTTY":
            yield from self._jtty_frames()
            return
        psk = MODES[self.cfg["mode"]]
        amp = 0.12
        if psk:
            t = dm.PskTx(self.tx_f(), psk, amp)
            start = [(t.idle(), "") for _ in range(int(psk * 0.35))]
        else:
            t = dm.RttyTx(*self.tones(self.tx_f()), self.cfg["baud"], amp)
            start = [(t.idle(), "") for _ in range(3)]
        buf, chars, figs = np.zeros(0, np.int16), "", None

        def cut():
            nonlocal buf, chars
            while len(buf) >= FRAME:
                yield buf[:FRAME].tobytes(), chars
                buf, chars = buf[FRAME:], ""
        for a, _ in start:
            buf = np.concatenate([buf, a])
            yield from cut()
        while self._queue:
            ch, self._queue = self._queue[0], self._queue[1:]
            if psk:
                a = t.char(ch)
            else:
                # the shift state is carried in the letters/figures sent so far
                codes, figs = self._rtty(("\r\n" if ch == "\n" else ch), figs)
                a = np.concatenate([t.char(c) for c in codes]) if codes else np.zeros(0, np.int16)
            buf, chars = np.concatenate([buf, a]), chars + ch
            yield from cut()
        buf = np.concatenate([buf, t.tail() if psk else t.idle()])
        buf = np.concatenate([buf, np.zeros(FRAME - len(buf) % FRAME, np.int16)])
        yield from cut()

    def _jtty_frames(self):
        """The same for JTTY: whole messages, text shown frame by frame."""
        lsb = lower_sideband(self.app.rig.mode)
        while self._queue:
            line, _, self._queue = self._queue.partition("\n")
            for msg in jt.pack(line):
                a = jt.wave([t for w, _ in msg for t in jt.frame_tones(w)], self.tx_f(), lsb=lsb)
                a = np.concatenate([a, np.zeros(-len(a) % FRAME, np.int16)])
                size = len(a) / len(msg)
                show = {int(k * size / FRAME): s for k, (_, s) in enumerate(msg)}
                for i in range(len(a) // FRAME):
                    yield a[i * FRAME:(i + 1) * FRAME].tobytes(), show.get(i, "")
                yield bytes(2 * FRAME), "\n"

    @staticmethod
    def _rtty(s, figs):
        out = [] if figs is not None else [dm.LTRS]
        figs = figs or 0
        for ch in s:
            f, code = dm._ENC.get(ch, (0, None))
            if code is None:
                continue
            if code in dm._COMMON:
                if code == dm.SPACE and figs:
                    figs = -1                  # sent again after a space
            elif f != figs:
                out.append(dm.FIGS if f else dm.LTRS)
                figs = f
            out.append(code)
        return out, figs

    async def _transmit(self):
        app, audio = self.app, self.app.audio
        started = keyed = False
        gone, holder = None, app.radio_lock.get("user_id")
        async with app._ft8_tx_lock:
            try:
                if not audio.tx_active:
                    if not audio.start_tx(device=app.cfg.get("audio", {}).get("txDevice")):
                        await app.hub.broadcast({"type": "toast", "level": "error",
                                                 "msg": "⛔ Nie udało się otworzyć karty dźwiękowej TX"})
                        return
                    started = True
                audio.bulk_tx = True
                if self.tx_stop:
                    return
                keyed = True
                await app.rig.set_ptt(True)
                if not app.rig.ptt:
                    await app.hub.broadcast({"type": "toast", "level": "error",
                                             "msg": "⛔ Radio nie potwierdziło nadawania"})
                    return
                await app.hub.broadcast({"type": "ptt", "ptt": True})
                await app._start_tx_watchdog()
                await self.send_state()
                await self._show("\n", tx=True)
                t0, i = time.monotonic(), 0
                more = True
                while more:
                    more = False
                    for pcm, chars in self._frames():
                        if self.tx_stop or not app.rig.ptt:
                            break
                        # the operator has left or lost the radio: stop
                        if self._tx_ws not in app.online_users:
                            gone = gone or time.monotonic()
                            if time.monotonic() - gone > app._PTT_GONE_S:
                                break
                        else:
                            gone = None
                            if i % 500 == 0:
                                app.touch_activity(self._tx_uid)
                        if app.radio_lock.get("user_id") != holder:
                            break                          # released or taken over
                        audio.feed_tx_pcm(pcm)
                        if chars:
                            await self._show(chars, tx=True)
                        i += 1
                        delay = t0 + (i - 5) * 0.02 - time.monotonic()
                        if delay > 0:
                            await asyncio.sleep(delay)
                    else:
                        await asyncio.sleep(0.14)      # let the last frames play out
                        more = bool(self._queue) and not self.tx_stop and app.rig.ptt    # added meanwhile
                        t0, i = time.monotonic(), 0
                self._ending = True
            except Exception as e:
                print(f"[digi] TX error: {type(e).__name__}: {e}", flush=True)
            finally:
                self._ending = True
                self._queue = ""
                try:
                    while True:
                        audio._webrtc_pcm_queue.get_nowait()
                except Exception:
                    pass
                if keyed:
                    try:
                        await app.rig.set_ptt(False)
                    except Exception as e:
                        print(f"[digi] set_ptt(False) error: {e}", flush=True)
                    app.rig.ptt = False
                audio.bulk_tx = False
                if started and audio.tx_active:
                    audio.stop_tx()
                self.tx_on = False
                await app.hub.broadcast({"type": "ptt", "ptt": False})
                await self._show("\n")
                await self.send_state()
