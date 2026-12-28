"""The FT8 / DIGI waterfall must be readable without any settings.
Run: PYTHONIOENCODING=utf-8 python tests/test_waterfall.py   (a few seconds)
"""
import _root
import base64, sys, time, types
import numpy as np
import waterfall as W
fails = 0
def ok(name, cond, info=""):
    global fails
    fails += not cond
    print(("OK    " if cond else "FAIL  ") + name + ("" if cond else f"  -> {info}"))

N, HZ = W.N_BINS, (W.F_MAX - W.F_MIN) / W.N_BINS
rng = np.random.default_rng(1)
def bin_of(f): return int((f - W.F_MIN) / HZ)
SLOPE = np.interp(np.arange(N), [0, 8, 90, 170, 185, N], [-35, 0, 3, -8, -40, -45])      # a receiver's filter
def scene(secs, gain=0., sig=(), agc=False):
    """dB columns: noise through the filter, FT8 stations (f, dB over noise, period)"""
    out = []
    for k in range(int(secs / .2)):
        t = k * .2; d = SLOPE + gain + rng.normal(0, 1.8, N)
        for f, s, par in sig:
            if int(t // 15) % 2 == par and .3 < t % 15 < 13.2:
                b = bin_of(f); d[b:b + 4] = np.maximum(d[b:b + 4], SLOPE[b:b + 4] + gain + s + rng.normal(0, 2, 4))
        if agc and t % 15 > 13.4: d = d + 12
        out.append(d)
    return out
def show(cols, lv=None, tx=()):
    lv = lv or W.Leveler(HZ, .2)
    return np.array([lv.column(c, i in tx) for i, c in enumerate(cols)]).astype(float), lv
def noise(q, a=12, b=180): return np.median(q[:, a:b])

ref, _ = show(scene(60)); q = ref[150:]
ok("noise is dark blue", 15 < noise(q) < 60, noise(q))
edge = [np.median(q[:, a:a + 10]) for a in range(5, 180, 25)]
ok("even from edge to edge of the filter", max(edge) - min(edge) < 25, edge)
ok("no bright noise spots", np.percentile(q, 99.5) < 90, np.percentile(q, 99.5))
for g in (-40, 30):
    q2, _ = show(scene(60, g)); ok(f"audio level {g:+d} dB: the same picture", abs(noise(q2[150:]) - noise(q)) < 4, noise(q2[150:]))
weak = [(600, 9, 0), (1900, 9, 0)]
def lvl(q, f): b = bin_of(f); return np.median(q[155:210, b:b + 4])      # 31..42 s, even window
a, _ = show(scene(60, sig=weak)); b, _ = show(scene(60, sig=weak + [(1200, 45, 0), (1500, 50, 0), (2200, 40, 0)]))
ok("weak stations stand out", lvl(a, 600) > noise(a[150:]) + 35, lvl(a, 600))
ok("strong neighbours change neither them nor the noise", abs(lvl(a, 600) - lvl(b, 600)) < 12 and abs(noise(a[150:]) - noise(b[150:])) < 10, (lvl(a, 600), lvl(b, 600), noise(b[150:])))
c, _ = show(scene(60, agc=True)); g = np.array([k * .2 % 15 > 13.6 for k in range(len(c))]); g[:150] = False
ok("noise lifted by the AGC between the periods stays dark", np.median(c[g][:, 12:180]) < 75, np.median(c[g][:, 12:180]))
# every second window we transmit, the receiver is silent
cols = scene(90); mute = [k for k in range(len(cols)) if int(k * .2 // 15) % 2 and k * .2 % 15 < 13]
for k in mute: cols[k] = np.full(N, -110.) + rng.normal(0, 1, N)
d, _ = show(cols, tx=set(mute)); after = [k + 1 for k in mute if k + 1 not in set(mute)]
ok("own transmission: black, and normal right after it", d[mute].max() == 0 and all(15 < np.median(d[k + 3:k + 8, 12:180]) < 60 for k in after[:-1]), [np.median(d[k + 3:k + 8, 12:180]) for k in after[:-1]])
d, _ = show(scene(40) + scene(20, -30)); ok("antenna off: the picture is back after 2-3 s", 15 < noise(d[215:]) < 60, noise(d[215:]))
d, _ = show(scene(40) + scene(20, 20)); ok("preamplifier on: no flash", np.median(d[200:230, 12:180]) < 75, np.median(d[200:230, 12:180]))
lv = W.Leveler(HZ, .2); lv.column(np.zeros(N)); ok("another number of points", len(lv.column(np.zeros(50))) == 50)

import digi
x = types.SimpleNamespace(_wf_pow=None, _wf_level=None); fs = 48000; n = digi.WF_N; T = 200
pcm = rng.normal(0, .01, T * 6000 + n); t = np.arange(len(pcm)) / fs; pcm += .02 * np.sin(2 * np.pi * 1500 * t)
r = np.array([np.frombuffer(base64.b64decode(digi.Digi._row(x, pcm[k * 6000:k * 6000 + n], fs)), np.uint8) for k in range(T)]).astype(float)[60:]
k = int((1500 - digi.WF_LO) / (digi.WF_HI - digi.WF_LO) * r.shape[1]); s = np.median(r[:, k - 2:k + 3], 0).max()
ok("RTTY window: a steady carrier does not become the noise", s > np.median(r) + 90, (s, np.median(r)))
ok("RTTY window: dark noise", 10 < np.median(r) < 65, np.median(r))
lv = W.Leveler(6, .13); t0 = time.perf_counter(); [lv.column(rng.normal(0, 2, 480)) for _ in range(300)]; dt = (time.perf_counter() - t0) / 300
ok("fast enough", dt < .02, dt)
print("ALL OK" if not fails else f"FAILED: {fails}"); sys.exit(bool(fails))
