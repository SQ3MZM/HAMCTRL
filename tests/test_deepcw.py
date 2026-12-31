"""CW decoder: joining of overlapping readings, lines of the list, pauses.
The network is replaced by a perfect reader, so no model is needed.

Run: PYTHONIOENCODING=utf-8 python tests/test_deepcw.py
"""
import _root
import asyncio, sys
import numpy as np
import deepcw_engine as D, deepcw_stitch as X
from deepcw_lang import MORSE_CODE

bad = 0
def ok(name, cond, info=""):
    global bad
    print(("OK    " if cond else "FAIL  ") + name + ("" if cond else f"  -> {info}"))
    bad += not cond

D._deepcw_log_line = lambda m: None
SR, CH = 3200, D.DEFAULT_META["chars"]

def keyed(text, wpm, at):
    """[(character, end time)], end of the text"""
    u, ev = 1.2 / wpm, []
    for w in text.split(" "):
        for c in w:
            at += u * sum(4 if s == "-" else 2 for s in MORSE_CODE[c]); ev.append((c, at - u)); at += 2 * u
        ev.append((" ", at + u)); at += 4 * u
    return ev, at

def listen(parts, wpm=25, block=800, seed=0):
    """parts = [(silence before, text)] -> lines, [(time, list, live line)], engine"""
    ev, t, on = [], 0.0, []
    for gap, text in parts:
        t += gap; a = t; e, t = keyed(text, wpm, t); ev += e; on.append((a, t))
    n = int((t + 9) * SR); tm = np.arange(n) / SR; rng = np.random.default_rng(seed)
    x = np.where(np.any([(tm >= a) & (tm < b) for a, b in on], 0), .1 * np.sin(2 * np.pi * 700 * tm), 0) + rng.normal(0, .0005, n)
    e = D.DeepCWEngine(); e._ready = e.session = True; lines, live, seen = [], [""], []
    def infer(audio, tone):
        t0 = (e._end - len(audio)) / SR; k = len(audio) // (48 * e._stride) + 1
        y = np.full((k, 42), -9.0); y[:, 41] = 0
        for c, at in ev:
            i = int((at - t0) * SR / 96)
            if 4 < i < k - 4: y[i + rng.integers(0, 2), CH.index(c)] = 5       # windows differ by a frame
        return y
    e._infer = infer
    async def show(m):
        if m["type"] != "deepcw_text": return
        live[0] = m["preview"]
        if m.get("close"): lines.append("")
        elif not lines: lines.append(m["block"])
        else: lines[-1] = m["block"]
    async def go():
        for i in range(0, n, block):
            await e.feed(x[i:i + block].astype(np.float32), SR, show); seen.append(((i + block) / SR, " ".join(lines), live[0]))
    asyncio.run(go())
    return [l for l in lines if l], seen, e

LONG = ("CQ CQ CQ DE SQ3MZM SQ3MZM PSE K DL1ABC DE SQ3MZM GM DR OM TNX FER CALL UR RST 599 599 NAME ADAM QTH LUBLIN HW CPY "
        "DL1ABC DE SQ3MZM KN WE HAVE 3 BAND YAGI UP 12M FROM WARSAW AGE IS 61 73 73 TU EE")
for wpm in (14, 25, 38):
    lines, seen, _ = listen([(3, LONG)], wpm)
    ok(f"{wpm} WPM: every word once and unchanged", " ".join(lines) == LONG, lines)
    ok(f"{wpm} WPM: lines of a readable length, cut between words", all(len(l) <= 64 for l in lines), [len(l) for l in lines])
ev, _ = keyed(LONG, 25, 3)
first = next(t for t, s, l in seen if s.strip() or l)
ok("first characters within 2.5 s", first - 3 < 2.5, first - 3)
lines, seen, _ = listen([(3, LONG)], 25)
late = [next(t for t, s, l in seen if len((" ".join(s.split()) + " " + l).replace(" ", "")) > i) - at for i, at in enumerate(a for c, a in ev if c != " ")]
ok("characters are visible about a second after they end", np.median(late) < 1.2 and max(late) < 2.5, (np.median(late), max(late)))
lines, _, e = listen([(3, "CQ DE SP9OBS K"), (7, "SP9OBS DE DL1ABC 5NN"), (13, "TU 73")])
ok("a pause starts a new line, also a long one", lines == ["CQ DE SP9OBS K", "SP9OBS DE DL1ABC 5NN", "TU 73"], lines)
lines, _, _ = listen([(0, "R R TU 5NN 014")], block=200)
ok("switched on in the middle of a transmission", " ".join(lines) == "R R TU 5NN 014", lines)
lines, _, _ = listen([(2, LONG)], block=9000)
ok("audio in large pieces", " ".join(lines) == LONG, lines)
e.reset(); ok("switching off clears everything", e._stitch is None and not e._line and len(e._buf) == 0)
x = np.random.default_rng(0).normal(0, .01, SR * 8)
ok("no reading of an empty band", e._signal(x) is None and abs(e._signal(x + .02 * np.sin(2 * np.pi * 850 * np.arange(len(x)) / SR)) - 850) < 8)
m = {**D.DEFAULT_META, "output_time_stride": 2}
a, b = X.spectrogram(x, m), X.spectrogram(x * 30, {**m, "normalization": "noise_q90_log1p"})
c = X.spectrogram(x, {**m, "normalization": "noise_q90_log1p"})
ok("input of the model: size, and level taken out in the second version", a.shape == b.shape == (1, 1, len(x) // 48 + 1, 65) and np.allclose(b, c, atol=1e-3), a.shape)
D.DeepCWEngine._known_calls = {"SQ3MZN"}; ok("a call is never changed to a known one", " ".join(listen([(3, "DE SQ3MZM")])[0]) == "DE SQ3MZM")
print("ALL OK" if not bad else f"FAILED: {bad}"); sys.exit(bool(bad))
