"""RTTY and PSK31/63/125 modems: own transmitter against own receiver, with
noise, a wrong tuning, a strong neighbour and nothing but noise.

Run: PYTHONIOENCODING=utf-8 python tests/test_digi_modem.py   (about 15 s)
"""
import _root
import re, sys
import numpy as np
import digi_modem as d

rng = np.random.default_rng(7)
bad = 0
def ok(name, cond, info=""):
    global bad
    print(("OK    " if cond else "FAIL  ") + name + ("" if cond else f"  -> {info}"))
    bad += not cond

def noisy(a, snr):                    # dB in 2500 Hz
    a = a.astype(float)
    return a + rng.normal(size=len(a)) * np.sqrt(np.mean(a ** 2) / 10 ** (snr / 10) * 24000 / 2500)

def run(rx, x, n=960):
    return "".join(rx.feed(x[i:i + n]) for i in range(0, len(x), n))

def cer(got, want):
    a, b = (re.sub(r"\s+", " ", t).strip() for t in (got, want))
    p = list(range(len(b) + 1))
    for i, c in enumerate(a, 1):
        q = [i]
        for j, e in enumerate(b, 1):
            q.append(min(p[j] + 1, q[-1] + 1, p[j - 1] + (c != e)))
        p = q
    return p[-1] / len(b)

T = "CQ TEST DE SP1ABC SP1ABC 599 015 015 JO72 (OK) 12:45 73 "
def rtty(text, mark, space, baud):
    t = d.RttyTx(mark, space, baud)
    return np.concatenate([t.idle() for _ in range(10)] + [t.char(c) for c in d.rtty_codes(text)] + [t.idle() for _ in range(8)])
def psk(text, f, baud):
    t = d.PskTx(f, baud)
    return np.concatenate([t.idle() for _ in range(32)] + [t.char(c) for c in text] + [t.tail()])

for baud, shift in ((45.45, 170), (50, 450), (75, 170), (45.45, 200)):
    a = rtty(T, 1500 + shift / 2, 1500 - shift / 2, baud)
    ok(f"RTTY {baud}/{shift}", cer(run(d.RttyRx(48000, 1500 + shift / 2, 1500 - shift / 2, baud), a / 32768), T) == 0)
a = rtty(T * 2, 1585, 1415, 45.45)
ok("RTTY at -4 dB", cer(run(d.RttyRx(48000, 1585, 1415), noisy(a, -4)), T * 2) < 0.02)
ok("RTTY tuned 15 Hz off", cer(run(d.RttyRx(48000, 1600, 1430), noisy(a, 3)), T * 2) < 0.02)
q = rtty(T[::-1] * 2, 1985, 1815, 45.45).astype(float)[:len(a)]; n = min(len(q), len(a))
ok("RTTY next to a signal 9 dB stronger", cer(run(d.RttyRx(48000, 1585, 1415), noisy(a, 6)[:n] + 3 * q[:n]), T * 2) < 0.05)
ok("RTTY amplitude and no jumps", abs(a).max() <= 32767 * .12 + 1 and abs(np.diff(a.astype(int))).max() < 32767 * .12 * 2 * np.pi * 1600 / 48000)
ok("text that RTTY can't send is left out", d.rtty_text("Zażółć = 5€ #1\a") == "ZAZOLC   5 #1", d.rtty_text("Zażółć = 5€ #1\a"))
ok("figures again after a space", d.rtty_codes("15 15", 0).count(d.FIGS) == 2)

P = "CQ CQ de SP1ABC, Name: Jan QTH Gorzow (599) 73! "
for baud, snr in ((31.25, -9), (62.5, -6), (125, -1)):
    a = psk(P * 2, 1500, baud)
    ok(f"PSK{baud:g} clean", cer(run(d.PskRx(48000, 1500, baud), a / 32768), P * 2) == 0)
    ok(f"PSK{baud:g} at {snr} dB", cer(run(d.PskRx(48000, 1500, baud), noisy(a, snr)), P * 2) < 0.04)
a = psk(P * 2, 1500, 31.25)
ok("PSK31 tuned 5 Hz off", cer(run(d.PskRx(48000, 1505), noisy(a, 0)), P * 2) < 0.05)
for baud, off in ((31.25, 9), (31.25, -16), (31.25, 25), (62.5, -40), (125, 80)):
    q = psk(P * 3, 1500 + off, baud); r = d.PskRx(48000, 1500, baud); t = run(r, noisy(q, 5))
    ok(f"PSK{baud:g} AFC finds a station {off:+} Hz away", P in t and abs(r.f - 1500 - off) < 2, (r.f, t))
q = np.roll(psk(P * 2, 1560, 31.25), 40000); r = d.PskRx(48000, 1500); t = run(r, noisy(a + 3.0 * q[:len(a)], 5))
ok("PSK AFC stays with the station beside a stronger one", abs(r.f - 1500) < 2 and P in t, (r.f, t))
ok("PSK amplitude", abs(a).max() <= 32767 * .12 + 1)
ok("PSK is narrow (99 % of power within 80 Hz)", (lambda s: s[int(1460 * len(a) / 48000):int(1540 * len(a) / 48000)].sum() / s.sum())(np.abs(np.fft.rfft(a.astype(float))) ** 2) > .99)

x = rng.normal(size=48000 * 40) * .1
got = {k: run(r, x) for k, r in (("rtty", d.RttyRx(48000, 1585, 1415)), ("psk31", d.PskRx(48000)), ("psk125", d.PskRx(48000, baud=125)))}
ok("silence on noise alone", all(len(v) <= 3 for v in got.values()), got)

y = noisy(a, 3)[48000:48000 * 4]
ok("click near a PSK signal finds it", abs(d.snap(y, 48000, 1520, "psk") - 1500) < 5, d.snap(y, 48000, 1520, "psk"))
y = noisy(rtty(T, 1585, 1415, 45.45), 3)[48000:48000 * 4]
for b in (31.25, 62.5, 125.0):
    _t = d.PskTx(1500, b, fs=8000); _i = np.concatenate([_t.idle() for _ in range(300)]).astype(float)
    _g = [d.snap(_i, 8000, c, "psk", b) for c in (1480, 1492, 1500, 1508, 1520)]
    ok(f"click on an idling PSK{b:.0f} finds the centre, not a sideband", all(abs(x - 1500) < b * 0.1 for x in _g), _g)
ok("click near an RTTY signal finds the pair", abs(d.snap(y, 48000, 1525, "rtty") - 1500) < 8, d.snap(y, 48000, 1525, "rtty"))
ok("click on one RTTY tone finds the pair too", all(abs(d.snap(y, 48000, c, "rtty") - 1500) < 8 for c in (1410, 1430, 1570, 1590)))
ok("click on nothing stays there", d.snap(x[:96000], 48000, 1000, "psk") == 1000)

print("ALL OK" if not bad else f"FAILED: {bad}"); sys.exit(bool(bad))
