#!/usr/bin/env python3
"""
digi_modem.py - RTTY (Baudot, FSK) and BPSK31/63/125 (varicode) modems.

Receivers take audio blocks of any length and rate and return the text
decoded so far; transmitters return 48 kHz int16 audio. numpy only, no
sound card, radio or network code.
"""
import numpy as np

# ── Baudot (ITA2, US figures as used by radio amateurs) ──────────────────────
_LTRS = "\0E\nA SIU\rDRJNFCKTZLWHYPQOBG\0MXV\0"
_FIGS = "\x003\n- '87\r$4\a,!:(5\")2#6019?&\0./;\0"
LTRS, FIGS, SPACE = 31, 27, 4
_ENC = {}
for _i in range(32):
    if _i not in (0, LTRS, FIGS):
        _ENC.setdefault(_LTRS[_i], (0, _i))
        _ENC.setdefault(_FIGS[_i], (1, _i))
_COMMON = {SPACE, 2, 8}                          # the same code in both sets


def rtty_text(s: str) -> str:
    """What can be sent in RTTY; the rest is left out."""
    s = s.upper().translate(str.maketrans("ĄĆĘŁŃÓŚŹŻ+=", "ACELNOSZZ  "))
    return "".join(c for c in s if c in _ENC and c != "\a")


class _Mixer:
    """Shift f to 0 Hz, low-pass and decimate, keeping state between blocks."""

    def __init__(self, fs, f, taps, dec):
        self.fs, self.f, self.taps, self.dec = fs, f, taps, dec
        self.ph, self.buf = 0.0, np.zeros(len(taps) - 1, np.complex128)

    def feed(self, x):
        n = len(x)
        w = 2 * np.pi * self.f / self.fs
        y = x * np.exp(-1j * (self.ph + w * np.arange(n)))
        self.ph = (self.ph + w * n) % (2 * np.pi)
        b = np.concatenate([self.buf, y])
        k = (len(b) - len(self.taps)) // self.dec + 1
        if k <= 0:
            self.buf = b
            return np.zeros(0, np.complex128)
        v = np.lib.stride_tricks.sliding_window_view(b, len(self.taps))[:k * self.dec:self.dec]
        self.buf = b[k * self.dec:]
        return v @ self.taps


def _hann(n):
    t = np.hanning(n + 2)[1:-1]
    return t / t.sum()


class RttyRx:
    """Two tone filters, automatic threshold on each tone (one of them may
    fade), then the best chain of start-data-stop frames over a few characters
    is searched instead of deciding bit by bit."""

    MIN_FRAME = 7.3             # bits from one start bit to the next

    def __init__(self, fs, mark=2125.0, space=2295.0, baud=45.45, afc=True, squelch=0.53):
        self.fs, self.baud, self.squelch, self.afc = int(fs), baud, squelch, afc
        self.dec = max(1, int(fs / (baud * 22)))
        self.fe = fs / self.dec
        self.bit = self.fe / baud
        self.usos = True
        self.set_tones(mark, space)

    def set_tones(self, mark, space):
        self.mark, self.space = float(mark), float(space)
        n = int(self.fs / self.baud * 1.25)
        self.m = _Mixer(self.fs, self.mark, _hann(n), self.dec)
        self.s = _Mixer(self.fs, self.space, _hann(n), self.dec)
        self.lvl = None
        self.v = np.zeros(0)            # soft bit stream, +1 mark, -1 space
        self.q0 = 0                     # samples of v already searched
        self.hold = 0                   # no new frame may start before this
        self.figs, self.quality = False, 0.0
        self._prev = None
        self._spec, self._sbuf = None, np.zeros(0)
        self.drift = 0.0

    # tone envelopes -> soft bits
    def _soft(self, a, b):
        """Optimal ATC for selective fading (Chen, W7AY): each tone has its
        own signal and noise level, followed with a fast attack."""
        out = np.empty(len(a))
        if self.lvl is None:
            m = (float(np.mean(a)) + 1e-9, float(np.mean(b)) + 1e-9)
            self.lvl = [m[0], m[1], m[0] * .5, m[1] * .5]
        am, as_, nm, ns = self.lvl
        up, dn = 1 - np.exp(-1 / (self.bit * 0.35)), 1 - np.exp(-1 / (self.bit * 14))
        nu, nd = 1 - np.exp(-1 / (self.bit * 40)), 1 - np.exp(-1 / (self.bit * 1.0))
        for i, (x, y) in enumerate(zip(a.tolist(), b.tolist())):
            am += (x - am) * (up if x > am else dn)
            as_ += (y - as_) * (up if y > as_ else dn)
            nm += (x - nm) * (nd if x < nm else nu)
            ns += (y - ns) * (nd if y < ns else nu)
            n = min(nm, ns)
            ma, sa = max(am - n, 1e-12), max(as_ - n, 1e-12)
            mc, sc = min(max(x - n, 0.0), ma), min(max(y - n, 0.0), sa)
            v = mc * ma - sc * sa - 0.5 * (ma * ma - sa * sa)
            out[i] = v / (0.5 * (ma * ma + sa * sa))
        self.lvl = [am, as_, nm, ns]
        return out

    def feed(self, x):
        x = np.asarray(x, np.float64)
        a, b = np.abs(self.m.feed(x)), np.abs(self.s.feed(x))
        if self.afc:
            self._track(x)
        if len(a) == 0:
            return ""
        self.v = np.concatenate([self.v, self._soft(a, b)])
        return self._frames()

    def _frames(self):
        """Best chain of frames: best[t] = max(best[t-1], best[t-frame] + score)."""
        bit, L = self.bit, int(round(self.bit * self.MIN_FRAME))
        need = int(bit * 7) + 2
        look = int(bit * 8 * 4)                       # decide 4 characters late
        n = len(self.v) - need
        if n < look + L:
            return ""
        c = np.concatenate([[0.0], np.cumsum(self.v)])
        half = max(1, int(bit * 0.22))
        t = np.arange(n)

        def bitval(k):
            m = (t + (k + 0.5) * bit).astype(int)
            return (c[np.minimum(m + half + 1, len(c) - 1)] - c[np.maximum(m - half, 0)]) / (2 * half + 1)
        B = np.stack([bitval(k) for k in range(7)])
        data = B[1:6]
        soft = (-B[0] + B[6] + np.abs(data).sum(0)) / 7
        gain = soft - 0.18
        gain[:self.hold] = -9.0
        g = gain.tolist()
        best, take = [0.0] * n, [False] * n
        for i in range(n):
            stay = best[i - 1] if i else 0.0
            new = g[i] + (best[i - L] if i >= L else 0.0)
            if new > stay:
                best[i], take[i] = new, True
            else:
                best[i] = stay
        i, picks = n - 1, []
        while i >= 0:
            if take[i]:
                picks.append(i)
                i -= L
            else:
                i -= 1
        out, end = [], n - look
        last = 0
        for p in reversed(picks):
            if p >= end:
                break
            last = p + L
            out.append(self._char(sum(1 << k for k in range(5) if data[k, p] > 0), float(soft[p])))
        cut = max(last - 2, end, 0) if last > end else end
        self.hold = max(0, last - cut)
        self.v = self.v[cut:]
        return "".join(out)

    def _char(self, code, q):
        self.quality += (q - self.quality) * 0.12
        # Two clean characters in a row open the squelch at once, and the
        # first of them is not lost: short calls must be complete.
        prev, self._prev = self._prev, (code, q)
        if self.quality < self.squelch:
            if prev is None or (q + prev[1]) / 2 < self.squelch + 0.2:
                self.figs = False
                return ""
            self.quality = self.squelch + 0.05
            return self._print(prev[0]) + self._print(code)
        return self._print(code)

    def _print(self, code):
        if code == LTRS:
            self.figs = False
            return ""
        if code == FIGS:
            self.figs = True
            return ""
        ch = (_FIGS if self.figs else _LTRS)[code]
        if code == SPACE and self.usos:
            self.figs = False
        return "" if ch in "\0\a" else ch

    def _track(self, x):
        """AFC: both tones move together, so the pair is searched for in the
        averaged spectrum. Slow and limited - it must not run to a neighbour."""
        self._sbuf = np.concatenate([self._sbuf, x])
        n = 1 << int(np.ceil(np.log2(self.fs / 6)))
        w = np.hanning(n)
        while len(self._sbuf) >= n:
            p = np.abs(np.fft.rfft(self._sbuf[:n] * w)) ** 2
            self._sbuf = self._sbuf[n // 2:]
            self._spec = p if self._spec is None else self._spec + (p - self._spec) * 0.08
            if self.quality < self.squelch + 0.1:
                continue
            df = self.fs / n
            off = np.arange(-20, 21)
            step = 1.0                                   # Hz
            f = np.arange(len(self._spec)) * df
            k = [np.sqrt(np.interp(t + off * step, f, self._spec)) for t in (self.mark, self.space)]
            s = np.convolve(k[0] / (k[0].max() + 1e-12) + k[1] / (k[1].max() + 1e-12), np.ones(9) / 9, "same")[6:-6]
            j = off[6:-6][int(np.argmax(s))] * step
            self.drift += (j - self.drift) * 0.05
            if abs(self.drift) > 1.5:
                d = float(np.clip(self.drift, -1.0, 1.0))
                self.mark += d; self.space += d; self.drift -= d
                self.m.f, self.s.f = self.mark, self.space


def rtty_codes(text: str, state: int | None = None) -> list:
    """Baudot codes with the shifts needed (also again after a space, for
    receivers that go back to letters there)."""
    out = [] if state is not None else [LTRS, LTRS]
    figs = state or 0
    for ch in rtty_text(text):
        f, code = _ENC[ch]
        if code in _COMMON:
            out.append(code)
            if code == SPACE and figs:
                figs = -1                  # some receivers are in letters now
            continue
        if f != figs:
            out.append(FIGS if f else LTRS)
            figs = f
        out.append(code)
    return out


class RttyTx:
    """Continuous-phase AFSK, 48 kHz. Text may be added while transmitting;
    idle = LTRS characters, so the other side stays in sync."""

    def __init__(self, mark, space, baud=45.45, amp=0.12, stop=1.5, fs=48000):
        self.mark, self.space, self.baud, self.amp, self.stop, self.fs = mark, space, baud, amp, stop, fs
        self.ph, self.frac = 0.0, 0.0
        self.f = mark

    def bits(self, seq):
        """seq = [(is_mark, bits)] -> int16 samples, frequency edges smoothed."""
        parts = []
        for m, length in seq:
            self.frac += length * self.fs / self.baud
            n = int(self.frac)
            self.frac -= n
            f = np.full(n, float(self.mark if m else self.space))
            r = min(n, int(self.fs * 0.002))
            f[:r] = self.f + (f[0] - self.f) * (0.5 - 0.5 * np.cos(np.pi * np.arange(r) / r))
            self.f = float(self.mark if m else self.space)
            parts.append(f)
        f = np.concatenate(parts) if parts else np.zeros(0)
        ph = self.ph + 2 * np.pi * np.cumsum(f) / self.fs
        if len(ph):
            self.ph = float(ph[-1] % (2 * np.pi))
        return (np.sin(ph) * 32767 * self.amp).astype(np.int16)

    def char(self, code):
        return self.bits([(False, 1)] + [(bool(code >> k & 1), 1) for k in range(5)] + [(True, self.stop)])

    def idle(self):
        return self.char(LTRS)


# ── PSK31 family ─────────────────────────────────────────────────────────────
_VARICODE = (
    "1010101011 1011011011 1011101101 1101110111 1011101011 1101011111 1011101111 1011111101 1011111111 11101111 "
    "11101 1101101111 1011011101 11111 1101110101 1110101011 1011110111 1011110101 1110101101 1110101111 1101011011 "
    "1101101011 1101101101 1101010111 1101111011 1101111101 1110110111 1101010101 1101011101 1110111011 1011111011 "
    "1101111111 1 111111111 101011111 111110101 111011011 1011010101 1010111011 101111111 11111011 11110111 101101111 "
    "111011111 1110101 110101 1010111 110101111 10110111 10111101 11101101 11111111 101110111 101011011 101101011 "
    "110101101 110101011 110110111 11110101 110111101 111101101 1010101 111010111 1010101111 1010111101 1111101 "
    "11101011 10101101 10110101 1110111 11011011 11111101 101010101 1111111 111111101 101111101 11010111 10111011 "
    "11011101 10101011 11010101 111011101 10101111 1101111 1101101 101010111 110110101 101011101 101110101 101111011 "
    "1010101101 111110111 111101111 111111011 1010111111 101101101 1011011111 1011 1011111 101111 101101 11 111101 "
    "1011011 101011 1101 111101011 10111111 11011 111011 1111 111 111111 110111111 10101 10111 101 110111 1111011 "
    "1101011 11011111 1011101 111010101 1010110111 110111011 1010110101 1011010111 1110110101").split()
_VDEC = {c: chr(i) for i, c in enumerate(_VARICODE)}


class PskRx:
    """BPSK, differential detection; symbol clock from the envelope, which dips
    at every phase reversal."""

    OS = 16                                     # samples per symbol after decimation

    def __init__(self, fs, f=1500.0, baud=31.25, afc=True, squelch=0.5):
        self.fs, self.baud, self.afc, self.squelch = int(fs), baud, afc, squelch
        self.set_freq(f)

    def set_freq(self, f):
        self.f0 = self.f = float(f)
        # The symbol-to-symbol phase is ambiguous beyond baud/4, so a signal
        # further away is looked for in a wider band around f0 (see _seek).
        self.wide = _Mixer(self.fs, self.f0, _hann(int(self.fs / self.baud / 3)), max(1, int(self.fs / (self.baud * self.OS))))
        self.far, self.fresh, self.cand, self.stay = np.zeros(0, complex), 0, None, 0
        dec = self.fs / (self.baud * self.OS)
        self.dec = max(1, int(dec))
        n = int(self.fs / self.baud * 1.6)
        self.mix = _Mixer(self.fs, self.f, _hann(n), self.dec)
        self.sps = self.fs / self.dec / self.baud      # may be fractional
        self.z = np.zeros(0, complex)
        self.t = 0.0                                   # next symbol position in z
        self.env = np.zeros(self.OS)
        self.prev = 0j
        self.bits, self.quality, self.q2 = "", 0.0, 0j

    def _seek(self, x):
        """Coarse AFC, up to one baud from f0: squaring removes the keying and
        leaves a line at twice the carrier. Two estimates in a row must agree.
        A station already tuned in is never left for a stronger neighbour."""
        z = self.wide.feed(x)
        self.far = np.concatenate([self.far, z])[-int(64 * self.sps):]
        self.fresh += len(z)
        if self.fresh < 16 * self.sps or len(self.far) < 48 * self.sps:
            return
        self.fresh = 0
        if abs(self.f - self.f0) > self.baud:
            return
        n, fe = len(self.far), self.fs / self.dec
        fr = np.fft.fftfreq(n, 1 / fe)
        s = np.fft.fft(self.far)
        e = np.abs(np.fft.fft(self.far * np.hanning(n))) ** 2

        def centred(c, fr=fr):
            """Is there a signal with its middle at c: alike on both sides?"""
            d = (fr - c + self.f0) / self.baud
            lo, up = e[(d > -.75) & (d < -.25)].sum(), e[(d > .25) & (d < .75)].sum()
            return min(lo, up) > 0.25 * max(lo, up) and lo + up > 0.3 * e[np.abs(d) <= .25].sum()
        s[np.abs(fr) > 2 * self.baud] = 0
        fr = np.fft.fftfreq(4 * n, 1 / fe)
        p = np.abs(np.fft.fft(np.fft.ifft(s) ** 2 * np.hanning(n), 4 * n)) ** 2
        p[np.abs(fr) > 2 * self.baud] = 0
        i = int(np.argmax(p))
        c, last = self.f0 + fr[i] / 2, self.cand
        # a station tuned in: also through its closing carrier and 5 s (PSK31) more
        self.stay -= 1
        if centred(self.f):
            if self.quality > self.squelch:
                self.stay = 10
            self.cand = None
            return
        clear = p[i] > 25 * np.mean(p[np.abs(fr) <= 2 * self.baud]) and centred(c) and self.stay <= 0
        self.cand = c if clear else None
        if clear and last is not None and abs(c - last) < self.baud / 16 and abs(c - self.f) > self.baud / 6:
            self.f, self.q2, self.quality, self.bits, self.cand = c, 0j, 0.0, "", None

    def feed(self, x):
        x = np.asarray(x, np.float64)
        if self.afc:
            self._seek(x)
        self.mix.f = self.f
        self.z = np.concatenate([self.z, self.mix.feed(x)])
        out = []
        while self.t + self.sps * 1.5 < len(self.z):
            # power profile over one symbol: maximum in the middle
            idx = self.t + (np.arange(self.OS) - self.OS / 2) * self.sps / self.OS
            i0 = np.clip(idx.astype(int), 0, len(self.z) - 2)
            seg = self.z[i0] + (self.z[i0 + 1] - self.z[i0]) * np.clip(idx - i0, 0, 1)
            p = np.abs(seg) ** 2
            self.env += (p / (p.sum() + 1e-20) - self.env) * 0.06
            ang = np.angle(np.sum(self.env * np.exp(2j * np.pi * (np.arange(self.OS) - self.OS / 2) / self.OS)))
            z = seg[self.OS // 2]
            d = z * np.conj(self.prev)
            self.prev = z
            m = abs(d) + 1e-20
            self.t += self.sps * (1 + np.clip(ang / (2 * np.pi), -0.25, 0.25) * 0.12)
            # Squaring removes the 180-degree keying: the length of the average
            # says how clean the signal is, its angle how far off frequency.
            self.q2 += ((d / m) ** 2 - self.q2) * 0.05
            self.quality = abs(self.q2)
            turn = np.angle(self.q2) / 2                 # radians per symbol
            if self.afc and self.quality > self.squelch:
                hz = turn * self.baud / (2 * np.pi) * 0.05
                if abs(self.f + hz - self.f0) < 2 * self.baud:
                    self.f += hz
                    self.mix.f = self.f
            out.append(self._bit((d * np.exp(-1j * turn)).real > 0))
        cut = max(0, int(self.t - self.sps * 2))
        self.z, self.t = self.z[cut:], self.t - cut
        return "".join(out)

    def _bit(self, one):
        self.bits = (self.bits + ("1" if one else "0"))[-14:]
        if not self.bits.endswith("00"):
            return ""
        code, self.bits = self.bits[:-2].lstrip("0"), ""
        if not code or self.quality < self.squelch:
            return ""
        ch = _VDEC.get(code, "")
        return ch if ch in "\n\r" or " " <= ch < "\x7f" else ""


class PskTx:
    """BPSK with cosine-shaped reversals, 48 kHz."""

    def __init__(self, f, baud=31.25, amp=0.12, fs=48000):
        self.f, self.amp, self.fs = f, amp, fs
        self.n = int(round(fs / baud))
        self.ph, self.sign, self.on = 0.0, 1.0, False

    def bits(self, bits):
        """'0' = phase reversal, '1' = steady carrier. The change is centred on
        the symbol border; each call ends with a full amplitude."""
        t = np.arange(self.n) / self.n
        turn = np.cos(np.pi * t)
        parts = []
        for b in bits:
            if not self.on:                    # fade-in of the first symbol
                env = np.sin(np.pi / 2 * t)
                self.on = True
            else:
                env = turn if b == "0" else np.ones(self.n)
            parts.append(self.sign * env)
            if b == "0" and env is turn:
                self.sign = -self.sign
        env = np.concatenate(parts) if parts else np.zeros(0)
        ph = self.ph + 2 * np.pi * self.f / self.fs * np.arange(1, len(env) + 1)
        if len(ph):
            self.ph = float(ph[-1] % (2 * np.pi))
        return (np.sin(ph) * env * 32767 * self.amp).astype(np.int16)

    def char(self, ch):
        return self.bits(_VARICODE[ord(ch)] + "00") if ord(ch) < 128 else self.bits("")

    def idle(self):
        return self.bits("00")

    def tail(self):
        """Steady carrier, then a fade-out."""
        s = self.bits("1" * 24).astype(np.float64)
        s[-self.n:] *= np.cos(np.pi / 2 * np.arange(self.n) / self.n)
        self.on = False
        return s.astype(np.int16)


def psk_text(s: str) -> str:
    s = s.translate(str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ", "acelnoszzACELNOSZZ"))
    return "".join(c for c in s if c in "\n\r" or " " <= c < "\x7f")


def snap(x, fs, f, kind, baud=31.25, shift=170.0, reach=40.0):
    """Nearest signal to a click at f: centre of a PSK signal, or centre
    between the two tones of an RTTY signal - a click on one of the tones
    counts too. Returns f when nothing is there."""
    n = min(len(x), int(fs * 1.5))
    if n < fs * 0.5:
        return f
    p = np.abs(np.fft.rfft(np.asarray(x[-n:], np.float64) * np.hanning(n))) ** 2
    df = fs / n
    k = max(3, int((baud if kind == "psk" else 30) / df)) | 1
    p = np.convolve(p, np.hanning(k + 2)[1:-1], "same")
    side = 0 if kind == "psk" else shift / 2
    cand = np.arange(max(f - side - reach, 100 + side), f + side + reach, 1.0)
    ax = np.arange(len(p)) * df
    if kind == "psk":
        s = np.interp(cand, ax, p)
    else:
        s = np.sqrt(np.interp(cand - shift / 2, ax, p) * np.interp(cand + shift / 2, ax, p))
    floor = np.median(np.interp(np.arange(max(f - 400, 100), f + 400, 5.0), ax, p))
    near = np.abs(cand - f) <= reach
    i = int(np.argmax(s * np.where(near, 4.0, 1.0)))     # the middle was meant, unless a tone fits much better
    if s[i] <= 6 * floor:
        return float(f)
    return _psk_centre(x[-n:], fs, cand[i], baud) if kind == "psk" else float(cand[i])


def _psk_centre(x, fs, f, baud):
    """An idling PSK station sends two equal lines, baud/2 on each side of the
    centre, and the power alone points at one of them. Squaring the signal
    removes the keying and leaves a line at twice the carrier."""
    n = len(x)
    z = np.fft.fft(np.asarray(x, np.float64) * np.exp(-2j * np.pi * f * np.arange(n) / fs))
    fr = np.fft.fftfreq(n, 1 / fs)
    z[np.abs(fr) > 1.4 * baud] = 0
    p = np.abs(np.fft.fft(np.fft.ifft(z) ** 2 * np.hanning(n)))
    p[np.abs(fr) > 1.5 * baud] = 0
    return float(f + fr[int(np.argmax(p))] / 2)
