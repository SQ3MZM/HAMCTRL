"""
deepcw_stitch.py - spectrogram and text assembly for the DeepCW model.

Overlapping windows are joined on the time axis: the character probabilities
of every window are averaged frame by frame, the middle of a window counting
more than its edges. A character has one place in time, so nothing is repeated
or lost where windows meet. Method and constants follow the example published
with the model (e04/deepcw-engine, MIT). numpy only.
"""
import numpy as np

UNKNOWN = -30.0


def spectrogram(audio, meta, tone=None, width=150.0):
    """Input of the model: [1, 1, time, frequency]. With tone (Hz) given,
    everything further than width from it is replaced by a quiet band."""
    n, hop, sr = meta["fft_length"], meta["hop_length"], meta["sample_rate"]
    lo = int(np.ceil(meta["spectrogram_min_freq_hz"] * n / sr))
    hi = int(np.floor(meta["spectrogram_max_freq_hz"] * n / sr)) + 1
    x = np.pad(np.asarray(audio, np.float32), n // 2, mode="reflect")
    fr = np.lib.stride_tricks.sliding_window_view(x, n)[::hop] * np.hanning(n + 1)[:-1].astype(np.float32)
    s = np.abs(np.fft.rfft(fr, axis=1)[:, lo:hi]).astype(np.float32)
    if tone:
        f = np.arange(lo, hi) * sr / n
        s[:, np.abs(f - tone) > width] = np.median(s)
    if str(meta.get("normalization", "log1p")).startswith("noise_q"):
        q = float(meta.get("noise_level_quantile", 0.9))
        k = int(q * (s.size - 1))
        noise = np.partition(s.ravel(), k)[k] / np.sqrt(-2 * np.log(1 - q))      # Rayleigh
        s = np.log1p(s / max(float(noise), float(s.max()) * 1e-3, 1e-5))
    else:
        s = np.log1p(s ** 2)                       # first version of the model
    return s[None, None].astype(np.float32)


def _log_softmax(v):
    v = v - v.max(-1, keepdims=True)
    return v - np.log(np.exp(v).sum(-1, keepdims=True))


def _smooth(v):
    v = np.clip(v, 0, 1)
    return v * v * (3 - 2 * v)


class Stitcher:
    """add() one window after another; read() gives (new final text, text
    that may still change). Times are frames since the start."""

    LEFT, GUARD = 4.0, 1.5          # seconds read again; seconds at the end not final yet
    GAP = 2.01                      # silence that ends a word even if the model gave no space

    def __init__(self, meta):
        self.chars, self.blank = meta["chars"], meta["blank_index"]
        self.space = self.chars.index(" ")
        self.hop = meta["hop_length"] * int(meta.get("output_time_stride", 2))
        self.fps = meta["sample_rate"] / self.hop
        self.base = 0                                       # frame of the first row
        self.sum = np.zeros((0, len(self.chars) + 1), np.float32)
        self.w = np.zeros(0, np.float32)
        self.frozen = self.done = 0                         # frames
        self.last = None                                    # end of the last final character
        self.after_space = True

    def window_start(self, end_sample, longest):
        """First frame of a window that ends at end_sample."""
        return max(0, int(self.frozen - self.LEFT * self.fps), int(np.ceil((end_sample - longest) / self.hop)))

    def add(self, start, logits, final=False):
        n = len(logits)
        p = _log_softmax(np.asarray(logits, np.float32))
        # neighbouring windows place a character a frame apart
        q = np.pad(p, ((1, 1), (0, 0)), constant_values=-np.inf)
        d = np.maximum(np.maximum(q[:-2], q[1:-1]), q[2:])
        d[:, self.blank] = p[:, self.blank]
        d = _log_softmax(d)
        t = np.arange(n) / self.fps
        w = (_smooth(t / 2.0) if start else np.ones(n)) * (1 if final else _smooth((n - 1) / self.fps - t))
        w = np.maximum(w, 1e-3).astype(np.float32)
        more = start + n - self.base - len(self.w)
        if more > 0:
            self.sum = np.concatenate([self.sum, np.zeros((more, self.sum.shape[1]), np.float32)])
            self.w = np.concatenate([self.w, np.zeros(more, np.float32)])
        a = max(0, self.frozen - start, self.base - start)
        rows = slice(start + a - self.base, start + n - self.base)
        self.sum[rows] += w[a:, None] * d[a:]
        self.w[rows] += w[a:]
        end = start + n
        self.frozen = max(self.frozen, end if final else int(end - self.GUARD * self.fps))

    def read(self, final=False):
        first = self.done
        w = self.w[first - self.base:]
        s = np.full((len(w), self.sum.shape[1]), UNKNOWN, np.float32)
        s[:, self.blank] = 0
        ok = w > 0
        s[ok] = self.sum[first - self.base:][ok] / w[ok, None]
        idx = s.argmax(1)
        spans, prev = [], self.blank                        # [class, first, last frame]
        for i, c in enumerate(idx.tolist()):
            if c != self.blank:
                if c == prev:
                    spans[-1][2] = first + i
                else:
                    spans.append([c, first + i, first + i])
            prev = c
        sure, k = "", 0
        for c, _, e in spans:
            if not final and e + 1 >= self.frozen:
                break
            sure += self._put(c, _, e)
            self.done, k = e + 1, k + 1
        state = self.last, self.after_space
        maybe = "".join(self._put(c, b, e) for c, b, e in spans[k:])
        self.last, self.after_space = state
        # frames before the next character are not needed any more
        self.done = max(self.done, min(self.frozen, spans[k][1] if k < len(spans) else self.frozen) - 1)
        cut = self.done - self.base
        if cut > 0:
            self.sum, self.w, self.base = self.sum[cut:], self.w[cut:], self.done
        return sure, maybe

    def _put(self, c, b, e):
        gap = self.last is not None and b - self.last > self.GAP * self.fps
        self.last = e
        if c == self.space:
            if self.after_space:
                return ""
            self.after_space = True
            return " "
        t = (" " if gap and not self.after_space else "") + self.chars[c]
        self.after_space = False
        return t

    def silent_for(self):
        """Seconds since the last character."""
        return 0.0 if self.last is None else (self.frozen - self.last) / self.fps
