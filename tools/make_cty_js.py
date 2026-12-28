"""Refreshes the country list shipped with the program (public/js/cty_data.js).

    python tools/make_cty_js.py [path\\to\\cty.dat]      without a path: downloads it

Only needed before a release - a running server updates its own list weekly
(see cty_update.py).
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import cty_update as c

out = ROOT / "public/js/cty_data.js"
version, rows = c.parse(Path(sys.argv[1]).read_text(encoding="utf-8") if len(sys.argv) > 1 else c.download())
c.check(rows, c.load(out)[1])
out.write_text(c.render(version, rows), encoding="utf-8", newline="\n")
print(f"cty.dat {version}: {len(rows)} entities -> {out}")
