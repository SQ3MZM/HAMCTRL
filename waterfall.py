"""
Generates a single waterfall column from a short chunk of RX audio. A
lightweight, fast function meant to be streamed to the UI frequently
(e.g. every 0.5-1s) — NOT for FT8 sync (that's what
sync.compute_magnitude_spectrogram is for, which has higher resolution
and is more computationally expensive).
"""
import numpy as np

SAMPLE_RATE = 12000
F_MIN = 100
F_MAX = 3000
N_BINS = 200  # number of frequency bins per waterfall column (~14Hz/bin resolution)

# TIME smoothing of the column itself (per-bin), separate from the
# levels (Leveler below). EACH column is an independent, short FFT window
# (0.3-0.8s of audio) — without smoothing, adjacent time columns have high
# variance (a different noise slice each time), giving a jagged,
# "staircase" look instead of the smooth vertical streaks seen in real
# WSJT-X (which uses a much denser stream and/or longer analysis windows).
# EMA in the POWER domain (before converting to dB) is mathematically more
# correct than averaging the dB values themselves.
_ema_power_column = None
_SMOOTH_ALPHA = 0.35  # larger = less smoothing (faster reaction to changes)


def smooth_column_power(power_column):
    """
    Smooths the power column (BEFORE converting to dB) over time, per-bin
    EMA. Called once per new column in the backend loop, between
    compute_waterfall_column (which computes the RAW column) and the
    conversion to dB. Resets automatically if the size (n_bins) changes.
    """
    global _ema_power_column
    if _ema_power_column is None or len(_ema_power_column) != len(power_column):
        _ema_power_column = power_column.copy()
    else:
        _ema_power_column += _SMOOTH_ALPHA * (power_column - _ema_power_column)
    return _ema_power_column.copy()


def compute_waterfall_column(audio_chunk, n_bins=N_BINS, f_min=F_MIN, f_max=F_MAX,
                              sample_rate=SAMPLE_RATE, smooth=True):
    """
    audio_chunk: numpy float array (mono, sample_rate Hz), any length
        >= a few dozen ms (typically a 0.3-0.8s chunk from the RX buffer).
    smooth: if True (default), applies per-bin EMA time smoothing (see
        smooth_column_power) before converting to dB — eliminates the
        jagged, "staircase" look caused by high variance between
        consecutive, independent short FFT windows.
    Returns: a numpy array of length n_bins, values in dB (normalized to a
        sensible display range, NOT for FT8 decoding).
    """
    if len(audio_chunk) < 64:
        return np.zeros(n_bins, dtype=np.float32)

    window = np.hanning(len(audio_chunk))
    spec = np.fft.rfft(audio_chunk * window)
    power = np.abs(spec) ** 2
    freqs = np.fft.rfftfreq(len(audio_chunk), d=1.0 / sample_rate)

    # Bin into n_bins evenly spaced bins between f_min and f_max
    bin_edges = np.linspace(f_min, f_max, n_bins + 1)
    out = np.zeros(n_bins, dtype=np.float64)
    bin_idx = np.digitize(freqs, bin_edges) - 1
    for i in range(n_bins):
        mask = bin_idx == i
        if np.any(mask):
            out[i] = np.mean(power[mask])

    if smooth:
        out = smooth_column_power(out)

    db = 10 * np.log10(out + 1e-12)
    return db.astype(np.float32)


class Leveler:
    """
    Turns columns in dB into 0-255 for the page, with no settings: the level
    is counted from the noise at that very frequency, so the background is
    even from edge to edge and a given strength always has the same colour.
    0 = 4 dB under the noise, 255 = 34 dB over it (the palette in
    wsjtx_scope.js is drawn for this scale).

    Noise at a frequency = its quiet moments in the last 30 s, compared with
    the neighbours (a station calling all the time is not noise), never lower
    than the neighbours and at most `edge` dB higher (slopes of the filter).
    """
    LO, HI = -4.0, 34.0

    def __init__(self, bin_hz, col_s, edge=8.0):
        self.w = max(3, round(145 / bin_hz))        # neighbours: +-145 Hz
        self.keep = round(30 / col_s)
        self.mute_max = round(2 / col_s)
        self.edge = edge
        self.reset()

    def reset(self):
        self.hist, self.noise, self.level, self.muted = [], None, None, 0

    @staticmethod
    def _mean(x, n):
        return np.convolve(np.pad(x, n // 2, mode="edge"), np.ones(n) / n, "valid")

    def column(self, db, tx=False):
        """tx: our own transmission - a black line, nothing is learned."""
        n = len(db)
        if tx:
            return np.zeros(n, np.uint8)
        if self.hist and len(self.hist[0]) != n:
            self.reset()
        m = float(np.median(db))
        if self.level is not None and m < self.level - 15:
            # A moment of silence (the receiver after a transmission) says
            # nothing about the noise; when it lasts, the noise is lower now.
            self.muted += 1
            if self.muted <= self.mute_max:
                return np.zeros(n, np.uint8)
            self.reset()
        self.muted = 0
        self.level = m if self.level is None else self.level + 0.05 * (m - self.level)
        self.hist.append(np.asarray(db, np.float32))
        del self.hist[:-self.keep]
        quiet = np.percentile(np.array(self.hist), 12, axis=0)
        near = np.percentile(np.lib.stride_tricks.sliding_window_view(
            np.pad(quiet, self.w, mode="edge"), 2 * self.w + 1), 40, axis=1)
        near = self._mean(near, 7)
        noise = self._mean(np.clip(quiet, near, near + self.edge), 3)
        self.noise = noise if self.noise is None else self.noise + 0.15 * (noise - self.noise)
        over = db - self.noise
        # Between the periods the receiver's AGC lifts everything at once
        over = over - max(0.0, float(np.percentile(over, 20)) - 3)
        return (np.clip((over - self.LO) / (self.HI - self.LO), 0, 1) * 255).astype(np.uint8)
