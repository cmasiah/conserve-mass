"""What a planet's command center can carry, what a colony uses of it, and a colony as the
text EVE's planet template import reads."""
from __future__ import annotations

import json
import math

# CPU (tf) and powergrid (MW) a command center gives at each upgrade level.
CENTER = ((1675, 6000), (7057, 9000), (12_136, 12_000), (17_215, 15_000), (21_315, 17_000), (25_415, 19_000))
HEAD = (110, 550)                       # each extractor head
LINK = ((15, 0.2, 1.4), (10, 0.15, 1.2))      # CPU and power: to lay one, each km, times this a link level
# What each structure takes. CCP's own figures come with the static data and go first (sde.PI_KEY).
LOADS = {"extractor": (400, 2600), "launchpad": (3600, 700), "storage": (500, 700),
         "basic": (200, 800), "advanced": (500, 700), "high": (1100, 400)}
NEAR_KM = 10                            # a link between structures set side by side


def link_load(km: float, level: int = 0) -> tuple[int, int]:
    """(CPU, power) of one link, each rounded up as EVE does."""
    return tuple(math.ceil(round((base + each * km) * up ** level, 6)) for base, each, up in LINK)      # type: ignore[return-value]


def factory_kind(name: str) -> str:
    n = (name or "").lower()
    return "high" if "high" in n else "advanced" if "advanced" in n else "basic"


def km_between(a: list[float], b: list[float], radius_km: float) -> float:
    """Over the surface. ESI gives a pin's angle from the pole first, then around."""
    c = math.cos(a[0]) * math.cos(b[0]) + math.sin(a[0]) * math.sin(b[0]) * math.cos(a[1] - b[1])
    return radius_km * math.acos(max(-1.0, min(1.0, c)))


def load(pins: list[dict], links: list[list], level: int, radius_m: float | None, kinds: dict[int, str],
         known: dict[int, tuple[float, float]]) -> dict | None:
    """What a colony uses of its command center: {cpu, cpu_max, pg, pg_max (and both in %), room:
    {"heads": how many more fit, "basic": ..., "advanced": ...}}. kinds: {structure type: kind, factories by
    their own}. known: {structure type: (CPU, power)} from CCP. None when a pin or the planet's
    size is not known: no half figure."""
    if not radius_m or not 0 <= level < len(CENTER):
        return None
    cpu = pg = 0.0
    at = {}
    for p in pins:
        at[p.get("pin_id")] = p.get("at")
        kind = kinds.get(p.get("type_id"))
        if kind == "command":
            continue
        one = known.get(p.get("type_id")) or LOADS.get(kind or "")
        if not one:
            return None
        heads = p.get("heads") or 0
        cpu += one[0] + heads * HEAD[0]
        pg += one[1] + heads * HEAD[1]
    for a, b, lv in links:
        if not at.get(a) or not at.get(b):
            return None
        c, w = link_load(km_between(at[a], at[b], radius_m / 1000), lv or 0)
        cpu += c
        pg += w
    cpu_max, pg_max = CENTER[level]
    c0, w0 = link_load(NEAR_KM)
    room = {k: max(0, int(min((cpu_max - cpu) // (LOADS[k][0] + c0), (pg_max - pg) // (LOADS[k][1] + w0)))) for k in ("basic", "advanced")}
    room["heads"] = max(0, int(min((cpu_max - cpu) // HEAD[0], (pg_max - pg) // HEAD[1])))
    return {"cpu": round(cpu), "cpu_max": cpu_max, "cpu_pct": round(cpu * 100 / cpu_max), "pg": round(pg), "pg_max": pg_max,
            "pg_pct": round(pg * 100 / pg_max), "room": room}


def factories(tier: int, m3_h: float, days: float, level: int = 5) -> tuple[int, int]:
    """(factories, storage facilities) the most a planet holds beside one launchpad, when what
    the factories take (m3_h each, an hour) has to lie there for this many days between visits."""
    cpu_max, pg_max = CENTER[max(0, min(level, 5))]
    one = LOADS["high" if tier == 4 else "advanced" if tier in (2, 3) else "basic"]
    c0, w0 = link_load(NEAR_KM)
    best = (0, 0)
    for n in range(1, 80):
        stores = max(0, math.ceil((m3_h * n * 24 * days - 10_000) / 12_000))
        cpu = LOADS["launchpad"][0] + n * (one[0] + c0) + stores * (LOADS["storage"][0] + c0)
        pg = LOADS["launchpad"][1] + n * (one[1] + w0) + stores * (LOADS["storage"][1] + w0)
        if cpu > cpu_max or pg > pg_max:
            break
        best = (n, stores)
    return best


def template(pins: list[dict], layout: dict, level: int, radius_m: float | None, planet_type_id: int, name: str,
             sch: dict[int, dict], command: set[int]) -> str | None:
    """A colony as a planet template: the text EVE writes when you save one. Pins are numbered
    from one, the command center left out (EVE places that itself). None when something
    runs through the command center, or the layout is not fully known."""
    mine = [p for p in pins if p.get("type_id") not in command]
    num = {p["pin_id"]: i + 1 for i, p in enumerate(mine)}
    if not radius_m or not mine or any(not p.get("at") for p in mine):
        return None
    centers = {p["pin_id"] for p in pins if p.get("type_id") in command}
    out_pins = []
    for p in mine:
        made = (sch.get(p["schematic_id"]) or {}).get("out") if p.get("schematic_id") else p.get("product_type_id")
        if p.get("schematic_id") and not made:
            return None
        out_pins.append({"H": p.get("heads") or 0, "La": round(p["at"][0], 5), "Lo": round(p["at"][1], 5), "S": made, "T": p["type_id"]})
    links = [{"D": num[b], "Lv": lv or 0, "S": num[a]} for a, b, lv in layout.get("links") or [] if a in num and b in num]
    routes = []
    for src, dst, tid, qty, *way in layout.get("routes") or []:
        path = [src, *[w for w in (way[0] if way else []) if w not in (src, dst)], dst]
        if src in centers or dst in centers:
            continue                                     # (your own stock in the command center: no part of a setup)
        if any(x not in num for x in path):
            return None
        routes.append({"P": [num[x] for x in path], "Q": int(qty or 0), "T": tid})
    return json.dumps({"CmdCtrLv": level, "Cmt": name, "Diam": round(radius_m * 2 / 1000, 1), "L": links, "P": out_pins,
                       "Pln": planet_type_id, "R": routes})
