#!/usr/bin/env python3
"""Built-in contest templates (format: see contest.py).

Points and multipliers are those for a station in Poland. "checked" is the day
the sponsor's rules were read; without it they could not be read and the
template follows the commonly known rules. "approx" marks contests in which the
sponsor counts something the program can't, so the final score may differ.
"""

_DAY = "2026-12-28"
_HF = ["160m", "80m", "40m", "20m", "15m", "10m"]
_HF5 = _HF[1:]
_VHF = ["2m", "70cm"]
_UHF = ["70cm", "23cm", "13cm", "9cm", "6cm", "3cm", "1.2cm", "6mm", "4mm", "2.5mm", "2mm", "1mm"]

# countries
_AREAS = ["JA", "K", "VE", "VK"]                     # call areas count as countries
_WAREAS = _AREAS + ["ZL", "ZS", "BY", "PY", "UA9"]
_SCAND = ["LA", "JW", "JX", "OH", "OH0", "OJ0", "OX", "OY", "OZ", "SM", "TF"]
_RUS = ["UA", "UA2", "UA9", "R1FJ"]
_EA = ["EA", "EA6", "EA8", "EA9"]
_USCA = ["K", "VE"]
_EUNION = ["5B", "9A", "9H", "CT", "CT3", "CU", "DL", "EA", "EA6", "EA8", "EI", "ES", "F", "FG", "FM", "FR", "FY",
           "HA", "I", "IS", "LX", "LY", "LZ", "OE", "OH", "OH0", "OJ0", "OK", "OM", "OZ", "PA", "S5", "SM", "SP",
           "SV", "SV5", "SV9", "SV/a", "TK", "YL", "YO"]

# what the other station sends
_RST = {"k": "rst"}
_NR = [_RST, {"k": "nr"}]
_LOC = [{"k": "loc"}]


def _or(kind, label=""):
    """RST and a serial number or something else instead of it."""
    return {"fields": [_RST, {"k": "nr", "opt": True}, {"k": kind, "opt": True, "label": label}], "one": ["nr", kind]}


def _pts(own, cont, dx, *first):
    """Points for: own country, own continent, other continents."""
    return [*first, {"if": {"same_dxcc": True}, "p": own}, {"if": {"same_cont": True}, "p": cont}, {"p": dx}]


def _low(bands, own, cont, dx):
    return [{"if": {"same_dxcc": True, "band": bands}, "p": own}, {"if": {"same_cont": True, "band": bands}, "p": cont},
            {"if": {"band": bands}, "p": dx}]


def _m(by, per="band", **k):
    return {"by": by, "per": per, **k}


def _t(id_, name, group, bands, modes, url="", checked=_DAY, **k):
    d = {"id": id_, "name": name, "group": group, "bands": bands, "modes": modes, "url": url, "checked": checked,
         "sent": "{RST} {NR}", "fields": _NR, "points": [{"p": 1}]}
    d.update(k)
    if "{NR}" in d["sent"]:
        d.setdefault("serial", "all")
    return d


def _two(id_, name, group, bands, url, cab="", modes=("CW", "PH"), **k):
    """The same contest on two weekends: CW and SSB."""
    return [_t(f"{id_}-{m.lower() if m == 'CW' else 'ssb'}", f"{name} {'CW' if m == 'CW' else 'SSB'}", group, bands, [m], url,
               cabrillo=cab and f"{cab}-{'CW' if m == 'CW' else 'SSB'}", **k) for m in modes]


_BARTG = [_m("dxcc", "once"), _m("area", "once", only=_AREAS), _m("cont", "once", f=1)]
_NAQP = dict(fields=[{"k": "text", "label": "NAME"}, {"k": "state", "opt": True}], sent="{NAME}", nozero=1,
             points=[{"if": {"cont": ["NA"]}, "p": 1}, {"p": 0}],
             mult=[_m("state", only=["K", "VE", "KL", "KH6"]), _m("dxcc", only=["@NA"], skip=["K", "VE", "KL"])])
_R1 = dict(fields=[_RST, {"k": "nr"}, {"k": "loc"}], sent="{RST} {NR} {LOC}", points=[{"km": "plus1"}], total="band",
           serial="band", dupe_suffix=True)
_R1_URL = "https://www.iaru-r1.org/about-us/committees-and-working-groups/vhf-uhf-shf-committee-c5/"
_PK_URL = "https://pk-ukf.pl/"
_SPAC = dict(fields=[_RST, {"k": "nr", "opt": True}, {"k": "loc"}], sent="{RST} {LOC}", points=[{"km": "plus1"}],
             bonus=[_m("grid4", p=500)], total="band", dupe_suffix=True)
_MM = {"1.2cm": 1, "6mm": 2, "4mm": 3, "2.5mm": 4, "2mm": 8, "1mm": 10}

TEMPLATES = [
    # ── RTTY ──────────────────────────────────────────────────────────
    _t("arrl-rtty", "ARRL RTTY Roundup", "RTTY", _HF5, ["RY"], "https://www.arrl.org/rtty-roundup", cabrillo="ARRL-RTTY",
       **_or("state"), mult=[_m("state", "once", only=_USCA), _m("dxcc", "once", skip=_USCA)]),
    _t("cq-ww-rtty", "CQ WW RTTY", "RTTY", _HF5, ["RY"], "https://cqwwrtty.com/", cabrillo="CQ-WW-RTTY", approx=1,
       fields=[_RST, {"k": "zone"}, {"k": "state", "opt": True}], sent="{RST} {ZONE}", points=_pts(1, 2, 3),
       mult=[_m("zone"), _m("dxcc"), _m("state", only=_USCA)]),
    _t("cq-wpx-rtty", "CQ WPX RTTY", "RTTY", _HF5, ["RY"], "https://cqwpxrtty.com/", cabrillo="CQ-WPX-RTTY",
       points=_low(["80m", "40m"], 2, 4, 6) + _pts(1, 2, 3), mult=[_m("wpx", "once")]),
    _t("bartg-hf", "BARTG HF RTTY", "RTTY", _HF5, ["RY"], "https://bartg.org.uk/", cabrillo="BARTG-RTTY",
       fields=_NR + [{"k": "text", "label": "UTC"}], sent="{RST} {NR} {UTC}",
       mult=[_m("dxcc"), _m("area", only=_AREAS), _m("cont", "once", f=1)]),
    _t("bartg-sprint", "BARTG Sprint RTTY", "RTTY", _HF5, ["RY"], "https://bartg.org.uk/", cabrillo="BARTG-SPRINT",
       fields=[{"k": "nr"}], sent="{NR}", mult=_BARTG),
    _t("bartg-75", "BARTG Sprint 75 Bd", "RTTY", _HF5, ["RY"], "https://bartg.org.uk/", fields=[{"k": "nr"}], sent="{NR}",
       mult=_BARTG),
    _t("sartg-ww", "SARTG WW RTTY", "RTTY", _HF5, ["RY"], "https://www.sartg.com/", cabrillo="SARTG-RTTY",
       points=_pts(5, 10, 15), mult=[_m("dxcc"), _m("area", only=_AREAS)]),
    _t("sartg-ny", "SARTG New Year RTTY", "RTTY", ["80m", "40m"], ["RY"], "https://www.sartg.com/", cabrillo="SARTG-NY-RTTY",
       fields=_NR + [{"k": "text", "opt": True, "label": "NAME"}], sent="{RST} {NR} {NAME}",
       mult=[_m("dxcc", skip=_SCAND), _m("area", only=_SCAND)]),
    _t("ea-rtty", "EA RTTY", "RTTY", _HF5, ["RY"], "https://concursos.ure.es/en/eartty/bases/", cabrillo="EARTTY",
       **_or("state"), points=[{"if": {"dxcc": _EA}, "p": 3}, {"p": 1}],
       mult=[_m("dxcc"), _m("state", only=_EA), _m("area", only=_AREAS)]),
    _t("jarts", "JARL WW RTTY (JARTS)", "RTTY", _HF5, ["RY"], "https://www.jarl.org/", cabrillo="JARTS-WW-RTTY",
       fields=[_RST, {"k": "text", "label": "AGE"}], sent="{RST} {AGE}", points=_pts(2, 2, 3),
       mult=[_m("dxcc", skip=_AREAS), _m("area", only=_AREAS)]),
    _t("ok-rtty", "OK DX RTTY", "RTTY", _HF5, ["RY"], "https://okrtty.crk.cz/", cabrillo="OK-DX-RTTY",
       fields=[_RST, {"k": "zone"}], sent="{RST} {ZONE}", points=_low(["80m", "40m"], 3, 3, 6) + _pts(1, 1, 2),
       mult=[_m("dxcc"), _m("call", only=["OK"])]),
    _t("xe-rtty", "Mexico RTTY (XE)", "RTTY", _HF5, ["RY"], "https://rtty.fmre.mx/", **_or("state"),
       points=_pts(2, 3, 3, {"if": {"dxcc": ["XE"]}, "p": 4}), mult=[_m("dxcc"), _m("state", only=["XE"])]),
    _t("darc-rtty", "DARC RTTY Short", "RTTY", ["80m", "40m"], ["RY"], "https://www.darc.de/", **_or("state", "DOK"),
       mult=[_m("state", only=["DL"], **{"not": ["NM"]}), _m("wpx")]),
    _t("wae-rtty", "WAE DX RTTY", "RTTY", _HF5, ["RY"], "https://www.darc.de/der-club/referate/conteste/wae-dx-contest/en/",
       cabrillo="DARC-WAEDC-RTTY", approx=1, nozero=1, points=[{"p": 1}],
       mult=[_m("dxcc", skip=_WAREAS, w={"80m": 4, "40m": 3, "20m": 2, "15m": 2, "10m": 2}),
             _m("area", only=_WAREAS, w={"80m": 4, "40m": 3, "20m": 2, "15m": 2, "10m": 2})]),
    _t("igry-rtty", "IG-RY WW RTTY", "RTTY", _HF5, ["RY"], "https://www.ig-ry.de/ig-ry-ww-contest",
       fields=[_RST, {"k": "text", "label": "YEAR"}], sent="{RST} {YEAR}", mult=[_m("text")]),
    _t("yb-rtty", "YB DX RTTY", "RTTY", _HF5, ["RY"], "https://rtty.ybdxcontest.com/", approx=1,
       points=_pts(1, 2, 3, {"if": {"dxcc": ["YB"]}, "p": 10}), mult=[_m("dxcc"), _m("wpx", only=["YB"])]),
    _t("rus-rtty", "Russian WW RTTY", "RTTY", _HF5, ["RY"], "https://www.contest.ru/russian-ww-rtty-contest-rules-en/", approx=1,
       **_or("state"), points=_pts(2, 3, 5, {"if": {"dxcc": _RUS}, "p": 10}), mult=[_m("dxcc"), _m("state", only=_RUS)]),
    _t("naqp-rtty", "NAQP RTTY", "RTTY", _HF5, ["RY"], "https://ncjweb.com/NAQP-Rules.pdf", "", cabrillo="NAQP-RTTY", **_NAQP),
    _t("na-sprint-rtty", "NA Sprint RTTY", "RTTY", ["80m", "40m", "20m"], ["RY"], "https://ncjweb.com/Sprint-Rules.pdf",
       cabrillo="NA-SPRINT-RTTY", nozero=1, sent="{NR} {NAME} DX",
       fields=[{"k": "nr"}, {"k": "text", "label": "NAME"}, {"k": "state", "opt": True}],
       points=[{"if": {"cont": ["NA"]}, "p": 1}, {"if": {"dxcc": ["KH6"]}, "p": 1}, {"p": 0}],
       mult=[_m("state", "once", only=["K", "VE", "KL", "KH6"]), _m("dxcc", "once", only=["@NA"], skip=["K", "VE", "KL"])]),
    _t("volta-rtty", "VOLTA WW RTTY", "RTTY", _HF5, ["RY"], "https://www.contestvolta.it/rules.pdf", approx=1, nozero=1,
       fields=_NR + [{"k": "zone"}], sent="{RST} {NR} {ZONE}", points=_pts(0, 1, 1),
       mult=[_m("dxcc", skip=_AREAS + ["ZL"]), _m("area", only=_AREAS + ["ZL"])]),
    _t("makrothen", "MAKROTHEN RTTY", "RTTY", _HF5, ["RY"], "https://www.pl259.org/makrothen/makrothen-rules/", "", approx=1,
       fields=_LOC, sent="{LOC}", loc_min=4, km_grid=4, points=[{"km": "round"}]),

    # ── PSK, FT8/FT4 and mixed digital ────────────────────────────────
    _t("ww-digi", "WW Digi DX (FT8/FT4)", "DIGI", _HF, ["DG"], "https://ww-digi.com/", cabrillo="WW-DIGI", rgrid=1, fields=_LOC, sent="{LOC}",
       loc_min=4, km_grid=4, points=[{"km": "per", "step": 3000}], mult=[_m("grid2")]),
    _t("arrl-digi", "ARRL Digital", "DIGI", _HF + ["6m"], ["DG"], "https://www.arrl.org/arrl-digital-contest", cabrillo="ARRL-DIGI", rgrid=1,
       fields=_LOC, sent="{LOC}", loc_min=4, km_grid=4, points=[{"km": "up", "step": 500}]),
    _t("ft-roundup", "FT Roundup", "DIGI", _HF5, ["DG"], "https://www.rttycontesting.com/ft-roundup/", **_or("state"),
       mult=[_m("state", "once", only=_USCA), _m("dxcc", "once", skip=_USCA)]),
    _t("eu-psk", "EU PSK DX (EPC)", "DIGI", _HF, ["DG"], "", "", cabrillo="EU-PSK-DX", approx=1,
       fields=[_RST, {"k": "nr", "opt": True}, {"k": "state", "opt": True, "label": "EU AREA"}], one=["nr", "state"],
       sent="{RST} {EUAREA}", points=_pts(1, 2, 3), mult=[_m("dxcc"), _m("state", only=["@EU"])]),
    _t("ea-psk63", "EA PSK63", "DIGI", _HF5, ["DG"], "https://concursos.ure.es/en/eapsk63/bases/", cabrillo="EA-PSK", **_or("state"),
       points=[{"if": {"dxcc": _EA}, "p": 3}, {"p": 1}], mult=[_m("dxcc"), _m("state", only=_EA), _m("area", only=_AREAS)]),
    _t("uba-psk63", "UBA PSK63 Prefix", "DIGI", _HF5, ["DG"], "https://www.uba.be/", nozero=1, **_or("state", "UBA"),
       points=[{"if": {"dxcc": _RUS + ["EU"]}, "p": 0}, {"p": 1}], mult=[_m("wpx"), _m("state", only=["ON"], **{"not": ["XXX"]})]),
    _t("bartg-psk63", "BARTG Sprint PSK63", "DIGI", _HF5, ["DG"], "https://bartg.org.uk/", fields=[{"k": "nr"}], sent="{NR}", mult=_BARTG),
    _t("pskfest", "PODXS 070 PSKFest", "DIGI", _HF, ["DG"], "https://www.podxs070.com/", fields=[{"k": "state", "label": "S/P/C"}],
       sent="SP", mult=[_m("state", "once")]),
    _t("pdc", "PRO Digi (PDC)", "DIGI", _HF5, ["RY", "DG"], "https://proradiocontestclub.com/PDC%20Rules.html", approx=1,
       points=_pts(1, 2, 2), mult=[_m("wpx", skip=["SP"])], dupe="bandmode"),
    _t("paccdigi", "PACCdigi", "DIGI", _HF, ["RY", "DG"], "https://www.veron.nl/", **_or("state"), dupe="bandmode",
       points=[{"if": {"dxcc": ["PA"]}, "p": 3}, {"p": 1}], mult=[_m("state", "bandmode", only=["PA"])]),
    _t("trc-digi", "TRC Digi", "DIGI", _HF, ["RY"], "https://trcdx.org/rules-trc-digi/", cabrillo="TRC-DIGI",
       fields=_NR + [{"k": "text", "opt": True, "label": "TRC"}],
       points=[{"if": {"has": "text"}, "p": 10}, {"if": {"same_cont": True}, "p": 1}, {"p": 2}],
       mult=[_m("dxcc"), _m("dxcc", has="text")]),
    *[_t(i, n, "DIGI", _HF, m, "https://www.rdrclub.ru/", cabrillo=c, **_or("state"), dupe="bandmode", approx=1,
         points=_low(["160m", "80m", "40m"], 2, 6, 10) + _pts(1, 3, 5),
         mult=[_m("dxcc", "bandmode"), _m("state", "bandmode", only=_RUS)])
      for i, n, m, c in (("rus-digi", "Russian WW Digital", ["RY", "DG"], "RUS-WW-DIGI"),
                         ("rus-mm", "Russian WW MultiMode", ["CW", "PH", "RY", "DG"], "RUS-WW-MM"))],

    # ── HF, world ─────────────────────────────────────────────────────
    *_two("cq-ww", "CQ WW DX", "HF", _HF, "https://cqww.com/", "CQ-WW", approx=1, fields=[_RST, {"k": "zone"}], sent="{RST} {ZONE}",
          points=_pts(0, 1, 3), mult=[_m("zone"), _m("dxcc")]),
    *_two("cq-wpx", "CQ WPX", "HF", _HF, "https://cqwpx.com/", "CQ-WPX", mult=[_m("wpx", "once")],
          points=[{"if": {"same_dxcc": True}, "p": 1}] + _low(["160m", "80m", "40m"], 1, 2, 6) + _pts(1, 1, 3)),
    *_two("cq-160", "CQ 160 m", "HF", ["160m"], "https://cq160.com/", "CQ-160", approx=1, sent="{RST} {ZONE}",
          fields=[_RST, {"k": "zone", "opt": True}, {"k": "state", "opt": True}], one=["zone", "state"], points=_pts(2, 5, 10),
          mult=[_m("dxcc", "once", skip=_USCA), _m("state", "once", only=_USCA)]),
    _t("iaru-hf", "IARU HF Championship", "HF", _HF, ["CW", "PH"], "https://www.arrl.org/iaru-hf-world-championship", cabrillo="IARU-HF",
       fields=[_RST, {"k": "itu", "label": "ITU / HQ"}], sent="{RST} {ITU}", dupe="bandmode",
       points=[{"if": {"hq": True}, "p": 1}, {"if": {"same_itu": True}, "p": 1}, {"if": {"same_cont": True}, "p": 3}, {"p": 5}],
       mult=[_m("itu")]),
    *_two("arrl-dx", "ARRL DX", "HF", _HF, "https://www.arrl.org/arrl-dx", "ARRL-DX", nozero=1, fields=[_RST, {"k": "state"}],
          sent="{RST} {POWER}", points=[{"if": {"dxcc": _USCA}, "p": 3}, {"p": 0}], mult=[_m("state")]),
    _t("arrl-10", "ARRL 10 m", "HF", ["10m"], ["CW", "PH"], "https://www.arrl.org/10-meter", cabrillo="ARRL-10", **_or("state"),
       dupe="bandmode", points=[{"if": {"mode": ["CW"]}, "p": 4}, {"p": 2}],
       mult=[_m("dxcc", "bandmode", skip=["K", "VE", "XE", "KL", "KH6"]),
             _m("state", "bandmode", only=["K", "VE", "XE", "KL", "KH6"])]),
    _t("arrl-160", "ARRL 160 m", "HF", ["160m"], ["CW"], "https://www.arrl.org/160-meter", cabrillo="ARRL-160", nozero=1,
       fields=[_RST, {"k": "state"}], sent="{RST}", points=[{"if": {"dxcc": ["K", "VE", "KL", "KH6", "KP2", "KP4"]}, "p": 5}, {"p": 0}],
       mult=[_m("state", "once")]),
    *_two("wae", "WAE DX", "HF", _HF5, "https://www.darc.de/der-club/referate/conteste/wae-dx-contest/en/", "DARC-WAEDC", approx=1,
          nozero=1, points=[{"if": {"cont": ["EU"]}, "p": 0}, {"p": 1}],
          mult=[_m("dxcc", skip=_WAREAS, w={"80m": 4, "40m": 3, "20m": 2, "15m": 2, "10m": 2}),
                _m("area", only=_WAREAS, w={"80m": 4, "40m": 3, "20m": 2, "15m": 2, "10m": 2})]),
    _t("eu-hf", "EU HF Championship", "HF", _HF, ["CW", "PH"], "https://euhf.s5cc.eu/euhfc_rules/", "", nozero=1, dupe="bandmode",
       fields=[_RST, {"k": "text", "label": "YEAR"}], sent="{RST} {YEAR}", points=[{"if": {"cont": ["EU"]}, "p": 1}, {"p": 0}],
       mult=[_m("text")]),
    _t("rdxc", "Russian DX", "HF", _HF, ["CW", "PH"], "https://www.rdxc.org/", cabrillo="RDXC", approx=1, **_or("state"), dupe="bandmode",
       points=_pts(2, 3, 5, {"if": {"dxcc": _RUS}, "p": 10}), mult=[_m("dxcc"), _m("state", only=_RUS)]),
    *_two("ok-om", "OK/OM DX", "HF", _HF, "https://okomdx.crk.cz/", "OK-OM-DX", approx=1, **_or("state"),
          points=_pts(1, 3, 5, {"if": {"dxcc": ["OK", "OM"]}, "p": 10}), mult=[_m("dxcc"), _m("state", only=["OK", "OM"])]),
    _t("ha-dx", "HA-DX", "HF", _HF, ["CW", "PH"], "http://www.ha-dx.com/", cabrillo="HA-DX", tri="SO3BAND", approx=1, **_or("state"), dupe="bandmode",
       points=_pts(2, 2, 5, {"if": {"dxcc": ["HA"]}, "p": 10}), mult=[_m("dxcc", skip=["HA"]), _m("state", only=["HA"])]),
    *_two("uba-dx", "UBA DX", "HF", _HF5, "https://www.uba.be/", "UBA-DX", approx=1, nozero=1, **_or("state", "UBA"),
          points=[{"if": {"dxcc": _RUS + ["EU"]}, "p": 0}, {"if": {"dxcc": ["ON"]}, "p": 10}, {"if": {"dxcc": _EUNION}, "p": 3}, {"p": 1}],
          mult=[_m("state", only=["ON"], **{"not": ["XXX"]}), _m("wpx", only=["ON"]), _m("dxcc", only=_EUNION)]),
    _t("yo-dx", "YO DX HF", "HF", _HF5, ["CW", "PH"], "https://www.yodx.ro/", cabrillo="YO-DX-HF", **_or("state"), dupe="bandmode",
       points=_pts(1, 2, 4, {"if": {"dxcc": ["YO"]}, "p": 8}), mult=[_m("dxcc"), _m("state", only=["YO"])]),
    _t("lz-dx", "LZ DX", "HF", _HF5, ["CW", "PH"], "http://lzdx.bfra.bg/", cabrillo="LZ-DX", dupe="bandmode",
       fields=[_RST, {"k": "itu", "opt": True}, {"k": "state", "opt": True}], one=["itu", "state"], sent="{RST} {ITU}",
       points=[{"if": {"dxcc": ["LZ"]}, "p": 10}, {"if": {"same_cont": True}, "p": 1}, {"p": 3}],
       mult=[_m("itu"), _m("state", only=["LZ"])]),
    *_two("sac", "Scandinavian Activity (SAC)", "HF", _HF5, "https://www.sactest.net/", "SAC", nozero=1,
          points=[{"if": {"dxcc": _SCAND}, "p": 1}, {"p": 0}], mult=[_m("area")]),
    _t("wag", "Worked All Germany (WAG)", "HF", _HF5, ["CW", "PH"], "https://www.darc.de/", cabrillo="WAG", nozero=1, dupe="bandmode",
       fields=[_RST, {"k": "state", "label": "DOK"}], points=[{"if": {"dxcc": ["DL"]}, "p": 3}, {"p": 0}],
       mult=[_m("state", "bandmode", cut=1, **{"not": ["NM"]})]),
    _t("ur-dx", "Ukrainian DX", "HF", _HF, ["CW", "PH"], "https://urdxc.org/", approx=1, **_or("state"), dupe="bandmode",
       points=_pts(1, 2, 3, {"if": {"dxcc": ["UR"]}, "p": 10}), mult=[_m("dxcc"), _m("state", only=["UR"])]),
    _t("ari-dx", "ARI DX", "HF", _HF, ["CW", "PH", "RY"], "https://www.ari.it/", "", cabrillo="ARI-DX", approx=1, **_or("state"),
       dupe="bandmode", points=_pts(0, 1, 3, {"if": {"dxcc": ["I", "IS"]}, "p": 10}),
       mult=[_m("dxcc", skip=["I", "IS"]), _m("state", only=["I", "IS"])]),

    # ── HF, Polish ────────────────────────────────────────────────────
    _t("sp-dx", "SP DX Contest", "HF-PL", _HF, ["CW", "PH"], "https://spdxcontest.pzk.org.pl/", cabrillo="SPDX", cab2=1, sent="{RST} {WOJ}",
       points=[{"if": {"dxcc": ["SP"]}, "p": 0}, {"if": {"cont": ["EU"]}, "p": 1}, {"p": 3}], nozero=1, dupe="bandmode",
       mult=[_m("dxcc", skip=["SP"])]),
    _t("sp-dx-rtty", "SP DX RTTY", "HF-PL", _HF5, ["RY"], "http://pkrvg.org/", **_or("state", "POWIAT"), sent="{RST} {POWIAT}", nozero=1,
       points=_pts(2, 5, 10, {"if": {"dxcc": _RUS + ["EU"]}, "p": 0}),
       mult=[_m("dxcc"), _m("state", only=["SP"]), _m("cont", "once", f=1)]),

    # ── VHF and up, Polish ────────────────────────────────────────────
    *[_t(f"spac-{b}", f"SPAC {n}", "VHF-PL", [b], ["CW", "PH"], _PK_URL, **_SPAC)
      for b, n in (("6m", "50 MHz"), ("4m", "70 MHz"), ("2m", "144 MHz"), ("70cm", "432 MHz"), ("23cm", "1,3 GHz"))],
    _t("spac-shf", "SPAC 2,3 GHz +", "VHF-PL", _UHF[2:], ["CW", "PH"], _PK_URL, **_SPAC,
       km_factor={"13cm": 2, "9cm": 3, "6cm": 4, "3cm": 5, "1.2cm": 6, "6mm": 7, "4mm": 8, "2.5mm": 9, "2mm": 10, "1mm": 11}),
    *[_t(f"subreg-{i}", f"{n} Próby Subregionalne", "VHF-PL", _VHF + _UHF[1:], ["CW", "PH"], _PK_URL,
         en=f"Polish VHF Subregional {n}", **_R1, km_factor=_MM)
      for i, n in ((1, "I"), (2, "II"), (3, "III"))],
    _t("sp6lb", "Zawody Letnie im. SP6LB", "VHF-PL", _VHF + _UHF[1:], ["CW", "PH"], _PK_URL,
       en="SP6LB Memorial VHF Contest", **_R1, km_factor=_MM),

    # ── VHF and up, international ─────────────────────────────────────
    _t("r1-vhf", "IARU R1 VHF 145 MHz", "VHF", ["2m"], ["CW", "PH"], _R1_URL, **_R1),
    _t("r1-uhf", "IARU R1 UHF / SHF", "VHF", _UHF, ["CW", "PH"], _R1_URL, **_R1, km_factor=_MM),
    _t("r1-50", "IARU R1 50 MHz CW/SSB", "VHF", ["6m"], ["CW", "PH"], _R1_URL, **{**_R1, "loc_min": 4}),
    _t("r1-70", "IARU R1 70 MHz CW/SSB", "VHF", ["4m"], ["CW", "PH"], _R1_URL, **_R1),
    *[_t(f"r1-mgm-{f}", f"IARU R1 {f} MHz MGM", "VHF", [b], ["DG"], _R1_URL, fields=[_RST, {"k": "loc"}], sent="{RST} {LOC}", loc_min=4,
         km_grid=4, points=[{"if": {"same_sq": True}, "p": 50}, {"km": "plus1"}], mult=[_m("grid4")], total="band", dupe_suffix=True)
      for f, b in ((50, "6m"), (70, "4m"))],
    _t("marconi", "Marconi Memorial VHF", "VHF", ["2m"], ["CW"], _PK_URL, **_R1),
    _t("agcw-vhf", "AGCW VHF/UHF", "VHF", _VHF, ["CW"], "https://www.agcw.de/contest/vhf-uhf/",
       **{**_R1, "fields": [_RST, {"k": "nr"}, {"k": "text", "label": "CLASS"}, {"k": "loc"}], "sent": "{RST} {NR}/{CLASS}/{LOC}"}),
    _t("dur-ghz", "DUR GHz Activity", "VHF", _UHF[1:], ["CW", "PH"], "https://dl0tud.tu-dresden.de/", approx=1,
       **{**_R1, "total": "all"}, km_factor={"13cm": 2, "9cm": 3, "6cm": 3, "3cm": 3, "1.2cm": 5, "6mm": 10, "4mm": 10, "2.5mm": 15,
                                              "2mm": 15, "1mm": 20}),
    _t("ft8-activity", "VHF-UHF FT8 Activity", "VHF", _VHF + ["23cm"], ["DG"], "https://www.ft8activity.eu/", "", approx=1,
       fields=_LOC, sent="{LOC}", loc_min=4, km_grid=4, points=[{"km": "plus1"}], bonus=[_m("grid4", p=500)], total="band", dupe_suffix=True),
    _t("cq-vhf", "CQ WW VHF", "VHF", ["6m", "2m"], ["CW", "PH", "DG"], "https://cqww-vhf.com/", cabrillo="CQ-VHF", rgrid=1, fields=_LOC, sent="{LOC}",
       loc_min=4, points=[{"if": {"band": ["6m"]}, "p": 1}, {"p": 2}], mult=[_m("grid4")]),

    # ── moonbounce and meteor scatter ─────────────────────────────────
    _t("dubus-eme", "European EME (DUBUS/REF)", "EME", ["2m"] + _UHF[:9], ["CW", "PH"], "http://www.marsport.org.uk/dubus/eme.htm",
       fields=[_RST], sent="{RST}", points=[{"p": 100}], mult=[_m("wpx")], total="band"),
    _t("arrl-eme", "ARRL EME", "EME", ["6m", "2m"] + _UHF, ["CW", "PH", "DG"], "https://www.arrl.org/eme-contest", cabrillo="ARRL-EME",
       fields=_LOC, sent="{LOC}", loc_min=4, points=[{"p": 100}], mult=[_m("grid4")]),
    _t("ari-eme", "ARI EME", "EME", ["2m"] + _UHF, ["CW", "PH", "DG"], "https://www.ari.it/", approx=1, fields=[_RST], sent="{RST}",
       points=[{"if": {"mode": ["CW", "PH"]}, "p": 4}, {"p": 1}], mult=[_m("call", only=["I", "IS"])], total="band"),
    _t("sp-eme", "Polish EME (SP0KKM)", "EME", ["23cm", "3cm"], ["CW", "PH", "DG"], "https://sp0kkm.pl/", approx=1,
       fields=[_RST, {"k": "loc", "opt": True}], sent="{RST}",
       points=[{"if": {**({"dxcc": ["SP"]} if sp else {}), **({"band": ["3cm"]} if x3 else {}), **({"mode": [m]} if m else {})},
                "p": (p + sp) * (2 if x3 else 1)}
               for sp in (100, 0) for x3 in (1, 0) for m, p in (("DG", 100), ("PH", 200), ("CW", 150))]),
    _t("bcc-ms", "BCC Meteor Scatter", "EME", ["2m"], ["CW", "DG"], "https://www.bavarian-contest-club.de/", approx=1, fields=[_RST],
       sent="{RST}", points=[{"if": {"mode": ["CW"]}, "p": 2}, {"p": 1}], mult=[_m("wpx", "once")], dupe="bandmode"),
]
