"""
deepcw_engine.py — DeepCW server-side decoder

Model: e04/deepcw-engine (MIT)
- ONNX Runtime inference
- Audio PCM Float32 @ 3200 Hz via WebSocket
- windows joined by deepcw_stitch -> text -> broadcast to the UI

NOTE ON TRANSLATION SCOPE: the "msg" field passed to _bcast() in download()
reaches the browser verbatim via the "deepcw_progress" WS broadcast —
public/js/ws.js renders msg.msg directly into the DOM with no I18n lookup
(same pattern as deepcw_model.py). Those four progress strings are
deliberately left in Polish; everything else (comments, docstrings,
print() logs) is translated.
"""
from __future__ import annotations
import asyncio
import json
import pathlib
import time
import urllib.request

import numpy as np

import deepcw_stitch

# The model is kept in the DATA directory (APPDATA), not next to the EXE —
# otherwise every update would delete the downloaded model (the same
# problem as with the QSO log).
try:
    from config import DATA as _DATA
    MODEL_DIR = pathlib.Path(_DATA) / "deepcw"
except Exception:
    MODEL_DIR = pathlib.Path("deepcw")
MODEL_FILE = MODEL_DIR / "model.onnx"
META_FILE  = MODEL_DIR / "model.onnx.json"
MODEL_URL  = "https://raw.githubusercontent.com/e04/deepcw-engine/main/model.onnx"
META_URL   = "https://raw.githubusercontent.com/e04/deepcw-engine/main/model.onnx.json"

# Text added to the list, with the level and the time of a reading: print() is
# invisible in the packaged program. Size-capped, must never raise.
_DEEPCW_LOG_FILE = MODEL_DIR / "deepcw.log"
_DEEPCW_LOG_MAX_BYTES = 500_000


def _deepcw_log_line(msg: str):
    try:
        ts = time.strftime('%Y-%m-%d %H:%M:%S')
        line = f"[{ts}] {msg}\n"
        if _DEEPCW_LOG_FILE.exists() and _DEEPCW_LOG_FILE.stat().st_size > _DEEPCW_LOG_MAX_BYTES:
            try:
                data = _DEEPCW_LOG_FILE.read_text(encoding='utf-8', errors='ignore')
                _DEEPCW_LOG_FILE.write_text(data[len(data) // 2:], encoding='utf-8')
            except Exception:
                pass
        with open(_DEEPCW_LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line)
    except Exception:
        pass  # logging must never break CW decoding

# ── Model metadata (from model.onnx.json) ───────────────────────────────────────
DEFAULT_META = {
    "chars": list(",./0123456789?ABCDEFGHIJKLMNOPQRSTUVWXYZ "),
    "blank_index": 41,
    "sample_rate": 3200,
    "fft_length": 256,
    "hop_length": 48,
    "spectrogram_min_freq_hz": 400.0,
    "spectrogram_max_freq_hz": 1200.0,
    "spectrogram_frequency_bins": 65,
    "normalization": "log1p",
    "onnx_input_name": "spectrogram",
    "onnx_output_name": "log_probs",
    "num_classes": 42,
}


class DeepCWEngine:
    """Reads the last seconds of audio once a second. The windows overlap and
    deepcw_stitch joins them by time, so the list gets each character once,
    about 1.5-2 s after it was sent; what is newer goes to the live line."""

    STEP_S    = 1.0          # between two readings
    MIN_S     = 2.0          # audio needed for the first one
    LONGEST_S = 12.0         # longest window the model was trained for
    LINE      = 64           # characters in a line of the list
    PAUSE_S   = 4.0          # silence that starts a new line

    def __init__(self):
        self.session  = None
        self.meta     = DEFAULT_META
        self._ready   = False
        self._infer_busy = False
        self._stride  = 2                  # input frames per output frame, see load()
        self._rms_threshold = 0.003        # below: dead input, muted radio
        self._infer_s = 0.0                # duration of one reading, averaged
        self._cap_left = 0
        self.reset()

    # ── Model download ───────────────────────────────────────────────────────
    def get_status(self) -> dict:
        has = MODEL_FILE.exists()
        size = MODEL_FILE.stat().st_size if has else 0
        return {
            "hasModel": has,
            "ready": self._ready,
            "sizeBytes": size,
            "sizeMB": round(size / 1e6, 1),
        }

    async def download(self, broadcast_fn=None) -> dict:
        MODEL_DIR.mkdir(exist_ok=True)

        async def _bcast(msg, pct, recv=0, total=0):
            if not broadcast_fn: return
            detail = f"{recv/1e6:.1f}/{total/1e6:.1f} MB" if total else f"{recv/1e6:.1f} MB"
            await broadcast_fn({"type": "deepcw_progress", "msg": msg,
                                "pct": pct, "detail": detail})

        try:
            await _bcast("Pobieranie metadanych...", 0)
            req = urllib.request.Request(META_URL, headers={"User-Agent": "curl/7.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                META_FILE.write_bytes(r.read())
            print("[deepcw] Metadata downloaded", flush=True)

            await _bcast("Pobieranie modelu (15 MB)...", 2)
            req = urllib.request.Request(MODEL_URL, headers={"User-Agent": "curl/7.0"})

            # Download in an executor thread so as not to block the event loop
            loop = asyncio.get_event_loop()

            def _download_sync():
                with urllib.request.urlopen(req, timeout=120) as r:
                    total = int(r.headers.get("Content-Length", 0))
                    data  = bytearray()
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        data.extend(chunk)
                return bytes(data), total

            data, total = await loop.run_in_executor(None, _download_sync)
            MODEL_FILE.write_bytes(data)
            print(f"[deepcw] Model downloaded: {len(data)/1e6:.1f} MB", flush=True)
            await _bcast(f"✓ Model gotowy ({len(data)/1e6:.1f} MB)", 100, len(data), total)
            await self.load()
            return {"ok": True, "sizeBytes": len(data)}
        except Exception as e:
            print(f"[deepcw] Download error: {e}", flush=True)
            await _bcast(f"✗ {e}", -1)
            return {"ok": False, "error": str(e)}

    # ── Load the model into ONNX Runtime ─────────────────────────────────────────
    async def load(self):
        if not MODEL_FILE.exists():
            return False
        try:
            import onnxruntime as ort
            if META_FILE.exists():
                self.meta = json.loads(META_FILE.read_text())
            loop = asyncio.get_event_loop()
            # ONNX parallelizes inference across ALL cores by default. With
            # a 15MB model and a 10s window, the thread-coordination
            # overhead can exceed the gain, and each thread is extra
            # working memory. One thread = less RAM and less contention
            # with the audio path.
            _so = ort.SessionOptions()
            _so.intra_op_num_threads = 1
            _so.inter_op_num_threads = 1
            _so.enable_mem_pattern   = False   # lower memory overhead
            self.session = await loop.run_in_executor(
                None, lambda: ort.InferenceSession(str(MODEL_FILE),
                    sess_options=_so,
                    providers=["CPUExecutionProvider"])
            )
            # Pre-warm scipy in the SAME background thread. scipy is used later
            # in feed() for the anti-aliasing filter, and its first import
            # unpacks the library from the PyInstaller bundle — a one-off but
            # loop-blocking cost (looplag stack showed rthook_scipy/extract).
            # Doing it here, off the event loop, means the first real decode
            # does not stall the loop.
            try:
                await loop.run_in_executor(
                    None, lambda: __import__("scipy.signal"))
            except Exception:
                pass
            # Input frames per output frame, asked from the model itself
            probe = np.zeros((1, 1, 200, self.meta["spectrogram_frequency_bins"]), np.float32)
            got = self.session.run([self.meta["onnx_output_name"]], {self.meta["onnx_input_name"]: probe})[0]
            self._stride = max(1, round(200 / got.shape[1]))
            self.reset()
            self._ready = True
            print(f"[deepcw] Model loaded, input {self.meta.get('normalization')}", flush=True)
            return True
        except Exception as e:
            print(f"[deepcw] Load error: {e}", flush=True)
            return False

    # ── Accept PCM Float32 ────────────────────────────────────────────────────
    async def feed(self, pcm_f32: np.ndarray, src_rate: int, broadcast_fn=None) -> str | None:
        """Returns the text added to the list, or None."""
        if not self._ready or self.session is None:
            return None
        sr = self.meta["sample_rate"]
        if src_rate != sr:
            # In a thread: numpy.convolve would block the event loop
            def _resample(_pcm):
                _p = self._lowpass(_pcm, src_rate, sr * 0.45)
                _tl = int(round(len(_p) * sr / src_rate))
                if _tl > 0:
                    _xp = np.linspace(0, len(_p)-1, _tl)
                    _p = np.interp(_xp, np.arange(len(_p)), _p).astype(np.float32)
                return _p
            pcm_f32 = await asyncio.get_running_loop().run_in_executor(None, _resample, pcm_f32)
        self._capture_feed(pcm_f32)
        self._buf = np.concatenate([self._buf, pcm_f32])[-int((self.LONGEST_S + 3) * sr):]
        self._end += len(pcm_f32)
        # A slow computer reads less often instead of falling behind
        step = min(3.0, max(self.STEP_S, self._infer_s * 3))
        if self._infer_busy or self._end - self._read_at < step * sr or self._end - self._origin < self.MIN_S * sr:
            return None
        self._infer_busy = True
        try:
            return await self._decode(broadcast_fn)
        finally:
            self._infer_busy = False       # on every exit path, or the decoder goes silent

    def _signal(self, x):
        """Frequency of the strongest tone, None when the band is empty."""
        sr = self.meta["sample_rate"]
        p = np.abs(np.fft.rfft(x * np.hanning(len(x))))
        f = np.fft.rfftfreq(len(x), 1 / sr)
        m = (f >= self.meta["spectrogram_min_freq_hz"]) & (f <= self.meta["spectrogram_max_freq_hz"])
        p, f = p[m], f[m]
        if p.max() < 4 * np.median(p) + 1e-9:       # noise alone gives 3-4
            return None
        # power summed over the width of a keyed signal
        w = max(1, int(10 / (f[1] - f[0])))
        return float(f[int(np.argmax(np.convolve(p ** 2, np.ones(w), "same")))])

    async def _decode(self, broadcast_fn):
        sr, end, state = self.meta["sample_rate"], self._end, self._state
        self._read_at = end
        recent = self._buf[-min(len(self._buf), end - self._origin, 10 * sr):]
        rms = float(np.sqrt(np.mean(recent ** 2)))
        if broadcast_fn:
            await broadcast_fn({"type": "deepcw_vu", "level": round(min(1.0, rms * 8.0), 3)})
        tone = self._signal(recent) if rms >= self._rms_threshold else None
        if tone is None:                            # nothing to read: no inference
            if self._stitch is None:
                self._origin = end - int(self.MIN_S * sr)
                return None
            text, live = self._stitch.read(final=True)
            self._stitch = None
            self._origin = end - int(self.MIN_S * sr)
            await self._show(text, "", broadcast_fn, close=True)
            return text or None
        if self._stitch is None:
            self._stitch = deepcw_stitch.Stitcher({**self.meta, "output_time_stride": self._stride})
        st = self._stitch
        have = end - self._origin - len(self._buf)  # audio before this sample is gone
        start = max(st.window_start(end - self._origin, int(self.LONGEST_S * sr)), -(-have // st.hop))
        audio = self._buf[len(self._buf) - (end - self._origin - start * st.hop):].copy()
        t0 = time.perf_counter()
        out = await asyncio.get_running_loop().run_in_executor(None, self._infer, audio, tone)
        took = time.perf_counter() - t0
        self._infer_s = took if not self._infer_s else self._infer_s * 0.8 + took * 0.2
        if state is not self._state:                # switched off meanwhile
            return None
        st.add(start, out)
        text, live = st.read()
        await self._show(text, live, broadcast_fn, close=not live and st.silent_for() > self.PAUSE_S)
        if text.strip():
            _deepcw_log_line(f"{text!r} live={live!r} tone={tone:.0f} rms={rms:.4f} {took*1000:.0f}ms")
        return text or None

    async def _show(self, text, live, broadcast_fn, close=False):
        """The list: the current line is replaced as a whole. The message with
        close starts a new one."""
        self._line = (self._line + text).lstrip()
        msgs = []
        while len(self._line) > self.LINE:
            cut = self._line.rfind(" ", self.LINE // 2, self.LINE + 1)
            if cut < 0:
                cut = self.LINE
            msgs += [{"block": self._line[:cut], "preview": live}, {"block": "", "preview": live, "close": True}]
            self._line, self._shown = self._line[cut:].lstrip(), ""
        line = self._line.rstrip()
        if line != self._shown or live != self._live:
            msgs.append({"block": line, "preview": live})
        self._shown, self._live = line, live
        if close and line:
            msgs.append({"block": "", "preview": live, "close": True})
            self._line = self._shown = ""
        if broadcast_fn:
            for m in msgs:
                await broadcast_fn({"type": "deepcw_text", **m})

    # ── Known calls ───────────────────────────────────────────────────────────
    # From FT8 decodes and the log; the browser marks them in the list. The text
    # itself is never changed to match them: the model misreads less often than
    # a similar call would be put in place of the right one.
    _known_calls: set = set()

    @classmethod
    def add_known_calls(cls, calls):
        """Add calls to the validation pool (uppercase, no junk)."""
        for c in calls or ():
            c = (c or "").strip().upper()
            # Callsign: 3-10 characters, contains a digit and a letter
            if (3 <= len(c) <= 10 and any(ch.isdigit() for ch in c)
                    and any(ch.isalpha() for ch in c)):
                cls._known_calls.add(c)
        # Memory limit — the pool lives in RAM, can't grow without bound
        if len(cls._known_calls) > 20000:
            cls._known_calls = set(list(cls._known_calls)[-10000:])

    def reset(self):
        """Clear the decoder's state (when toggling the window on/off)."""
        self._buf    = np.zeros(0, dtype=np.float32)
        self._end    = self._read_at = self._origin = 0    # samples received, at the last reading, where the text starts
        self._stitch = None
        self._line = self._shown = self._live = ""
        self._state  = object()            # a reading still running belongs to the old one

    def start_capture(self, seconds: float = 15.0) -> str:
        """Enable audio recording EXACTLY as it's fed to the model.

        Diagnostics: lets you listen to what the decoder actually gets —
        after resampling to 3200Hz and after the anti-aliasing filter,
        right before inference. If the file has a clean CW tone, the
        problem is in the model itself; if it's garbled — it's in the
        audio path before it.
        """
        self._cap_buf = []
        self._cap_left = int(seconds * self.meta["sample_rate"])
        self._cap_path = str(MODEL_DIR / "deepcw_capture.wav")
        print(f"[deepcw] Audio recording enabled ({seconds:.0f}s) -> "
              f"{self._cap_path}", flush=True)
        return self._cap_path

    def _capture_feed(self, pcm: np.ndarray):
        """Append samples to the recording; once complete — write the WAV file."""
        if not getattr(self, "_cap_left", 0):
            return
        self._cap_buf.append(pcm.copy())
        self._cap_left -= len(pcm)
        if self._cap_left > 0:
            return
        try:
            import wave
            data = np.concatenate(self._cap_buf)
            # float32 -1..1 -> int16
            pcm16 = np.clip(data, -1.0, 1.0)
            pcm16 = (pcm16 * 32767).astype(np.int16)
            with wave.open(self._cap_path, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(self.meta["sample_rate"])
                w.writeframes(pcm16.tobytes())
            _peak = float(np.max(np.abs(data))) if data.size else 0.0
            _rms  = float(np.sqrt(np.mean(data**2))) if data.size else 0.0
            print(f"[deepcw] RECORDING DONE: {self._cap_path} "
                  f"({len(data)/self.meta['sample_rate']:.1f}s, "
                  f"peak={_peak:.3f}, rms={_rms:.4f})", flush=True)
        except Exception as e:
            print(f"[deepcw] Audio recording error: {e}", flush=True)
        finally:
            self._cap_buf = []
            self._cap_left = 0

    def _lowpass(self, x: np.ndarray, sr: int, cutoff: float) -> np.ndarray:
        """Low-pass filter (FIR, Hamming window) before decimation.

        Keeps STATE between successive audio chunks — the browser sends
        sound in pieces, so filtering each one separately would leave
        discontinuities at the seams (clicks that the model sees as
        characters).

        Coefficients are computed once and cached; the filtering cost is a
        fraction of a millisecond, negligible compared to inference itself.
        """
        if x.size == 0:
            return x
        key = (sr, round(cutoff))
        if getattr(self, "_lp_key", None) != key:
            # 63 taps = a compromise between rolloff steepness and cost
            n_taps = 63
            fc = cutoff / sr                      # normalized frequency
            m = np.arange(n_taps) - (n_taps - 1) / 2
            h = np.sinc(2 * fc * m) * np.hamming(n_taps)
            self._lp_taps = (h / h.sum()).astype(np.float32)
            self._lp_key = key
            self._lp_tail = np.zeros(n_taps - 1, dtype=np.float32)

        # Prepend the tail from the previous call, filter, save the new tail
        xin = np.concatenate([self._lp_tail, x])
        self._lp_tail = xin[-(len(self._lp_taps) - 1):].copy()
        return np.convolve(xin, self._lp_taps, mode="valid").astype(np.float32)

    def _infer(self, audio: np.ndarray, tone: float | None = None) -> np.ndarray:
        # Lower the priority of THIS thread (inference), so the audio path
        # and networking always get precedence. Without this, a heavy ONNX
        # inference could momentarily occupy every core and choke audio
        # (Python at 100% in /perf). Via ctypes on Windows; via os.nice
        # elsewhere — best-effort, errors are ignored (not critical).
        if not getattr(self, "_prio_lowered", False):
            try:
                import sys as _sys
                if _sys.platform == "win32":
                    import ctypes
                    # THREAD_PRIORITY_BELOW_NORMAL = -1
                    ctypes.windll.kernel32.SetThreadPriority(
                        ctypes.windll.kernel32.GetCurrentThread(), -1)
                else:
                    import os as _os
                    _os.nice(5)
                self._prio_lowered = True
            except Exception:
                self._prio_lowered = True   # don't keep retrying
        m   = self.meta
        inp = deepcw_stitch.spectrogram(audio, m, tone)
        return self.session.run([m["onnx_output_name"]], {m["onnx_input_name"]: inp})[0][0]


# Singleton
deepcw_engine = DeepCWEngine()
