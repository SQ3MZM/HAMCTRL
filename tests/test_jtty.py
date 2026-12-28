"""JTTY modem: published reference vectors, packing, transmitter against
receiver, weak and mistuned signals, no text out of noise.

Run: PYTHONIOENCODING=utf-8 python tests/test_jtty.py   (about 3 s)
"""
import _root
import sys
import numpy as np
import jtty_modem as j

bad = 0
def ok(name, cond, info=""):
    global bad
    print(("OK    " if cond else "FAIL  ") + name + ("" if cond else f"  -> {info}"))
    bad += not cond

# Vectors printed in the protocol description (WSJT-X, lib/jtty)
for s, w in {"CQ K1ABC CQ": 0x026F78D41, "599 123": 0x20007B009, "599 CA": 0x2001BA019, "599 05 NWT": 0x00B790D29, "1D EMA": 0x082C58029,
             "599 156 1749": 0x204E42D39, "AGN?": 0x49, "FN42": 0x04A198049, "HELLO": 0x11395558D}.items():
    ok(f"vector {s}", j.decode_word(w) == (s, s == "HELLO", True), j.decode_word(w))
for s, w in {"CQ K1ABC CQ": 0x026F78D41, "1D EMA": 0x082C58029, "AGN?": 0x49, "FN42": 0x04A198049, "HELLO": 0x11395558D}.items():
    ok(f"packed to the same bits: {s}", j.pack(s)[0][0][0] == w, hex(j.pack(s)[0][0][0]))
ok("words outside the grammar are refused", all(j.decode_word(w) is None for w in (0, 1, 0x026F78D43, (1 << 6 | 1) << 2, (7 << 2 | 2) << 2, (18 << 21 | 4 << 2 | 2) << 2)))

# Number of frames given in the description
for s, n in {"CQ KA1ABC CQ": 1, "WB9XYZ TU CQ KA1ABC CQ": 2, "WB9XYZ 599 123": 2, "599 MA": 1, "599 FN42": 1, "1D EMA": 1, "599 BRUCE": 2, "TU NOW JA6DEF 599 102": 2, "599 014": 1}.items():
    ok(f"{s}: {n} frame(s)", len(j.pack(s)[0]) == n, len(j.pack(s)[0]))
TEXTS = ["THE QUICK BROWN FOX JUMPED OVER THE LAZY DOG, TWICE.", "CQ PJ4/KA1ABC CQ", "WB9XYZ KA1ABC -09", "VP2/KF2GHI", "WB9XYZ 599 05 MA", "SQ3MZM", "3DA0XYZ TU", "3XY1AB",
         "QSO B4", "TU", "0", "599", "599 131072", "E7/SP1A 599 001 TU NOW IK2BBB 599 002", "A+B=C? #1 (OK)", "W1AW/7 AGN?"]
for s in TEXTS:
    got = ""
    for w, _ in j.pack(s)[0]:
        t, plain, end = j.decode_word(w); got += t if plain else t + " "
    ok(f"text survives: {s}", got.rstrip() == s and end, got)
ok("letters with accents, newlines, spaces", j.text("  Zażółć  gęślą\r\n\n jaźń ~") == "ZAZOLC GESLA\nJAZN", j.text("  Zażółć  gęślą\r\n\n jaźń ~"))
long = j.pack("WORD " * 60)
ok("a long text becomes several messages", all(len(m) <= 16 and m[-1][0] & 1 and not any(w & 1 for w, _ in m[:-1]) for m in long)
   and " ".join("".join(t for _, t in m) for m in long).split() == ["WORD"] * 60)

FS, rng = 12000, np.random.default_rng(7)
def audio(s, f, db=None, fs=FS, lsb=False):
    """Signal with silence around; db = SNR in 2500 Hz."""
    x = np.concatenate([j.wave([t for w, _ in m for t in j.frame_tones(w)], f, 1.0, fs, lsb) / 32767 for m in j.pack(s)])
    x = np.concatenate([np.zeros(fs // 3), x, np.zeros(fs)])
    return x * 0.1 + rng.normal(size=len(x)) * (0.1 * np.sqrt(0.5 * fs / 2 / 2500 / 10 ** (db / 10)) if db is not None else 1e-4)
def read(x, f, fs=FS, n=None, **k):
    r = j.JttyRx(fs, f, **k); n = n or fs // 10
    return "".join(r.feed(x[i:i + n]) for i in range(0, len(x), n)), r

for fs in (12000, 44100, 48000):
    o, r = read(audio("CQ TEST DE SQ3MZM, HELLO\nIK2BBB 599 014", 1500, fs=fs), 1500, fs, n=997)
    ok(f"clean signal, {fs} Hz sound card", o == "CQ TEST DE SQ3MZM, HELLO\nIK2BBB 599 014\n", o)
o, r = read(audio("CQ SQ3MZM CQ", 1536), 1500); ok("36 Hz off: read and followed", o == "CQ SQ3MZM CQ\n" and abs(r.f - 1536) < 2, (o, r.f))
o, _ = read(audio("CQ SQ3MZM CQ", 1536), 1500, afc=False); ok("without AFC only the tuned signal", o == "", o)
o, r = read(audio("CQ SQ3MZM CQ", 1520, lsb=True), 1500, lsb=True); ok("lower sideband", o == "CQ SQ3MZM CQ\n" and abs(r.f - 1520) < 2, (o, r.f))
ok("wrong sideband gives nothing", read(audio("CQ SQ3MZM CQ", 1500, lsb=True), 1500)[0] == "")
n = sum("IK2BBB 599 014" in read(audio("IK2BBB 599 014", 1500 + rng.uniform(-30, 30), -14), 1500)[0] for _ in range(20)); ok("-14 dB: nearly all", n >= 17, n)
x = audio("NOW IS THE TIME FOR ALL GOOD MEN", 1500); a = int((1 / 3 + 1.888 * 2.2) * FS); x[a:a + FS // 2] = rng.normal(size=FS // 2)
o, _ = read(x, 1500); ok("a frame lost in the middle: the rest is still read", o.startswith("NOW IS THE") and "GOOD MEN" in o, o)
z = read(rng.normal(size=FS * 300), 1500)[0]; ok("5 minutes of noise: silence", z == "", z)
ok("a click beside the signal finds it", abs(j.snap(audio("CQ TEST DE SQ3MZM HELLO", 1500, 0)[FS // 2:FS * 3], FS, 1455) - 1500) < 25, j.snap(audio("CQ TEST DE SQ3MZM HELLO", 1500, 0)[FS // 2:FS * 3], FS, 1455))
ok("a click on an empty place stays", j.snap(rng.normal(size=FS * 2), FS, 900) == 900)
w = j.wave(j.frame_tones(j.pack("HELLO")[0][0][0]) * 4, 1500, 1.0, FS) / 32767; p = np.abs(np.fft.rfft(w * np.hanning(len(w)))) ** 2
fr = np.arange(len(p)) * FS / len(w); c = np.cumsum(p) / p.sum(); wide = fr[np.searchsorted(c, .995)] - fr[np.searchsorted(c, .005)]
ok("occupied bandwidth about 127 Hz", 115 < wide < 135, wide)
print("ALL OK" if not bad else f"FAILED: {bad}"); sys.exit(bool(bad))
