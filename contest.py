#!/usr/bin/env python3
"""
contest.py - contest rules as data, live scoring and log export (Cabrillo, EDI).

A contest definition is a plain dict, so a new contest needs no program change:

  id, name, group, cabrillo      cabrillo = official CONTEST: name ("" = use name)
  tri                            CATEGORY-BAND of a three-band entry ("" = none)
  cab2                           Cabrillo 2.0 with the SP DX category line
                                 (CATEGORY: SOTB MIXED 160M 80M 40M)
  en                             English name for the files, when name is not
  bands, modes                   modes are classes: CW, PH, RY, DG (see mode_class)
  fields                         what the other station sends, in order:
                                 rst | nr | loc | zone | itu | state | text
                                 as {"k": "zone", "opt": True, "label": "..."}
  sent                           exchange sent by us, e.g. "{RST} {NR}" - the
                                 placeholders other than RST/NR/LOC are values
                                 entered once for the contest (session["my"])
  points                         list of rules, the first match counts:
                                 {"if": {...}, "p": 3} or {"if": {...}, "km": "plus1"}
                                 conditions: same_dxcc, same_cont, same_sq,
                                 same_itu, hq (bool), band, mode, cont, dxcc,
                                 area (list), has (field); "km": "up"/"per" with
                                 "step" = 1 point + 1 per started / full step
  km_factor                      {band: multiplier} for distance points
  km_grid                        4 = distance from the middle of the large square
  mult                           [{"by": ..., "per": "band"|"bandmode"|"once"}]
                                 by: dxcc, cont, wpx, area, call, grid2, grid4,
                                 zone, itu, state, text
                                 only/skip = countries ("@EU" = continent),
                                 not = values that do not count, has = field needed,
                                 cut = number of first characters that count,
                                 w = {band: weight}, f = 1: a separate factor
  bonus                          [{"by": ..., "per": ..., "p": 500}]
  total                          "all" = points x multipliers of the whole log,
                                 "band" = counted for each band and added up
  dupe                           "band" | "bandmode" | "once"
  dupe_suffix                    True = SP1ABC/P is the same station as SP1ABC
  one                            at least one of these optional fields is needed
  rgrid                          FT8/FT4 with locators instead of reports
  nozero                         contacts worth 0 points give no multiplier
  approx                         the sponsor counts something this can't
  serial                         "all" | "band" | "" (no serial number)
  loc_min                        shortest locator that counts (4 or 6)

Nothing here touches the database or the network.
"""
import math
import re
import textwrap
import unicodedata

FIELD_KINDS = ("rst", "nr", "loc", "zone", "itu", "state", "text")
PER = ("band", "bandmode", "once")
MULT_BY = ("dxcc", "cont", "wpx", "area", "call", "grid2", "grid4", "zone", "itu", "state", "text")

# band (lower case) -> EDI name, Cabrillo VHF designator, EDI lower edge in MHz
BANDS = {
    "160m": ("", "1800"), "80m": ("", "3500"), "60m": ("", "5330"), "40m": ("", "7000"),
    "30m": ("", "10100"), "20m": ("", "14000"), "17m": ("", "18068"), "15m": ("", "21000"),
    "12m": ("", "24890"), "10m": ("", "28000"),
    "6m": ("50 MHz", "50"), "4m": ("70 MHz", "70"), "2m": ("144 MHz", "144"),
    "1.25m": ("", "222"), "70cm": ("432 MHz", "432"), "33cm": ("", "902"),
    "23cm": ("1,3 GHz", "1.2G"), "13cm": ("2,3 GHz", "2.3G"), "9cm": ("3,4 GHz", "3.4G"),
    "6cm": ("5,7 GHz", "5.7G"), "3cm": ("10 GHz", "10G"), "1.2cm": ("24 GHz", "24G"),
    "6mm": ("47 GHz", "47G"), "4mm": ("76 GHz", "75G"), "2.5mm": ("122 GHz", "122G"),
    "2mm": ("134 GHz", "134G"), "1mm": ("248 GHz", "241G"),
}
_HF = ("160m", "80m", "60m", "40m", "30m", "20m", "17m", "15m", "12m", "10m")


def mode_class(mode: str) -> str:
    """CW / PH / RY / DG - what contest rules mean by a mode."""
    m = (mode or "").upper()
    if m in ("CW", "CW-R", "CWR"):
        return "CW"
    if m in ("SSB", "USB", "LSB", "AM", "FM", "WFM", "DV", "PH"):
        return "PH"
    if m.startswith("RTTY") or m == "RY":
        return "RY"
    return "DG"


# ── locator and distance ─────────────────────────────────────────────────────
def grid_pos(grid: str):
    """(lat, lon) of the middle of a 4/6/8/10-character locator, or None."""
    g = (grid or "").strip().upper()
    if not re.fullmatch(r"[A-R]{2}\d\d([A-X]{2}(\d\d([A-X]{2})?)?)?", g):
        return None
    lon, lat = -180.0, -90.0
    w, h = 20.0, 10.0
    for i in range(0, len(g), 2):
        if i:
            div = 10 if i in (2, 6) else 24
            w, h = w / div, h / div
        base = ord("0") if g[i].isdigit() else ord("A")
        lon += (ord(g[i]) - base) * w
        lat += (ord(g[i + 1]) - base) * h
    return lat + h / 2, lon + w / 2


def qrb(a: str, b: str, big: bool = False):
    """Contest distance in km (IARU R1: 111.2 km per degree), or None."""
    pa, pb = (grid_pos((g or "").strip()[:4] if big else g) for g in (a, b))
    if not pa or not pb:
        return None
    (la, lo), (lb, lp) = (tuple(map(math.radians, p)) for p in (pa, pb))
    c = math.sin(la) * math.sin(lb) + math.cos(la) * math.cos(lb) * math.cos(lp - lo)
    return 111.2 * math.degrees(math.acos(max(-1.0, min(1.0, c))))


# ── callsigns ────────────────────────────────────────────────────────────────
_OP_SUFFIX = {"P", "M", "QRP", "QRPP", "A", "LH", "R", "B", "J", "PM", "MM", "AM"}


def base_call(call: str) -> str:
    """SP1ABC/P -> SP1ABC, DL/SP1ABC -> SP1ABC."""
    return max((call or "").upper().split("/"), key=len)


def wpx_prefix(call: str) -> str:
    """Prefix as counted in the WPX contests: SP1ABC -> SP1, DL/SP1ABC -> DL0,
    SP1ABC/4 -> SP4, 3Z100ABC -> 3Z100."""
    parts = [p for p in (call or "").upper().split("/") if p]
    if not parts:
        return ""
    main = max(parts, key=len)
    rest = [p for p in parts if p != main and p not in _OP_SUFFIX]
    m = re.match(r"^(.*\d)[A-Z]*$", main)
    own = m.group(1) if m else main[:2] + "0"
    if not rest:
        return own
    r = rest[0]
    if r.isdigit():
        return re.sub(r"\d+$", r, own) if len(r) == 1 else own
    return r if re.search(r"\d$", r) else r + "0"


# (CQ, ITU) zones by call area where cty.dat gives only the exceptions
_AREA_ZONES = {
    "K": {**dict.fromkeys("1234", (5, 8)), **dict.fromkeys("50", (4, 7)), **dict.fromkeys("67", (3, 6)), **dict.fromkeys("89", (4, 8))},
    "VE": {"1": (5, 9), "2": (5, 4), "3": (4, 4), "4": (4, 3), "5": (4, 3), "6": (4, 3), "7": (3, 2), "8": (1, 3), "9": (5, 9)},
    "VK": {"4": (30, 55), "6": (29, 58), "8": (29, 55)},
}


class Countries:
    """Callsign -> (main prefix, continent); same rules as public/js/newones.js.
    zones() gives the usual CQ and ITU zone - the station may send another."""

    def __init__(self, rows):
        self.pfx, self.exact, self._cache, self.zone = {}, {}, {}, {}
        for _name, main, cont, pfx, exact, *z in rows:
            self.pfx.update((p, (main, cont)) for p in pfx.split())
            self.exact.update((c, (main, cont)) for c in exact.split())
            if len(z) == 3:
                self.zone[(main,)] = z[0], z[1]
                for x in z[2].split():
                    a, cq, itu = x.split(":")
                    self.zone[a] = int(cq), int(itu)

    def _by_prefix(self, s):
        """(entity, matched prefix, part of the call it was found in)"""
        if s.startswith("KG4") and not re.fullmatch(r"KG4[A-Z]{2}", s):
            return self.pfx.get("K"), "K", s
        for n in range(min(len(s), 6), 0, -1):
            if s[:n] in self.pfx:
                return self.pfx[s[:n]], s[:n], s
        return None

    def _resolve(self, call):
        if not re.fullmatch(r"[A-Z0-9/]+", call):
            return None
        if call in self.exact:
            return self.exact[call], "=" + call, call
        parts = [p for p in call.split("/") if p]
        if "MM" in parts or "AM" in parts:
            return None
        parts = [p for i, p in enumerate(parts) if i == 0 or p not in _OP_SUFFIX]
        if len(parts) == 2 and re.fullmatch(r"\d", parts[1]):
            parts = [re.sub(r"\d(?=[A-Z]*$)", parts[1], parts[0])]
        if not parts:
            return None
        if len(parts) == 1:
            c = parts[0]
            return (self.exact[c], "=" + c, c) if c in self.exact else self._by_prefix(c)
        a, b = parts[:2]
        loc, home = (b, a) if len(b) < len(a) else (a, b)
        return self._by_prefix(loc) or self._by_prefix(home)

    def get(self, call):
        return (self._find(call) or (None,))[0]

    def zones(self, call):
        """(CQ, ITU) or None"""
        ent, key, part = self._find(call) or (None, "", "")
        if not ent:
            return None
        if ent[0] == "UA9" and key not in self.zone:
            # The list has the districts of UA8 only; in UA0 the zones differ
            # too much for a guess
            m = re.search(r"([09])([A-Z]?)", part[1:])
            if m and m[1] == "0":
                return None
            return self.zone.get("UA8" + m[2] if m else "") or self.zone.get((ent[0],))
        area = re.search(r"\d", part[1:])
        # a prefix with a digit in the list already is a call area of its own
        by_area = _AREA_ZONES.get(ent[0], {}).get(area[0]) if area and (key[0] == "=" or not re.search(r"\d", key)) else None
        return self.zone.get(key) or by_area or self.zone.get((ent[0],))

    def _find(self, call):
        c = (call or "").strip().upper()
        if c not in self._cache:
            if len(self._cache) > 20000:
                self._cache.clear()
            self._cache[c] = self._resolve(c)
        return self._cache[c]


# ── definition check ─────────────────────────────────────────────────────────
def check_def(d: dict) -> dict:
    """Cleaned copy of a definition; ValueError when it can't work. User
    templates come from the browser, so nothing unknown gets through."""
    def fail(what):
        raise ValueError(f"Szablon zawodow: {what}")

    def text(v, n=80):
        return re.sub(r"[\x00-\x1f<>\"]", "", str(v or "")).strip()[:n]

    if not isinstance(d, dict):
        fail("zly format")
    out = {"id": re.sub(r"[^a-z0-9-]", "", str(d.get("id") or "").lower())[:40],
           "name": text(d.get("name")), "en": text(d.get("en")), "group": text(d.get("group"), 12),
           "cabrillo": re.sub(r"[^A-Z0-9-]", "", str(d.get("cabrillo") or "").upper())[:40],
           "checked": text(d.get("checked"), 10), "url": ""}
    url = str(d.get("url") or "")
    if re.fullmatch(r"https?://[^\s<>\"']{4,200}", url):
        out["url"] = url
    if not out["name"]:
        fail("brak nazwy")
    out["bands"] = [b for b in BANDS if b in {str(x).lower() for x in d.get("bands") or []}]
    out["modes"] = [m for m in ("CW", "PH", "RY", "DG") if m in (d.get("modes") or [])]
    if not out["bands"] or not out["modes"]:
        fail("brak pasm albo emisji")
    out["fields"] = []
    for f in d.get("fields") or []:
        k = f.get("k") if isinstance(f, dict) else None
        if k not in FIELD_KINDS or any(x["k"] == k for x in out["fields"]):
            fail(f"zle pole wymiany {text(k, 20)}")
        out["fields"].append({"k": k, "opt": bool(f.get("opt")), "label": text(f.get("label"), 20)})
    out["sent"] = re.sub(r"[^A-Z0-9 {}/-]", "", str(d.get("sent") or "").upper())[:60]

    def rules(name):
        res = []
        for r in d.get(name) or []:
            by, per = r.get("by"), r.get("per", "band")
            if by not in MULT_BY or per not in PER:
                fail(f"zly mnoznik {text(by, 20)}")
            res.append({"by": by, "per": per})
            for k in ("only", "skip"):               # countries it is (not) counted for
                if r.get(k):
                    res[-1][k] = [text(x, 12) for x in r[k]][:80]
            if r.get("not"):                         # exchanges that do not count, e.g. "NM"
                res[-1]["not"] = [text(x, 12).upper() for x in r["not"]][:20]
            if r.get("cut"):                         # only the first characters count
                res[-1]["cut"] = max(1, min(8, int(r["cut"])))
            if r.get("has") in FIELD_KINDS:          # only when this field was received
                res[-1]["has"] = r["has"]
            if name == "mult" and r.get("f"):        # a separate factor of the score
                res[-1]["f"] = 1
            if name == "mult" and r.get("w"):        # weight per band
                res[-1]["w"] = {b: max(0, min(100, int(v))) for b, v in r["w"].items() if b in BANDS}
            if name == "bonus":
                res[-1]["p"] = max(0, min(100000, int(r.get("p") or 0)))
        return res
    out["mult"], out["bonus"] = rules("mult"), rules("bonus")
    out["points"] = []
    for r in d.get("points") or []:
        c, cond = r.get("if") or {}, {}
        for k, v in c.items():
            if k in ("same_dxcc", "same_cont", "same_sq", "same_itu", "hq"):
                cond[k] = bool(v)
            elif k in ("band", "mode", "cont", "dxcc", "area") and isinstance(v, list):
                cond[k] = [text(x, 12) for x in v][:80]
            elif k == "has" and v in FIELD_KINDS:
                cond[k] = v
            else:
                fail(f"zly warunek {text(k, 20)}")
        if r.get("km") in ("plus1", "round"):
            out["points"].append({"if": cond, "km": r["km"]})
        elif r.get("km") in ("per", "up"):           # 1 point + 1 for every full / started step
            out["points"].append({"if": cond, "km": r["km"], "step": max(1, min(20000, int(r.get("step") or 0)))})
        else:
            out["points"].append({"if": cond, "p": max(0, min(10000, int(r.get("p") or 0)))})
    if not out["points"]:
        out["points"] = [{"if": {}, "p": 1}]
    out["km_factor"] = {b: float(v) for b, v in (d.get("km_factor") or {}).items()
                        if b in BANDS and 0 <= float(v) <= 1000}
    out["km_grid"] = 4 if d.get("km_grid") == 4 else 6
    out["loc_min"] = 4 if d.get("loc_min") == 4 else 6
    out["total"] = "band" if d.get("total") == "band" else "all"
    out["dupe"] = d.get("dupe") if d.get("dupe") in PER else "band"
    out["dupe_suffix"] = bool(d.get("dupe_suffix"))
    out["one"] = [k for k in d.get("one") or [] if any(f["k"] == k and f["opt"] for f in out["fields"])]
    out["nozero"] = bool(d.get("nozero"))            # contacts worth 0 points give no multiplier
    out["rgrid"] = bool(d.get("rgrid"))              # FT8/FT4: locators instead of reports
    out["approx"] = bool(d.get("approx"))            # the sponsor counts something more
    out["tri"] = re.sub(r"[^A-Z0-9-]", "", str(d.get("tri") or "").upper())[:20]
    out["cab2"] = bool(d.get("cab2"))
    out["serial"] = d.get("serial") if d.get("serial") in ("all", "band") else ""
    return out


# ── scoring ──────────────────────────────────────────────────────────────────
def _exch(q, k):
    if k == "rst":
        return str(q.get("rst_rcvd") or "").strip()
    if k == "nr":
        return str(q.get("srx") or "").strip()
    if k == "loc":
        return str(q.get("gridsquare") or "").strip().upper()
    return str((q.get("exch") or {}).get(k) or "").strip().upper()


def grid_exchange(d) -> bool:
    """FT8/FT4 contacts with locators instead of reports."""
    return bool(d.get("rgrid"))


def missing(d, q) -> list:
    """Required parts of the exchange this QSO lacks."""
    bad = []
    for f in d["fields"]:
        v = _exch(q, f["k"])
        ok = bool(v)
        if f["k"] == "loc" and ok:
            ok = len(v) >= d["loc_min"] and grid_pos(v) is not None
        if not ok and not f["opt"]:
            bad.append(f["k"])
    if d["one"] and not any(_exch(q, k) for k in d["one"]):
        bad.append(d["one"][0])
    if not re.search(r"\d", q.get("call") or "") or len(q.get("call") or "") < 3:
        bad.append("call")
    return bad


def _scope(per, q):
    b, m = q["band"].lower(), mode_class(q["mode"])
    return "" if per == "once" else b if per == "band" else f"{b}/{m}"


def _value(by, q, ent):
    if by == "dxcc":
        return ent[0] if ent else ""
    if by == "cont":
        return ent[1] if ent else ""
    if by == "wpx":
        return wpx_prefix(q["call"])
    if by == "area":                                 # call area: country + digit (none = 0)
        m = re.search(r"\d", wpx_prefix(q["call"])[1:])
        return f"{ent[0]}-{m[0] if m else 0}" if ent else ""
    if by == "call":
        return base_call(q["call"])
    if by in ("grid2", "grid4"):
        g = _exch(q, "loc")[:4]
        return g[:int(by[4])] if grid_pos(g) else ""
    v = _exch(q, by)
    return v.lstrip("0") or v if by in ("zone", "itu") else v


def _mult(m, q, ent):
    """Value of multiplier m in this contact, "" when it does not count.
    Countries in only/skip: DXCC prefixes or a continent as "@EU"."""
    e = {ent[0], "@" + ent[1]} if ent else {""}
    if e & set(m.get("skip", ())) or ("only" in m and not e & set(m["only"])):
        return ""
    if "has" in m and not _exch(q, m["has"]):
        return ""
    v = _value(m["by"], q, ent)
    return "" if v in m.get("not", ()) else v[:m.get("cut", 99)]


def _match(cond, q, ent, home, my_sq, my_itu=""):
    for k, v in cond.items():
        if k == "same_dxcc":
            ok = bool(ent and home and ent[0] == home[0]) == v
        elif k == "same_cont":
            ok = bool(ent and home and ent[1] == home[1]) == v
        elif k == "same_sq":
            ok = (_exch(q, "loc")[:4] == my_sq != "") == v
        elif k == "same_itu":
            ok = (_exch(q, "itu").lstrip("0") == my_itu != "") == v
        elif k == "hq":                              # a society's letters instead of a zone
            ok = bool(re.search(r"[A-Z]", _exch(q, "itu"))) == v
        elif k == "has":
            ok = bool(_exch(q, v))
        elif k == "area":
            ok = _value("area", q, ent) in v
        elif k == "band":
            ok = q["band"].lower() in v
        elif k == "mode":
            ok = mode_class(q["mode"]) in v
        elif k == "cont":
            ok = bool(ent) and ent[1] in v
        else:
            ok = bool(ent) and ent[0] in v
        if not ok:
            return False
    return True


def dupe_key(d, q):
    call = q["call"].upper()
    return _scope(d["dupe"], q), base_call(call) if d["dupe_suffix"] else call


def score(d: dict, qsos: list, my_call: str, my_grid: str, countries: Countries,
          my: dict | None = None) -> dict:
    """qsos in time order, dicts with the names used in the log plus `exch`.
    Returns {per_qso, bands, points, mults, bonus, total, qsos, dupes}."""
    home, my_sq = countries.get(my_call), (my_grid or "").strip().upper()[:4]
    my_itu = str((my or {}).get("ITU") or "").strip().lstrip("0")
    seen, got, facs = set(), set(), {}
    per_qso, bands = [], {}
    for q in qsos:
        ent = countries.get(q["call"])
        r = {"points": 0, "dupe": False, "missing": missing(d, q), "new": [], "vals": [], "km": None}
        b = bands.setdefault(q["band"].lower(), {"qsos": 0, "dupes": 0, "points": 0, "mults": 0,
                                                 "bonus": 0, "odx": None})
        b["qsos"] += 1
        key = dupe_key(d, q)
        r["dupe"] = key in seen
        km = qrb(my_grid, _exch(q, "loc"), d["km_grid"] == 4)
        r["km"] = None if km is None else round(km)
        if r["dupe"]:
            b["dupes"] += 1
        elif not r["missing"]:
            seen.add(key)
            for rule in d["points"]:
                if _match(rule["if"], q, ent, home, my_sq, my_itu):
                    if "step" in rule:
                        n = 0 if km is None else km / rule["step"]
                        p = 0 if km is None else 1 + (int(n) if rule["km"] == "per" else max(1, math.ceil(n)))
                    elif "km" in rule:
                        p = 0 if km is None else int(km) + 1 if rule["km"] == "plus1" else round(km)
                        # half up, as in the EDI programs (Python rounds half to even)
                        p = int(p * d["km_factor"].get(q["band"].lower(), 1.0) + 0.5)
                    else:
                        p = rule["p"]
                    r["points"] = p
                    break
            b["points"] += r["points"]
            for i, m in enumerate(d["mult"] + d["bonus"]):
                v = "" if d["nozero"] and not r["points"] else _mult(m, q, ent)
                k = (i, _scope(m["per"], q), v)
                if v and k not in got:
                    got.add(k)
                    r["new"].append(m["by"])
                    r["vals"].append(v)
                    if "p" in m:
                        b["bonus"] += m["p"]
                    elif "f" in m:
                        facs[i] = facs.get(i, 0) + 1
                    else:
                        b["mults"] += m["w"].get(q["band"].lower(), 1) if "w" in m else 1
            if km is not None and (not b["odx"] or km > b["odx"]["km"]):
                b["odx"] = {"call": q["call"], "loc": _exch(q, "loc"), "km": km}
        per_qso.append(r)

    pts, mul, bon = (sum(b[k] for b in bands.values()) for k in ("points", "mults", "bonus"))
    for b in bands.values():
        b["total"] = (b["points"] + b["bonus"]) * (max(1, b["mults"]) if d["mult"] else 1)
    total = (sum(b["total"] for b in bands.values()) if d["total"] == "band"
             else (pts + bon) * (max(1, mul) if d["mult"] else 1))
    for n in facs.values():
        total *= n
    return {"per_qso": per_qso, "bands": bands, "points": pts, "mults": mul, "bonus": bon,
            "factor": math.prod(facs.values()) if facs else 1,
            "total": total, "qsos": len(qsos), "dupes": sum(b["dupes"] for b in bands.values())}


def zone_guess(d, call, countries) -> dict:
    """Zones the station probably sends: {"zone": "05"}. Nothing for stations
    that send something else: a society's headquarters, or a state / district
    where the contest takes one of the two."""
    z, ent = countries.zones(call), countries.get(call)
    if not z:
        return {}
    other = any(m["by"] == "state" and ent[0] in m.get("only", ()) for m in d["mult"])
    out = {}
    for f in d["fields"]:
        if f["k"] in ("zone", "itu") and (not f["opt"] or (f["k"] in d["one"] and not other)) \
                and not (f["k"] == "itu" and base_call(call).endswith("HQ")):
            out[f["k"]] = f"{z[f['k'] == 'itu']:02d}"
    return out


# ── export ───────────────────────────────────────────────────────────────────
def ascii_(s) -> str:
    """Contest robots accept ASCII only."""
    s = str(s or "").translate(str.maketrans("łŁøØđĐß–—", "lLoOdDs--"))
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def _clean(s) -> str:
    return re.sub(r"[;\r\n]+", " ", ascii_(s)).strip()


def sent_exchange(d, q, my) -> str:
    """What we sent in this QSO, as text."""
    vals = {"RST": q.get("rst_sent") or "", "NR": str(q.get("stx") or "").zfill(3) if q.get("stx") else "",
            "LOC": (q.get("my_gridsquare") or my.get("LOC") or "")[:6],
            "UTC": str(q.get("time_on") or "")[:4]}
    return " ".join(re.sub(r"\{(\w+)\}", lambda m: str(vals.get(m[1]) or my.get(m[1]) or ""),
                           d["sent"]).split()).upper()


def rcvd_exchange(d, q) -> str:
    """What the other station sent, as text."""
    return " ".join(filter(None, (_exch(q, f["k"])[:6] if f["k"] == "loc" else _exch(q, f["k"]) for f in d["fields"])))


def file_id(d) -> str:
    """Name of the contest in files: the sponsor's, or an ASCII one."""
    return d["cabrillo"] or re.sub(r"[^A-Z0-9]+", "-", ascii_(d.get("en") or d["name"]).upper()).strip("-")


def cat_band(band) -> str:
    """CATEGORY-BAND value of a band: 20M, 2M, 432, 10G."""
    return band.upper() if band in _HF + ("6m", "4m", "2m") else BANDS.get(band, ("", ""))[1]


def entry_bands(st) -> list:
    """Bands of a one-band or three-band entry, [] = all."""
    known = {cat_band(b) for b in BANDS}
    for k, v in own_lines(st):                       # typed in by hand
        if k in ("CATEGORY", "CATEGORY-BAND"):
            if "ALL" in v.split() or v.startswith(("SOAB", "MOAB")):
                return []
            on = [w for w in v.split() if w in known]
            if on:
                return on
    return [b for b in (st.get("cat_band") or "").split() if b in known]


def own_lines(st) -> list:
    """Category lines corrected by the operator (cat_lines, divided by "|")."""
    found = (re.fullmatch(r"(CATEGORY(?:-[A-Z]+)*)\s*:\s*(.+)", _clean(x).upper()) for x in str(st.get("cat_lines") or "").split("|"))
    return [(m[1], m[2]) for m in found if m]


def categories(d, st, qsos) -> list:
    """[(CATEGORY-..., value)], or the one CATEGORY line of the SP DX Contest."""
    if own_lines(st):
        return own_lines(st)
    used = [b for b in BANDS if b in {q["band"].lower() for q in qsos}]
    names = {"CW": "CW", "PH": "SSB", "RY": "RTTY", "DG": "DIGI"}
    on = entry_bands(st)
    if not on and not st.get("cat_band") and len(used) == 1:
        on = [cat_band(used[0])]
    cls = [names[mode_class(q["mode"])] for q in qsos if not on or cat_band(q["band"].lower()) in on]
    mode = st.get("cat_mode") or (cls[0] if len(set(cls)) == 1 else "MIXED")
    op = st.get("cat_operator") or "SINGLE-OP"
    if d.get("cab2"):
        pwr = {"HIGH": "HP", "LOW": "LP", "QRP": "QRP"}.get(st.get("cat_power"), "")
        ph = "PHONE" if mode == "SSB" else mode
        if op == "CHECKLOG":
            v = op
        elif op == "MULTI-OP":
            v = f"MOAB MIXED {'LP' if pwr == 'QRP' else pwr}"
        elif len(on) == 1:               # no mixed mode here: the one with more contacts
            v = f"SOSB {ph if ph != 'MIXED' else 'CW' if cls.count('CW') > cls.count('SSB') else 'PHONE'} {on[0]}"
        elif on:
            v = "SOTB MIXED " + " ".join(on)
        else:                            # QRP is a category of mixed mode only
            v = f"SOAB {ph} {'LP' if pwr == 'QRP' and ph != 'MIXED' else pwr}"
        return [("CATEGORY", v.strip())]
    return [("CATEGORY-" + k, v) for k, v in (
        ("OPERATOR", op), ("ASSISTED", st.get("cat_assisted")),
        ("BAND", "ALL" if not on else on[0] if len(on) == 1 else d.get("tri") or "ALL"), ("MODE", mode),
        ("POWER", st.get("cat_power")), ("STATION", st.get("cat_station")), ("TIME", st.get("cat_time")),
        ("TRANSMITTER", st.get("cat_transmitter")), ("OVERLAY", st.get("cat_overlay")))]


def cabrillo(d, session, qsos, sc, home="") -> str:
    """Cabrillo 3.0. Duplicates stay in the log, as the sponsors ask.
    home = our main DXCC prefix: stations in the USA and Canada give their ARRL
    section as LOCATION, everybody else DX."""
    st, my = session.get("station") or {}, session.get("my") or {}
    call = session["call"].upper()
    old = d.get("cab2")
    out = [f"START-OF-LOG: {'2.0' if old else '3.0'}"]

    def kv(k, v, width=0):
        v = _clean(v)
        for line in textwrap.wrap(v, width) if width else [v]:
            if line:
                out.append(f"{k}: {line}")
    kv("CONTEST", file_id(d))
    kv("CALLSIGN", call)
    kv("LOCATION", "" if old else (st.get("location") or "").upper() or ("" if home in ("K", "VE", "KL", "KH6") else "DX"))
    kv("GRID-LOCATOR", "" if old else (session.get("grid") or "")[:6].upper())
    for k, v in categories(d, st, qsos):
        kv(k, v)
    kv("CLAIMED-SCORE", sc["total"])
    kv("CLUB", st.get("club"))
    kv("OPERATORS", (st.get("operators") or call).upper(), 75)
    kv("NAME", _clean(st.get("name"))[:75])
    for k, f, w in (("ADDRESS", "address", 45), ("ADDRESS-CITY", "city", 0), ("ADDRESS-POSTALCODE", "postcode", 0),
                    ("ADDRESS-COUNTRY", "country", 0), ("EMAIL", "email", 0), ("SOAPBOX", "remarks", 75)):
        kv("ADDRESS" if old and k.startswith("ADDRESS") else k, st.get(f), w)
    out.append("CREATED-BY: HAMCTRL")
    # Several operators with one or two transmitters: its number ends the line
    # (the program works with one radio, so it is always 0)
    tx = " 0" if st.get("cat_operator") == "MULTI-OP" and st.get("cat_transmitter") in ("ONE", "TWO") else ""
    for q in qsos:
        band = q["band"].lower()
        freq = BANDS.get(band, ("", "0"))[1]
        if band in _HF:
            try:
                freq = str(round(float(q.get("freq") or 0) * 1000)) if float(q.get("freq") or 0) else freq
            except ValueError:
                pass
        mode = "FM" if (q["mode"] or "").upper() == "FM" else mode_class(q["mode"])
        dt = q["qso_date"].replace("-", "")
        line = (f"QSO: {freq:>5} {mode} {dt[:4]}-{dt[4:6]}-{dt[6:]} {q['time_on'][:4]} {call:<13} "
                f"{ascii_(sent_exchange(d, q, my)):<14} {q['call'].upper():<13} {ascii_(rcvd_exchange(d, q)):<14}")
        out.append(line.rstrip() if not tx else line + tx)
    out.append("END-OF-LOG:")
    return "\r\n".join(out) + "\r\n"


def adif_info(d, session, qsos, sc) -> dict:
    """What qso_db.export_adif adds for a contest: a readable header, the
    contest name and the exchange sent in each contact (without RST and number)."""
    st, my = session.get("station") or {}, session.get("my") or {}

    def when(q):
        t = q["qso_date"].replace("-", "") + q["time_on"]
        return f"{t[:4]}-{t[4:6]}-{t[6:8]} {t[8:10]}:{t[10:12]}"
    name = file_id(d)
    calc = f"{sc['points']} points" + (f" + {sc['bonus']} bonus" if sc["bonus"] else "")
    if d["mult"]:
        calc += f" x {sc['mults']} multipliers" + (f" x {sc['factor']}" if sc["factor"] > 1 else "")
    show = {"NR": "001", "RST": "599" if {mode_class(q["mode"]) for q in qsos} & {"CW", "RY"} else "59"}
    sent = re.sub(r"\{(\w+)\}", lambda m: str(show.get(m[1]) or my.get(m[1])
                                              or ((session.get("grid") or "")[:6] if m[1] == "LOC" else m[1])), d["sent"])
    cats = [v for k, v in categories(d, st, qsos) if v]
    head = [("Contest", d.get("en") or d["name"]), ("Contest ID", name),
            ("Period", f"{when(qsos[0])} - {when(qsos[-1])} UTC" if qsos else ""),
            ("Callsign", session["call"].upper()), ("Grid locator", (session.get("grid") or "").upper()),
            ("Exchange sent", sent), ("Category", ", ".join(cats)), ("Operators", (st.get("operators") or "").upper()),
            ("Club", st.get("club")), ("Contacts", f"{len(qsos)}, duplicates: {sc['dupes']}"),
            ("Claimed score", f"{sc['total']}" + (f" ({calc})" if d["total"] == "all" else ""))]
    return {"name": name, "header": ["HAMCTRL contest log"] + [f"{k}: {_clean(v).replace('<', '(')}" for k, v in head if str(v or "").strip()],
            "sent": {q["id"]: ascii_(sent_exchange({"sent": re.sub(r"\{(RST|NR)\}", "", d["sent"])}, q, my)) for q in qsos}}


def edi(d, session, qsos, sc, band) -> str:
    """REG1TEST;1 - one file per band (IARU Region 1)."""
    st, call = session.get("station") or {}, session["call"].upper()
    rows = [(q, r) for q, r in zip(qsos, sc["per_qso"]) if q["band"].lower() == band]
    b = sc["bands"].get(band) or {"points": 0, "bonus": 0, "mults": 0, "total": 0, "odx": None}
    dates = [q["qso_date"].replace("-", "") for q, _ in rows] or [""]
    good = sum(1 for _, r in rows if not r["dupe"] and not r["missing"])

    def count(by):
        return sum(1 for _, r in rows if by in r["new"])

    def rule(by):
        bonus = sum(x["p"] for x in d["bonus"] if x["by"] == by)
        n, mult = count(by), any(m["by"] == by for m in d["mult"])
        return f"{n};{bonus};{max(1, n) if mult else 1}", n * bonus
    sq, sq_b = rule("grid4")
    dx, dx_b = rule("dxcc")
    odx = b["odx"]
    ops = re.split(r"[,\s]+", _clean(st.get("operators")).strip()) if st.get("operators") else []
    factor = d["km_factor"].get(band, 1.0)
    head = [("TName", d["name"]), ("TDate", None), ("PCall", call), ("PWWLo", (session.get("grid") or "")[:6].upper()),
            ("PExch", st.get("exch")), ("PAdr1", st.get("address")), ("PAdr2", ""), ("PSect", st.get("section")),
            ("PBand", BANDS[band][0]), ("PClub", st.get("club")), ("RName", st.get("name")), ("RCall", call),
            ("RAdr1", st.get("address")), ("RAdr2", ""), ("RPoCo", st.get("postcode")), ("RCity", st.get("city")),
            ("RCoun", st.get("country")), ("RPhon", st.get("phone")), ("RHBBS", st.get("email")),
            ("MOpe1", " ".join(ops[:3])), ("MOpe2", " ".join(ops[3:])), ("STXEq", st.get("rig")),
            ("SPowe", st.get("power")), ("SRXEq", st.get("rig")), ("SAnte", st.get("antenna")), ("SAntH", None),
            ("CQSOs", None), ("CQSOP", str(b["points"])), ("CWWLs", None), ("CWWLB", str(sq_b)), ("CExcs", None),
            ("CExcB", "0"), ("CDXCs", None), ("CDXCB", str(dx_b)), ("CToSc", str(b["total"])), ("CODXC", None)]
    raw = {"TDate": f"{min(dates)};{max(dates)}", "SAntH": f"{_clean(st.get('ant_height'))};{_clean(st.get('asl'))}",
           "CQSOs": f"{good};{factor:g}", "CWWLs": sq, "CExcs": "0;0;1", "CDXCs": dx,
           "CODXC": f"{odx['call']};{odx['loc'][:6]};{int(odx['km']) + 1}" if odx else ""}
    out = ["[REG1TEST;1]"] + [f"{k}={raw[k] if k in raw else _clean(v)}" for k, v in head]
    out += ["[Remarks]", ascii_(st.get("remarks")).replace("\r", "").replace("\n", " "), f"[QSORecords;{len(rows)}]"]
    codes = {"CW": 2, "AM": 5, "FM": 6}
    for q, r in rows:
        m = (q["mode"] or "").upper()
        code = codes.get(m) or {"CW": 2, "PH": 1}.get(mode_class(m), 7)
        nr = [str(q.get(k) or "").zfill(3) if q.get(k) else "" for k in ("stx", "srx")]
        text = " ".join(filter(None, (_exch(q, k) for k in ("text", "state"))))
        out.append(";".join([q["qso_date"].replace("-", "")[2:], q["time_on"][:4], _clean(q["call"].upper()), str(code),
                             _clean(q.get("rst_sent")), nr[0], _clean(q.get("rst_rcvd")), nr[1], _clean(text),
                             _exch(q, "loc")[:6], str(r["points"]), "", "N" if "grid4" in r["new"] else "",
                             "N" if "dxcc" in r["new"] else "", "D" if r["dupe"] else ""]))
    return "\r\n".join(out) + "\r\n"
