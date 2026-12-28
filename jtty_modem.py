#!/usr/bin/env python3
"""
jtty_modem.py - JTTY, the untimed keyboard mode of WSJT-X 3.2 and later.

Written from the protocol description and reference code published by the
WSJT-X project (lib/jtty, GPL-3.0). A message is 1-16 frames of 1.888 s:
13 synchronizing symbols and 46 data symbols, 4-GFSK at 31.25 baud, tones
31.25 Hz apart. A frame carries 34 bits (a callsign with a phrase, an
exchange, or 5 characters), protected by a CRC-12 and a tail-biting
convolutional code. numpy only, no sound card, radio or network code.
"""
import functools
import re

import numpy as np

BAUD, SPACING = 31.25, 31.25
SYNC = (0, 2, 2, 3, 0, 0, 3, 2, 1, 3, 1, 2, 0)
NSYM, FRAME_S = 59, 59 / 31.25
MAX_FRAMES, MAX_CHARS = 16, 80
ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ +-./?!\"#$%,&*()_'=[]{}<>|:;"
_B36 = ALPHABET[:36]

# ── Error correction ─────────────────────────────────────────────────────────
_G0, _G1, _POLY = 0o1167, 0o1545, 0x80F
_REG = np.arange(1024)
_par = np.array([bin(i).count("1") & 1 for i in range(1024)])
_TONE = np.array([0, 1, 3, 2])[2 * _par[_REG & _G0] + _par[_REG & _G1]]   # tone sent for a register


def _crc12(bits):
    r = 0
    for b in bits:
        r ^= b << 11
        r = ((r << 1) ^ _POLY if r & 0x800 else r << 1) & 0xFFF
    return r


def frame_tones(word: int) -> list:
    """34-bit word -> 59 tones."""
    b = [word >> (33 - i) & 1 for i in range(34)]
    c = _crc12(b)
    b += [c >> (11 - i) & 1 for i in range(12)]
    st, out = 0, list(SYNC)
    for x in b[-9:]:
        st = (st << 1 | x) & 511
    for x in b:
        reg = st << 1 | x
        out.append(int(_TONE[reg]))
        st = reg & 511
    return out


_S = np.arange(512)
_T0, _T1 = _TONE[_S], _TONE[_S | 512]            # tone on the way into state s from its two predecessors
_P0, _P1 = _S >> 1, _S >> 1 | 256


def fec_decode(m, lists=4):
    """m[46, 4] = how well each tone fits each symbol -> 34-bit word or None.
    Two rounds of the circular trellis; the best closed paths are tried until
    the CRC and the reserved zero bit agree."""
    pm, back = np.zeros(512, np.float32), np.empty((46, 512), bool)
    m = m.astype(np.float32)
    for _ in range(2):
        for t in range(46):
            a, b = pm[_P0] + m[t][_T0], pm[_P1] + m[t][_T1]
            back[t] = b >= a
            pm = np.maximum(a, b)
    s, bits = _S.copy(), np.empty((46, 512), np.uint8)
    for t in range(45, -1, -1):
        bits[t] = s & 1
        s = np.where(back[t][s], _P1[s], _P0[s])
    ok = np.flatnonzero(s == _S)
    for i in ok[np.argsort(-pm[ok])][:lists]:
        b = bits[:, i].tolist()
        if not any(b[:34]):
            return None
        if b[32] == 0 and _crc12(b) == 0:
            return int("".join(map(str, b[:34])), 2)
    return None


# ── Callsigns (the 28-bit field shared with FT8) ─────────────────────────────
_A = (" " + _B36, _B36, _B36[:10]) + (" " + _B36[10:],) * 3
_CALL0 = 2063592 + 4194304


def pack_call(call: str):
    """28-bit number of an ordinary callsign, or None."""
    c = call
    if c.startswith("3DA0"):
        c = "3D0" + c[4:]
    elif re.match(r"3X[A-Z]", c):
        c = "Q" + c[2:]
    if len(c) > 1 and not (len(c) > 2 and c[2].isdigit()) and c[1].isdigit():
        c = " " + c
    c = c.ljust(6)
    if len(c) != 6 or any(x not in a for x, a in zip(c, _A)):
        return None
    n = 0
    for x, a in zip(c, _A):
        n = n * len(a) + a.index(x)
    n += _CALL0
    return n if unpack_call(n) == call and not call.startswith("Q") else None


def unpack_call(n: int):
    n -= _CALL0
    if not 0 <= n < 37 * 36 * 10 * 27 ** 3:
        return None
    c = ""
    for a in reversed(_A):
        n, k = divmod(n, len(a))
        c = a[k] + c
    c = c.strip()
    if c.startswith("3D0") and c[3:].strip():
        c = "3DA0" + c[3:]
    elif re.match(r"Q[A-Z]", c):
        c = "3X" + c[1:]
    ok = re.fullmatch(r"(?:[A-Z]{1,2}|[A-Z]\d|\d[A-Z]|3DA)\d[A-Z]{1,3}|3X[A-Z]\d[A-Z]{1,3}", c)
    return c if ok else None


# ── Message atoms: one frame each ────────────────────────────────────────────
_CALLS = {(0, 0): "CQ {} CQ", (1, 0): "{}", (2, 0): "TU {} CQ", (3, 0): "{} TU", (0, 1): "{} AGN?", (1, 1): "TU NOW {}"}
_PHRASES = ("AGN?", "CALL?", "AGN CALL", "NR?", "AGN NR", "EXCH?", "STATE?", "SECTION?", "ZONE?", "GRID?", "RPRT?",
            "QSL TU", "TU", "QRZ?", "QSO B4", "WAIT", "NIL?", "OK?")
_SECTIONS = ("AB AK AL AR AZ BC CO CT DE EB EMA ENY EPA EWA GA GH IA ID IL IN KS KY LA LAX NS MB MDC ME MI MN "
             "MO MS MT NC ND NE NFL NH NL NLI NM NNJ NNY TER NTX NV OH OK ONE ONN ONS OR ORG PAC PR QC RI SB SC SCV "
             "SD SDG SF SFL SJV SK SNJ STX SV TN UT VA VI VT WCF WI WMA WNY WPA WTX WV WWA WY DX PE NB").split()
_NUM = {0: (0, 131071, 3), 1: (1, 40, 2), 2: (1, 90, 2), 3: (0, 131071, 1), 4: (0, 131071, 1), 5: (0, 131071, 2),
        6: (0, 9999, 4), 7: (0, 131071, 1)}                 # kind -> lowest, highest, digits at least


def _token(length, v):
    n = 3 if length else 2
    if not (36 ** 2 if length else 0) <= v < 36 ** n:
        return None
    return "".join(_B36[v // 36 ** k % 36] for k in range(n - 1, -1, -1))


def _word(body, family):                                    # 27 + 3 + 2 bits
    return (body << 3 | family) << 2 | 2


def decode_word(word: int):
    """34-bit word -> (text, is it plain characters, end of message) or None
    when the word breaks the message grammar."""
    end, w = bool(word & 1), word >> 2
    if word & 2 or not w:
        return None
    i2 = w & 3
    if i2 < 2:
        form, call = _CALLS.get((w >> 2 & 3, i2)), unpack_call(w >> 4)
        return (form.format(call), False, end) if form and call else None
    if i2 == 3:
        return "".join(ALPHABET[w >> k & 63] for k in (26, 20, 14, 8, 2)), True, end
    s = _struct(w >> 5, w >> 2 & 7)
    return (s, False, end) if s else None


def _struct(b, family):
    rst = "599 " if b >> 26 else ""
    if family == 0:                                         # number
        lo, hi, digits = _NUM.get(b >> 22 & 15, (1, 0, 0))
        v = b >> 5 & 0x1FFFF
        return f"{rst}{v:0{digits}d}" if lo <= v <= hi and not b & 31 else None
    if family == 1:                                         # state, province, prefix...
        tok = _token(b >> 21 & 1, b >> 5 & 0xFFFF)
        return rst + tok if tok and (b >> 22 & 15) < 5 and not b & 31 else None
    if family == 2:
        if b >> 24 == 0:                                    # zone + place
            z, tok = b >> 18 & 63, _token(b >> 17 & 1, b >> 1 & 0xFFFF)
            return f"599 {z:02d} {tok}" if 1 <= z <= 40 and tok and not b & 1 else None
        if b >> 24 == 1:                                    # field day class + section
            n, c, s = b >> 18 & 63, b >> 15 & 7, b >> 8 & 127
            return f"{n}{'ABCDEF'[c]} {_SECTIONS[s - 1]}" if 1 <= n <= 32 and c < 6 and 1 <= s <= 86 and not b & 255 else None
        return None
    if family == 3:                                         # serial number + time
        v = b >> 1 & 0x7FF
        return f"{rst}{b >> 12 & 0x3FFF:03d} {v // 60:02d}{v % 60:02d}" if v < 1440 and not b & 1 else None
    if family == 4:
        sub, d = b >> 23, b & 0x7FFFFF
        if sub == 0:
            return _PHRASES[d >> 16] if d >> 16 < len(_PHRASES) and not d & 0xFFFF else None
        if sub == 1:
            g = d >> 7 & 0x7FFF
            if g < 32400 and not d & 127:
                return ("599 " if d >> 22 else "") + chr(65 + g // 1800) + chr(65 + g // 100 % 18) + f"{g % 100:02d}"
    return None


def _candidates(s: str):
    """Words whose text is exactly the beginning of s, up to a space."""
    tok = s.split(" ")[:3]
    for (n2, i2), form in _CALLS.items():
        k = form.split(" ").index("{}")
        call = tok[k] if len(tok) > k else ""
        n = pack_call(call) if 3 <= len(call) <= 7 else None
        if n is not None:
            yield (n << 2 | n2) << 2 | i2
    for i, p in enumerate(_PHRASES):
        if s.startswith(p):
            yield _word(i << 16, 4)
    for role in (0, 1):
        if role and (tok[0] != "599" or len(tok) < 2):
            break
        t = tok[role]
        if re.fullmatch(r"\d{1,6}", t) and int(t) < 131072:
            for kind in (7, 0) if role else (7,):           # 0 = serial number, "014"
                yield _word(role << 26 | kind << 22 | int(t) << 5, 0)
        if re.fullmatch(r"[A-R]{2}\d\d", t):
            yield _word(1 << 23 | role << 22 | (((ord(t[0]) - 65) * 18 + ord(t[1]) - 65) * 100 + int(t[2:])) << 7, 4)
        if role and re.fullmatch(r"(?=.*[A-Z])[0-9A-Z]{2,3}", t):
            yield _word(1 << 26 | 3 << 22 | (len(t) - 2) << 21 | int(t, 36) << 5, 1)
    m = re.match(r"(\d{1,2})([A-F]) ([A-Z]{2,3})(?: |$)", s)
    if m and m[3] in _SECTIONS and 1 <= int(m[1]) <= 32:
        yield _word(1 << 24 | int(m[1]) << 18 | "ABCDEF".index(m[2]) << 15 | (_SECTIONS.index(m[3]) + 1) << 8, 2)


def text(s: str) -> str:
    """What can be sent in JTTY: capitals, single spaces; the rest is left out."""
    s = s.upper().translate(str.maketrans("ĄĆĘŁŃÓŚŹŻ", "ACELNOSZZ"))
    lines = [" ".join("".join(c if c in ALPHABET else " " if c.isspace() else "" for c in ln).split()) for ln in s.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def _pack(s: str):
    """Fewest frames that give exactly this text: [(word, characters)]."""
    n = len(s)
    best = [None] * n + [(0, 0, 0)]                          # frames left, word, next position
    for i in range(n - 1, -1, -1):
        j, w = min(n, i + 5), 0
        for c in s[i:j].ljust(5):
            w = w << 6 | ALPHABET.index(c)
        best[i] = (best[j][0] + 1, w << 2 | 3, j)
        if i and s[i - 1] != " ":
            continue
        for w in _candidates(s[i:]):
            t = (decode_word(w << 2) or ("",))[0]
            e = i + len(t)
            if t and s.startswith(t, i) and (e == n or s[e] == " "):
                j = min(n, e + 1)                            # the space comes free
                if best[j][0] + 1 < best[i][0] or best[j][0] + 1 == best[i][0] and (best[i][1] & 3 == 3 or j > best[i][2]):
                    best[i] = (best[j][0] + 1, w, j)
    out, i = [], 0
    while i < n:
        _, w, j = best[i]
        out.append((w, s[i:j]))
        i = j
    return out


def pack(s: str) -> list:
    """Text -> messages, each a list of (34-bit word, characters). Every line
    is a message of its own; a long one is divided between words."""
    out = []
    for ln in text(s).split("\n"):
        while ln:
            cut = len(ln)
            if cut > MAX_CHARS:
                cut = ln.rfind(" ", 1, MAX_CHARS + 1)
                cut = cut if cut > 0 else MAX_CHARS
            part, ln = ln[:cut].strip(), ln[cut:].strip()
            fr = _pack(part)
            out.append([(w << 2 | (k == len(fr) - 1), t) for k, (w, t) in enumerate(fr)])
    return out


# ── Transmitter ──────────────────────────────────────────────────────────────
@functools.lru_cache(4)
def _pulse(n, bt=2.0):
    """Frequency pulse of one symbol, three symbols long."""
    t = np.arange(3 * n) / n - 1.5
    k = np.pi * bt * np.sqrt(2 / np.log(2))
    x = np.linspace(0, 6, 6001)                              # erf by integration, no scipy
    g = np.exp(-x ** 2) * 2 / np.sqrt(np.pi)
    erf = np.concatenate([[0], np.cumsum((g[1:] + g[:-1]) / 2)]) * x[1]
    e = lambda v: np.sign(v) * np.interp(np.abs(v), x, erf)
    return 0.5 * (e(k * (t + 0.5)) - e(k * (t - 0.5)))


def wave(tones, f, amp=0.12, fs=48000, lsb=False):
    """Tones -> int16 audio, f = centre of the signal."""
    n = int(round(fs / BAUD))
    p, dev = _pulse(n), np.zeros((len(tones) + 2) * n)
    for i, x in enumerate(tones):
        dev[i * n:(i + 3) * n] += (x - 1.5) * p
    dev[:2 * n] += (tones[0] - 1.5) * p[n:]                 # as if the first and the last
    dev[-2 * n:] += (tones[-1] - 1.5) * p[:2 * n]           # symbol went on outside
    dev = dev[n:-n] * SPACING * (-1 if lsb else 1)
    x = np.sin(2 * np.pi * np.cumsum(f + dev) / fs)
    r = n // 8
    ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(r) / r)
    x[:r] *= ramp
    x[-r:] *= ramp[::-1]
    return (x * 32767 * amp).astype(np.int16)


def snap(x, fs, f, reach=60.0):
    """Middle of the 125 Hz wide signal nearest to a click at f."""
    n = min(len(x), int(fs * 1.5))
    if n < fs * 0.5:
        return f
    p = np.abs(np.fft.rfft(np.asarray(x[-n:], np.float64) * np.hanning(n))) ** 2
    df = fs / n
    k = int(110 / df) | 1
    s = np.convolve(p, np.ones(k) / k, "same")
    cand = np.arange(max(f - reach, 150), f + reach + 1, 2.0)
    v = np.interp(cand, np.arange(len(s)) * df, s)
    around = np.interp(np.arange(max(f - 500, 150), f + 500, 10.0), np.arange(len(s)) * df, s)
    if v.max() < 3 * np.percentile(around, 25):
        return float(f)
    top = cand[v > 0.9 * v.max()]
    return float(top.mean())


# ── Receiver ─────────────────────────────────────────────────────────────────
class JttyRx:
    """One signal within reach of the tuned frequency. Every stretch of audio
    is compared with the 13 synchronizing symbols; good matches are decoded,
    and right after a frame the next one is expected in its place."""

    def __init__(self, fs, f=1500.0, afc=True, lsb=False):
        self.fs, self.f, self.lsb = int(fs), float(f), lsb
        self.reach = 45.0 if afc else 12.0                  # Hz
        self.dec = max(1, int(round(self.fs / 500)))
        self.fe = self.fs / self.dec
        self.sps = self.fe / BAUD                            # about 16
        self.f0 = self.f                                     # mixer, fixed; f follows the signal
        n = self.dec * 6 | 1                                 # low-pass, passes +-115 Hz
        t = np.arange(n) - n // 2
        h = np.sinc(2 * 175 / self.fs * t) * np.blackman(n + 2)[1:-1]
        self.taps, self.buf, self.ph = h / h.sum(), np.zeros(n - 1, complex), 0.0
        self.z = np.zeros(0, complex)
        self.quality, self.squelch = 0.0, 0.0
        self.next = None                                     # (sample, Hz): where the next frame should begin
        self.open_line = False
        self.n = int(self.sps)
        k = np.arange(int(round(13 * self.sps)))
        sym = np.minimum((k / self.sps).astype(int), 12)
        self.ref = np.exp(-2j * np.pi * np.cumsum((np.array(SYNC)[sym] - 1.5) * SPACING) / self.fe)
        self.nfft = 1024
        fr = np.fft.fftfreq(self.nfft, 1 / self.fe)
        self.bins = np.flatnonzero(np.abs(fr) <= self.reach)
        self.fr = fr[self.bins]
        self.len = int(np.ceil(NSYM * self.sps)) + 2
        self.tone = np.exp(-2j * np.pi * np.outer(np.arange(4) - 1.5, np.arange(self.n)) * SPACING / self.fe)

    def feed(self, x):
        x = np.asarray(x, np.float64)
        w = 2 * np.pi * self.f0 / self.fs
        b = np.concatenate([self.buf, x * np.exp(-1j * (self.ph + w * np.arange(len(x))))])
        self.ph = (self.ph + w * len(x)) % (2 * np.pi)
        k = (len(b) - len(self.taps)) // self.dec + 1
        if k > 0:
            v = np.lib.stride_tricks.sliding_window_view(b, len(self.taps))[:k * self.dec:self.dec] @ self.taps
            self.z = np.concatenate([self.z, np.conj(v) if self.lsb else v])
            b = b[k * self.dec:]
        self.buf = b
        out = []
        while len(self.z) >= self.len + BLOCK:
            out.append(self._search())
        return "".join(out)

    def _sync(self, starts):
        """Best frequency for each start: (match 0..1, Hz)."""
        n = len(self.ref)
        seg = self.z[np.asarray(starts)[:, None] + np.arange(n)]
        p = np.abs(np.fft.fft(seg * self.ref, self.nfft, axis=1)[:, self.bins]) ** 2
        i = np.argmax(p, axis=1)
        e = np.sum(np.abs(seg) ** 2, axis=1) * n + 1e-30
        return p[np.arange(len(starts)), i] / e, self.fr[i]

    def _search(self):
        """Frames that begin in the first BLOCK samples."""
        if self.next is not None and self.next[0] < BLOCK:
            at, f = self.next
            self.next = None
            st = np.arange(max(0, at - 3), at + 4)
            q, fr = self._sync(st)
            near = np.where(np.abs(fr - f) < 4, q, 0)
            i = int(np.argmax(near))
            for s, g in ([(int(st[i]), float(fr[i]))] if near[i] > 0 else []) + [(at, f)]:
                got = self._frame(s, g, 0.0)
                if got:
                    return got
            line, self.open_line = self.open_line, False     # the rest of the message is lost
            if line:
                return "\n"
        st = np.arange(0, BLOCK, 2)
        q, fr = self._sync(st)
        self.quality += (min(1.0, float(q.max()) * 1.3) - self.quality) * 0.3
        for _ in range(3):
            i = int(np.argmax(q))
            if q[i] < SYNC_MIN:
                break
            fine = np.arange(max(0, st[i] - 1), st[i] + 2)
            fq, ff = self._sync(fine)
            j = int(np.argmax(fq))
            got = self._frame(int(fine[j]), float(ff[j]), CODE_MIN)
            if got:
                return got
            q[max(0, i - 4):i + 5] = 0                       # half a symbol around it
        self._drop(BLOCK)
        return ""

    def _drop(self, n):
        self.z = self.z[n:]
        if self.next:
            self.next = (self.next[0] - n, self.next[1])

    def _symbols(self, at, f):
        """Complex match of each of the 59 symbols with each tone."""
        i = at + np.round(np.arange(NSYM) * self.sps).astype(int)[:, None] + np.arange(self.n)
        seg = self.z[i] * np.exp(-2j * np.pi * f * i / self.fe)
        # the frame's own phase makes every symbol start alike
        fix = np.exp(2j * np.pi * 1.5 * SPACING * (i[:, 0] - at) / self.fe)
        return (seg @ self.tone.T) * fix[:, None]

    def _frame(self, at, f, least):
        c = self._symbols(at, f)
        d = c[13:]
        for m in _metrics(d):
            w = fec_decode(m)
            msg = decode_word(w) if w is not None else None
            if not msg:
                continue
            tones = np.array(frame_tones(w))
            p = np.abs(c) ** 2
            fit = float(p[np.arange(NSYM), tones].sum() / p.sum())
            if fit < max(least, FIT_MIN):
                continue
            self.fit = fit
            self.quality = min(1.0, max(0.55, fit * 1.1))
            self.f = self.f0 + (-f if self.lsb else f)
            txt, plain, end = msg
            self.snr = 10 * np.log10(max(fit - (1 - fit) / 3, 1e-3) / ((1 - fit) * 4 / 3 + 1e-6) * BAUD / 2500)
            size = NSYM * self.sps
            self.next = None if end else (at + int(round(size)), f)
            self.open_line = not end
            self._drop(at + int(size) - 2)       # the next message may follow at once
            if end:
                return txt.rstrip() + "\n"
            return txt if plain else txt + " "
        return ""


BLOCK = 96                      # samples searched at a time, 0.19 s
SYNC_MIN, CODE_MIN, FIT_MIN = 0.12, 0.42, 0.30


def _metrics(d):
    """Ways to weigh the tones, from the simplest: symbols alone, then groups
    of 2 and 4 symbols added with their phases (weak steady signals)."""
    a = np.abs(d)
    yield a / (np.sqrt(np.mean(a ** 2)) + 1e-30)
    for g in (2, 4):
        best = np.zeros((len(d), 4))
        for off in range(g):
            k = (len(d) - off) // g
            blk = d[off:off + k * g].reshape(k, g, 4)
            s = blk[:, 0, :]
            for j in range(1, g):
                s = (s[..., None] + blk[:, j].reshape((k,) + (1,) * j + (4,)))
            s = np.abs(s)
            for j in range(g):
                ax = tuple(x + 1 for x in range(g) if x != j)
                v = s.max(axis=ax)
                best[off + np.arange(k) * g + j] += v / g
        yield best / (np.sqrt(np.mean(best ** 2)) + 1e-30)
