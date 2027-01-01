"""Planetary Interaction: what each colony is doing, read from the pins ESI gave us.

Per colony: its extractors (what they pull, how many heads, how much an hour, when they end),
its factories (what they make and whether the cycle is still running), its storage (how full)
and one overall state, so the page can colour what needs a hand first.
Nothing here is fetched at page time; the sync stores the pins and the schematic names.
"""
from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timedelta
from functools import lru_cache

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.esi import client as esi
from app.models import (MapSystem, PiColony, PiDay, PiSample, PiScan, PiVisit, SdeGroup, SdePlanet, SdeType, Setting,
                        WalletJournal)

log = logging.getLogger(__name__)

SCHEMATICS_KEY = "pi:schematics"          # {schematic_id: {"name", "cycle"}}
SOON = timedelta(hours=4)                 # an extractor ending inside this is amber, and is what Discord warns of
# m3 a structure holds; anything not listed has no storage of its own
CAPACITY = {"launchpad": 10_000.0, "storage": 12_000.0, "command": 500.0, "spaceport": 10_000.0}
# EVE type ids of the planet classes (CCP's image server has an icon for each)
PLANET_TYPE_ID = {"temperate": 11, "ice": 12, "gas": 13, "oceanic": 2014, "lava": 2015, "barren": 2016, "storm": 2017, "plasma": 2063}
PLANET_TYPES = ("barren", "gas", "ice", "lava", "oceanic", "plasma", "storm", "temperate")


# What each basic factory turns into its P1, by name: one raw each, 6,000 units an hour a factory.
RAW_OF = {"Water": "Aqueous Liquids", "Industrial Fibers": "Autotrophs", "Reactive Metals": "Base Metals",
          "Biofuels": "Carbon Compounds", "Proteins": "Complex Organisms", "Silicon": "Felsic Magma",
          "Toxic Metals": "Heavy Metals", "Electrolytes": "Ionic Solutions", "Bacteria": "Microorganisms",
          "Oxygen": "Noble Gas", "Precious Metals": "Noble Metals", "Chiral Structures": "Non-CS Crystals",
          "Biomass": "Planktic Colonies", "Oxidizing Compound": "Reactive Gas", "Plasmoids": "Suspended Plasma"}
RAW_PER_HOUR = 6000                       # raw one basic factory uses (3,000 a half-hour cycle)
RAW_PER_P1 = 150                          # raw in one unit of P1
P1_PER_P2 = 8                             # units of each P1 in one unit of P2
LOOK_AHEAD_H = 14 * 24                    # how far "stock lasts" looks


@lru_cache(maxsize=4096)
def program(base: int, cycle: int, cycles: int) -> tuple[int, ...]:
    """Units each cycle of an extractor program pulls, by CCP's published formula
    (developers.eveonline.com/docs/guides/pi). base is ESI's qty_per_cycle: what the deposit
    gives a quarter of an hour at the start, not what a cycle pulls. The yield falls as the
    program goes on, so a longer program pulls less an hour."""
    width = cycle / 900
    out = []
    for i in range(cycles):
        t = (i + 0.5) * width
        shift = base ** 0.7
        wave = max((math.cos(shift + t / 12) + math.cos(shift / 2 + t * 0.2) + math.cos(t * 0.5)) / 3, 0)
        out.append(int(width * base / (1 + t * 0.012) * (1 + 0.8 * wave)))
    return tuple(out)


def pull(pin: dict) -> dict | None:
    """One extractor's program: {start, end, cycle, units (each cycle), avg (an hour), total}."""
    start, end = _dt(pin.get("install_time")), _dt(pin.get("expiry_time"))
    cycle, base = pin.get("cycle_time") or 0, pin.get("qty_per_cycle") or 0
    if not (start and end and cycle and base) or end <= start:
        return None
    n = max(1, min(2000, round((end - start).total_seconds() / cycle)))
    units = program(int(base), int(cycle), n)
    return {"start": start, "end": end, "cycle": cycle, "units": units, "total": sum(units),
            "avg": sum(units) * 3600 / (n * cycle)}


def programs_ending(c: PiColony) -> list[datetime]:
    """When each of a colony's programs ends, without those left off on purpose: a program
    that had ended before the colony was last opened in game and was not started again."""
    seen = _aware(c.last_update)
    ends = [_dt(p["expiry_time"]) for p in json.loads(c.pins or "[]") if p.get("expiry_time") and p.get("product_type_id")]
    return [e for e in ends if e and not (seen and e <= seen)]


def raws(pins: list[dict], names: dict[int, str], sch: dict[int, dict], seen: datetime | None, now: datetime) -> list[dict]:
    """Each raw a colony pulls or uses:
      pull   units an hour, the average of the programs running now
      uses   units an hour its basic factories take when all of them run
      stock  units there now: what EVE last showed, plus what was pulled since, less what was used
      lasts  hours until the factories have less than half of what they need, from now
             (None: longer than two weeks). An estimate: it assumes nothing was taken off the
             planet and every basic factory is linked to its raw.
    A raw nothing on the planet uses has uses 0 and no lasts."""
    use: dict[str, float] = {}
    for p in pins:
        raw = RAW_OF.get((sch.get(p.get("schematic_id")) or {}).get("name") or "")
        if raw:
            use[raw] = use.get(raw, 0) + RAW_PER_HOUR
    progs: dict[str, list[dict]] = {}
    for p in pins:
        if p.get("product_type_id"):
            name = names.get(p["product_type_id"], str(p["product_type_id"]))
            progs.setdefault(name, [])
            one = pull(p)
            if one:
                progs[name].append(one)
    held: dict[str, float] = {}
    for p in pins:
        for i in p.get("contents") or []:
            n = names.get(i["type_id"], "")
            held[n] = held.get(n, 0) + i["amount"]
    t0 = min(seen or now, now)
    gone = min(60 * 24, int((now - t0).total_seconds() // 3600))      # whole hours since EVE last showed it
    out = []
    for name in sorted(set(use) | set(progs)):
        uses, mine = use.get(name, 0), progs.get(name, [])
        flow: dict[int, float] = {}                                    # hour from t0 -> units pulled in it
        for pr in mine:
            for i, n in enumerate(pr["units"]):
                at = (pr["start"] - t0).total_seconds() + (i + 1) * pr["cycle"]
                if at > 0:
                    flow[int(at // 3600)] = flow.get(int(at // 3600), 0) + n
        stock, dry = float(held.get(name, 0)), None
        stock_now = stock
        thin = 0.0                                                     # what the last hours were short of
        for h in range(gone + LOOK_AHEAD_H):
            if h == gone:
                stock_now = stock
            have = stock + flow.get(h, 0)
            took = min(uses, have)
            stock = have - took
            if h >= gone and uses:
                # (over four hours: a program with a long cycle delivers in lumps)
                thin = thin * 0.75 + (1 - took / uses) * 0.25
                if thin > 0.5 or (took < uses / 2 and not any(k > h for k in flow)):
                    dry = max(0, h - gone)
                    break
        live = [p for p in mine if p["end"] > now]
        rate = sum(p["avg"] for p in live)
        out.append({"name": name, "pull": rate, "uses": uses, "stock": stock_now, "lasts": dry if uses else None,
                    "live": bool(live), "pct": round(rate * 100 / uses) if uses else None})
    return out


def pin_kind(name: str, pin: dict) -> str:
    """extractor, factory, launchpad, storage, command, spaceport or other."""
    if pin.get("product_type_id"):
        return "extractor"
    if pin.get("schematic_id"):
        return "factory"
    n = (name or "").lower()
    for key in ("launchpad", "command", "spaceport"):
        if key in n:
            return key
    if "storage" in n:
        return "storage"
    return "other"


def _dt(v) -> datetime | None:
    from app.services.charinfo import _dt as parse
    return parse(v) if v else None


def schematics(db: Session) -> dict[int, dict]:
    row = db.get(Setting, SCHEMATICS_KEY)
    try:
        raw = json.loads(row.value) if row and row.value else {}
    except ValueError:
        raw = {}
    return {**{int(k): v for k, v in raw.items()}, **recipes(db)}


def _json_setting(db: Session, key: str) -> dict:
    row = db.get(Setting, key)
    try:
        return json.loads(row.value) if row and row.value else {}
    except ValueError:
        return {}


def recipes(db: Session) -> dict[int, dict]:
    """{schematic: {name, cycle, out, qty, in: {item: units}}} from CCP's static data; {} before
    its first import."""
    from app.services.sde import PI_KEY
    return {int(k): {**v, "in": {int(t): n for t, n in v["in"].items()}}
            for k, v in (_json_setting(db, PI_KEY).get("schematics") or {}).items()}


def all_goods(db: Session) -> set[int]:
    """Every good a planet can make, P1 to P4."""
    return {s["out"] for s in recipes(db).values()}


def levels(db: Session) -> dict[str, int]:
    """{name: 0 for a raw, 1 to 4 for the goods made of it}, of every planetary good."""
    sch = recipes(db).values()
    made = {s["out"] for s in sch}
    tier = {**{t: 0 for s in sch for t in s["in"] if t not in made}, **{t: n for t, n in tiers_of(db, made).items() if n}}
    return {n: tier[t] for t, n in db.execute(select(SdeType.type_id, SdeType.name).where(SdeType.type_id.in_(tier))) if n}


def schematic_ids(db: Session) -> set[int]:
    """Every factory schematic in the stored colonies."""
    return {p["schematic_id"] for c in db.scalars(select(PiColony))
            for p in json.loads(c.pins or "[]") if p.get("schematic_id")}


def missing_schematics(db: Session) -> set[int]:
    return schematic_ids(db) - set(schematics(db))


async def resolve_schematics_bg() -> None:
    """For the page: fetch names it couldn't show, after the response has gone."""
    from app.db import session_scope
    with session_scope() as db:
        await resolve_schematics(db, missing_schematics(db))


async def resolve_schematics(db: Session, ids: set[int]) -> None:
    """Name and cycle time of each factory schematic we haven't seen (public ESI, cached for good)."""
    have = schematics(db)
    todo = [i for i in ids if i and i not in have]
    if not todo:
        return
    for sid in todo:
        try:
            data = await esi.get(f"/universe/schematics/{sid}")
        except Exception as e:  # noqa: BLE001 — a missing name just shows the id
            log.info("Schematic %s not loaded: %s", sid, e)
            continue
        if data and data.get("schematic_name"):
            have[sid] = {"name": data["schematic_name"], "cycle": data.get("cycle_time") or 0}
    row = db.get(Setting, SCHEMATICS_KEY) or Setting(key=SCHEMATICS_KEY, value="")
    row.value = json.dumps(have)
    db.add(row)
    db.commit()


def _aware(v: datetime | None) -> datetime | None:
    from datetime import timezone
    return v.replace(tzinfo=timezone.utc) if v and v.tzinfo is None else v


def factory_running(cycle: int, started: datetime | None, now: datetime, seen: datetime | None, fed: bool) -> bool:
    """Is this factory cycling? EVE only refreshes a colony's details when you open it in game,
    so `last_cycle_start` can be days old. Mid-cycle now: running. Otherwise, if it was mid-cycle
    when EVE last saw the colony and the extractors are still feeding it, it is still cycling:
    a factory only counts as idle if it was already idle then."""
    if not (cycle and started):
        return False
    end = started + timedelta(seconds=cycle)
    if end > now:
        return True
    return bool(fed and seen and end > seen)


def _fed(pins: list[dict], raw: list[dict], now: datetime) -> bool:
    """Is something still coming to the factories: a program running, raw in stock, or (a planet
    that pulls nothing) goods you bring in."""
    if any((e := _dt(p.get("expiry_time"))) and e > now for p in pins if p.get("expiry_time")):
        return True
    return any(r["stock"] >= 3000 for r in raw if r["uses"]) if raw else True


def _supply(raw: list[dict], tier: int, made: int) -> float | None:
    """Units an hour of its finished product the raw allows, for a planet that makes one P1, or
    one P2 out of the two P1s it makes itself. None: another kind of planet, not worked out."""
    lines = [r for r in raw if r["uses"]]
    if made != 1 or tier not in (1, 2) or len(lines) != tier:
        return None
    p1 = [(r["uses"] if (r["lasts"] is None or r["lasts"] >= 24) else min(r["uses"], r["pull"])) / RAW_PER_P1 for r in lines]
    return p1[0] if tier == 1 else min(p1) / P1_PER_P2


def _bar(value: float, cap: float) -> int:
    return max(0, min(100, round(value / cap * 100))) if cap else 0


def colonies(db: Session, now: datetime, only: tuple[int, int] | None = None) -> dict[int, list[dict]]:
    """{character_id: [colony view]}, each colony with its extractors, factories and storage."""
    q = select(PiColony)
    if only:
        q = q.where(PiColony.character_id == only[0], PiColony.planet_id == only[1])
    rows = list(db.scalars(q))
    if not rows:
        return {}
    pins_by = {c: json.loads(c.pins or "[]") for c in rows}
    type_ids = {p.get(k) for ps in pins_by.values() for p in ps for k in ("type_id", "product_type_id")}
    type_ids |= {i["type_id"] for ps in pins_by.values() for p in ps for i in p.get("contents") or []}
    sde = {t.type_id: t for t in db.scalars(select(SdeType).where(SdeType.type_id.in_({t for t in type_ids if t})))}
    from app.services.assets import type_names
    names = type_names(db, {t for t in type_ids if t})
    for tid, t in sde.items():
        names.setdefault(tid, t.name)
    systems = {m.system_id: m for m in db.scalars(select(MapSystem).where(
        MapSystem.system_id.in_({c.solar_system_id for c in rows})))}
    sch = schematics(db)
    known = {i: str(n) for i, n in names.items()}
    ahead = {(c.character_id, c.planet_id): forecast(c) for c in rows}
    goods = {t for f in ahead.values() if f for t in (*f["made"], *f["need"])}
    from app.services import prices
    price, tiers = (prices.jita_buy(db, goods), tiers_of(db, goods)) if goods else ({}, {})
    names.update({t: n for t, n in db.execute(select(SdeType.type_id, SdeType.name).where(SdeType.type_id.in_(goods - set(names))))})
    known.update({t: str(names[t]) for t in goods if t in names})
    tax = _json_setting(db, TAX_KEY)
    sizes = {p.planet_id: p for p in db.scalars(select(SdePlanet).where(SdePlanet.planet_id.in_({c.planet_id for c in rows})))}
    numbers = {i: p.number for i, p in sizes.items()}
    sheet = {(s, n): t for s, n, t in db.execute(select(PiScan.system_id, PiScan.number, PiScan.tax).where(
        PiScan.system_id.in_({c.solar_system_id for c in rows}), PiScan.tax.is_not(None)))}
    out: dict[int, list[dict]] = {}
    for c in rows:
        ext, fac, store = [], [], []
        seen = _aware(c.last_update)
        raw = raws(pins_by[c], known, sch, seen, now)
        fed = _fed(pins_by[c], raw, now)
        fc = ahead[(c.character_id, c.planet_id)]
        k = _hour(c, now) if fc else 0
        rate, rate_from = tax_rate(tax, c.planet_id, c.solar_system_id, sheet.get((c.solar_system_id, numbers.get(c.planet_id))))
        halted = bool(fc and fc["stop"] is not None and k >= fc["stop"])
        if fc:                                    # played forward: every good the factories take, not raw alone
            by_name = {r["name"]: r for r in raw}
            raw = [{"name": n, "pull": by_name.get(n, {}).get("pull", 0), "uses": need, "stock": fc["stock"][t][k],
                    "lasts": max(0, fc["short"][t] - k) if t in fc["short"] else None, "live": by_name.get(n, {}).get("live", False),
                    "brought": tiers.get(t, 0) > 0, "pct": round(by_name.get(n, {}).get("pull", 0) * 100 / need)}
                   for t, need in fc["need"].items() if tiers.get(t, 0) == 0 or t in fc["brought"] for n in (known.get(t, str(t)),)]
        for p in pins_by[c]:
            kind = pin_kind(names.get(p.get("type_id"), ""), p)
            if kind == "extractor":
                end = _dt(p.get("expiry_time"))
                cycle = p.get("cycle_time") or 3600
                prog = pull(p)
                per_hour = prog["avg"] if prog else (p.get("qty_per_cycle") or 0) * 3600 / cycle
                left = (end - now) if end else None
                # ended before the colony was last opened, and not restarted then: off on purpose
                state = "off" if end is None or (seen and end <= seen and end <= now) else \
                    "stopped" if left is not None and left.total_seconds() <= 0 else \
                    "soon" if left is not None and left < SOON else "ok"
                total = ((end - _dt(p.get("install_time"))).total_seconds()
                         if end and p.get("install_time") else 0)
                ext.append({"product": names.get(p["product_type_id"], str(p["product_type_id"])),
                            "heads": p.get("heads") or 0, "per_hour": per_hour, "end": end, "left": left,
                            "total": prog["total"] if prog else 0,
                            "state": state, "pct": round(100 - left.total_seconds() / total * 100) if total and left
                            and left.total_seconds() > 0 else (100 if state in ("stopped", "off") else 0)})
            elif kind == "factory":
                s = sch.get(p["schematic_id"]) or {}
                cycle = s.get("cycle") or 0
                started = _dt(p.get("last_cycle_start"))
                running = factory_running(cycle, started, now, seen, fed) and not halted
                fac.append({"name": s.get("name") or "", "cycle": cycle,
                            "running": running, "known": bool(cycle and started)})
            elif kind in CAPACITY:
                vol = sum((sde[i["type_id"]].volume or 0) * i["amount"] for i in p.get("contents") or []
                          if i["type_id"] in sde)
                cap = CAPACITY[kind]
                inside = sorted(p.get("contents") or [], key=lambda x: -x["amount"])
                pct = fc["fill"][p["pin_id"]][k] if fc and p.get("pin_id") in fc["fill"] else _bar(vol, cap)
                store.append({"kind": kind, "used": vol, "cap": cap, "pct": pct,
                              "rows": [["Now", f"≈ {pct}%" if fc else f"{pct}%", ""], ["Last seen", f"{vol:,.0f} of {cap:,.0f} m³", ""],
                                       *([names.get(i["type_id"], str(i["type_id"])), f"{i['amount']:,}", ""] for i in inside)]})
        ext.sort(key=lambda e: (e["state"] == "off", e["end"] or now + timedelta(days=999)))
        # One line a raw: its extractor and what the factories need of it. A second extractor on
        # the same raw is a line of its own; a raw nothing pulls (stock only) comes last.
        need = {r["name"]: r for r in raw if r["uses"]}
        lines = [{"ext": e, "raw": need.pop(e["product"], None), "name": e["product"]} for e in ext]
        lines += [{"ext": None, "raw": r, "name": n} for n, r in need.items()]
        # The same schematic in several factories is one line with a count.
        groups: dict[str, dict] = {}
        for f in fac:
            g = groups.setdefault(f["name"], {"name": f["name"], "n": 0, "running": 0, "idle": 0})
            g["n"] += 1
            g["running"] += f["running"]
            g["idle"] += f["known"] and not f["running"]
        idle = sum(1 for f in fac if f["known"] and not f["running"])
        full = any(s["pct"] >= 99 for s in store if s["kind"] != "command") or bool(fc and fc["full"] is not None and fc["full"] <= k)
        first = ext[0] if ext and ext[0]["state"] != "off" else None
        # No program running and none that ran out behind your back: it works from what it has.
        ended = any(e["state"] == "stopped" for e in ext)              # ran out behind your back
        runs = None if not fc or fc["stop"] is None else max(0, fc["stop"] - k)      # hours until it makes nothing
        state = ("stopped" if (halted if fc else ended) else
                 "soon" if ended or (runs is not None and runs <= SOON.total_seconds() / 3600) else
                 "stock" if first is None else
                 "soon" if first["state"] == "soon" else "ok")
        silent = halted or bool(fac) and all(f["known"] and not f["running"] for f in fac)      # it makes nothing at all
        sysrow = systems.get(c.solar_system_id)
        out.setdefault(c.character_id, []).append({
            "colony": c, "system": (sysrow.name if sysrow else str(c.solar_system_id)) + (f" {roman(numbers[c.planet_id])}" if numbers.get(c.planet_id) else ""),
            "number": numbers.get(c.planet_id), "system_name": sysrow.name if sysrow else str(c.solar_system_id),
            "day": _day(fc, k, price, tiers, rate) if fc else None, "names": known, "tax": rate, "tax_from": rate_from,
            "tax_isk": {t: BASE_COST[tiers.get(t, 0)] * rate / 100 for t in fc["made"]} if fc else {},
            # hours until it costs you: when it stops making anything, or (not played forward) its program ends
            "due": (runs if runs is not None else 9999) if fc else (first["end"] - now).total_seconds() / 3600 if first else 9999,
            "radius": sizes[c.planet_id].radius if c.planet_id in sizes else None,
            "runs": runs, "ahead": fc is not None, "fc": fc, "k": k, "pins": pins_by[c], "price": price, "tiers": tiers, "loses": bool(fc and fc["full"] is not None and fc["full"] <= k + 24),
            "planet": c.planet_type if c.planet_type in PLANET_TYPES else "barren",
            "planet_id": PLANET_TYPE_ID.get(c.planet_type, 2016),
            "extractors": ext, "factories": fac, "fac_groups": sorted(groups.values(), key=lambda g: (g["name"] == "", g["name"])),
            "storage": store, "idle": idle, "full": full, "raws": raw, "lines": lines, "silent": silent,
            "raw_lasts": min((r["lasts"] for r in raw if r["lasts"] is not None), default=LOOK_AHEAD_H),
            "per_hour": sum(e["per_hour"] for e in ext if e["state"] in ("ok", "soon")), "heads": sum(e["heads"] for e in ext),
            "next_end": first["end"] if first else None, "state": state,
            "attention": state in ("stopped", "soon") or full or silent})
    for lst in out.values():
        lst.sort(key=lambda x: x["due"])
    return out


def totals(by_char: dict[int, list[dict]]) -> dict:
    cols = [c for lst in by_char.values() for c in lst]
    return {"colonies": len(cols), "stopped": sum(1 for c in cols if c["state"] == "stopped"),
            "soon": sum(1 for c in cols if c["state"] == "soon"),
            "idle": sum(c["idle"] for c in cols), "full": sum(1 for c in cols if c["full"]),
            "per_hour": sum(c["per_hour"] for c in cols), "heads": sum(c["heads"] for c in cols)}


# ------------------------------------------------------------------ forecast, visits and tax

BASE_COST = {0: 5, 1: 400, 2: 7200, 3: 60_000, 4: 1_200_000}      # what customs tax is a share of, by tier; imports pay half
TAX_KEY = "pi:tax"                    # {"set": {system: percent you typed}, "seen": {planet: percent the wallet shows}}
TAX_ASSUMED = 5.0
VISIT_WAIT = timedelta(hours=8)       # how long a visit waits for its customs tax to reach the wallet
CHECKED_ENOUGH = 10                   # visits before the forecast is called checked


def forecast_all(db: Session) -> int:
    """Play every colony forward that has not been since it was last read (one that changed, or
    all of them after CCP's data came in or the forecast itself changed). Returns how many."""
    from app.services import pi_sim
    from app.services.sde import PI_KEY
    sch = recipes(db)
    if not sch:
        return 0
    kinds = {int(k): (v[0], float(v[1])) for k, v in (_json_setting(db, PI_KEY).get("pins") or {}).items()}
    todo = [c for c in db.scalars(select(PiColony)) if c.layout and c.last_update
            and not (c.forecast or "").startswith(f'{{"v": {pi_sim.VERSION},') and c.forecast != f"none {pi_sim.VERSION}"]
    if not todo:
        return 0
    ids = {i["type_id"] for c in todo for p in json.loads(c.pins or "[]") for i in p.get("contents") or []}
    ids |= {t for s in sch.values() for t in (s["out"], *s["in"])}
    kit = {p["type_id"] for c in todo for p in json.loads(c.pins or "[]") if p.get("type_id")}
    for t, name in db.execute(select(SdeType.type_id, SdeType.name).where(SdeType.type_id.in_(kit))):
        if not kinds.get(t, ("", 0))[1]:                # CCP's data has no size for it: go by its name
            kind = pin_kind(name, {})
            if kind in CAPACITY:
                kinds[t] = (kind, CAPACITY[kind])
    volumes = {t: v or 0.0 for t, v in db.execute(select(SdeType.type_id, SdeType.volume).where(SdeType.type_id.in_(ids)))}
    for c in todo:
        seen = _aware(c.last_update)
        pins = json.loads(c.pins or "[]")
        for p in pins:
            if p.get("schematic_id") and p.get("last_cycle_start"):
                p["_began"] = (_dt(p["last_cycle_start"]) - seen).total_seconds()
        programs = {p["pin_id"]: pr for p in pins if p.get("product_type_id") and (pr := pull(p))}
        f = pi_sim.play(pins, json.loads(c.layout).get("routes") or [], sch, kinds, volumes, programs, seen)
        c.forecast = json.dumps(f) if f else f"none {pi_sim.VERSION}"
    db.flush()
    return len(todo)


def forecast(c: PiColony) -> dict | None:
    """A colony's stored forecast with items as numbers, or None."""
    if not (c.forecast or "").startswith("{"):
        return None
    f = json.loads(c.forecast)
    for k in ("made", "stock", "fill", "need", "short", "brought"):
        f[k] = {int(t): v for t, v in f[k].items()}
    return f


def _hour(c: PiColony, at: datetime) -> int:
    from app.services import pi_sim
    return max(0, min(pi_sim.HOURS, int((at - _aware(c.last_update)).total_seconds() // 3600)))


def note_visit(db: Session, was: PiColony, pins: list[dict], seen: datetime | None) -> None:
    """A colony was opened in game: put down what the forecast said beside what is there now.
    What it really made is known once the customs tax for the goods taken off is in the wallet
    (close_visits). Only planets with one finished product, seen again within the forecast."""
    f, before = forecast(was), _aware(was.last_update)
    seen = _aware(seen)
    if not f or not seen or not before or len(f["made"]) != 1 or not timedelta(hours=6) <= seen - before <= timedelta(days=14):
        return
    (t, made), = f["made"].items()
    key = (was.character_id, was.planet_id, seen)
    if db.get(PiVisit, key):
        return

    def there(ps: list[dict]) -> float:
        return float(sum(i["amount"] for p in ps for i in p.get("contents") or [] if i["type_id"] == t))
    db.add(PiVisit(character_id=was.character_id, planet_id=was.planet_id, seen_at=seen, before_at=before, type_id=t,
                   had=there(json.loads(was.pins or "[]")), forecast=made[_hour(was, seen)], remained=there(pins)))
    db.flush()


def _whole(lines: list[float], base: float, rate: float, batch: int) -> bool:
    """Every payment is a whole number of batches at this rate. Factories turn goods out in
    batches (5 P2, 20 P1), and that tells rates apart that plain units do not: 1,080 ISK is 5 P2
    at 3% and would be 3 P2 at 5%, which no planet ever has to send up."""
    each = base * rate / 100 * batch
    return all(abs(a / each - round(a / each)) <= 0.02 / batch and a >= each * 0.99 for a in lines)


def _export_rate(lines: list[float], base: float, about: float, known: float | None, batch: int = 1) -> float | None:
    """The tax rate (percent) at which every payment is a whole number of batches, the one that
    comes nearest to the units expected; the rate already known for the planet when that one
    fits well. Goods split by hand fit no batch: then whole units are enough."""
    def far(rate: float) -> float:
        return abs(math.log(sum(lines) / (base * rate / 100) / max(1.0, about)))
    for size in dict.fromkeys((batch, 1)):
        if known and _whole(lines, base, known, size) and far(known) <= 0.35:
            return known
        ranked = sorted((far(r), r) for r in (i / 2 for i in range(1, 201)) if _whole(lines, base, r, size) and far(r) <= math.log(2))
        if ranked:
            return ranked[0][1]
    return None


def _exports(db: Session, character_id: int, planet_id: int, called: str | None, since: datetime, until: datetime) -> list[float]:
    """What a character paid in export tax at a planet between two times, payment by payment."""
    return [abs(j.amount) for j in db.scalars(select(WalletJournal).where(
        WalletJournal.owner_type == "character", WalletJournal.owner_id == character_id,
        WalletJournal.ref_type == "planetary_export_tax", WalletJournal.date > since, WalletJournal.date <= until))
        if j.amount and (j.context_id == planet_id or called and f"{j.description or ''} ".replace(".", " ").find(f"{called} ") >= 0)]


def _planet_names(db: Session) -> dict[int, str]:
    return {pid: f"{name} {roman(num)}" for pid, num, name in db.execute(
        select(PiColony.planet_id, SdePlanet.number, MapSystem.name).join(SdePlanet, SdePlanet.planet_id == PiColony.planet_id)
        .join(MapSystem, MapSystem.system_id == PiColony.solar_system_id))}


def learn_rates(db: Session, now: datetime) -> int:
    """The export tax of planets no visit has shown yet, out of what was paid there before: the
    highest rate at which at least four payments are all whole batches (a lower one that fits
    too would mean every single load was an even multiple). A visit corrects it."""
    tax = _json_setting(db, TAX_KEY)
    rates = tax.setdefault("seen", {})
    todo = []
    for c in db.scalars(select(PiColony)):
        f = forecast(c)
        if f and len(f["made"]) == 1 and str(c.planet_id) not in rates:
            todo.append((c, next(iter(f["made"]))))
    if not todo:
        return 0
    tiers, called, n = tiers_of(db, {t for _c, t in todo}), _planet_names(db), 0
    for c, t in todo:
        tier = tiers.get(t, 0)
        lines = _exports(db, c.character_id, c.planet_id, called.get(c.planet_id), now - timedelta(days=90), now)
        if len(lines) < 4 or tier not in TIER_QTY:
            continue
        rate = next((r for r in (i / 2 for i in range(200, 0, -1)) if _whole(lines, BASE_COST[tier], r, TIER_QTY[tier][0])), None)
        if rate:
            rates[str(c.planet_id)] = rate
            n += 1
    if n:
        row = db.get(Setting, TAX_KEY) or Setting(key=TAX_KEY, value="")
        row.value = json.dumps(tax)
        db.add(row)
        db.flush()
    return n


def close_visits(db: Session, now: datetime) -> int:
    """Finish the visits whose customs tax has reached the wallet: units taken off = tax paid /
    (the item's fixed value x the rate). A visit nothing was paid for within a few hours, though
    goods are gone, is closed without a figure: they left another way. Returns how many closed."""
    open_ = list(db.scalars(select(PiVisit).where(PiVisit.closed.is_(False)).order_by(PiVisit.seen_at)))
    if not open_:
        return 0
    tax = _json_setting(db, TAX_KEY)
    rates = tax.setdefault("seen", {})
    tiers = tiers_of(db, {v.type_id for v in open_})
    called = _planet_names(db)
    n = 0
    for v in open_:
        seen, before = _aware(v.seen_at), _aware(v.before_at)
        lines = _exports(db, v.character_id, v.planet_id, called.get(v.planet_id), before + timedelta(minutes=30), seen + timedelta(minutes=30))
        tier = tiers.get(v.type_id, 0)
        about = v.had + v.forecast - v.remained
        if lines:
            v.rate = _export_rate(lines, BASE_COST[tier], about, rates.get(str(v.planet_id)), TIER_QTY.get(tier, (1,))[0])
            if v.rate:
                off = round(sum(lines) / (BASE_COST[tier] * v.rate / 100))
                # (read between opening the planet and taking the goods: they are in both figures)
                v.made = min((off + v.remained, v.remained) if off <= v.remained else (off + v.remained,),
                             key=lambda n: abs(n - v.had - v.forecast)) - v.had
                rates[str(v.planet_id)] = v.rate
            v.closed = True
        elif now - seen > VISIT_WAIT:
            if v.remained >= v.had:                                     # nothing was taken off: it is all there
                v.made = v.remained - v.had
            v.closed = True
        n += v.closed
    row = db.get(Setting, TAX_KEY) or Setting(key=TAX_KEY, value="")
    row.value = json.dumps(tax)
    db.add(row)
    db.flush()
    return n


def accuracy(db: Session) -> dict:
    """How the last visits compare with their forecast: {visits, pct (made as a share of what
    was forecast, over them all), off (the middle miss, percent), checked}."""
    rows = list(db.scalars(select(PiVisit).where(PiVisit.made.is_not(None), PiVisit.forecast > 0).order_by(PiVisit.seen_at.desc()).limit(60)))
    if not rows:
        return {"visits": 0, "pct": None, "off": None, "checked": False}
    miss = sorted(abs(v.made - v.forecast) * 100 / v.forecast for v in rows)
    return {"visits": len(rows), "pct": round(sum(v.made for v in rows) * 100 / sum(v.forecast for v in rows)),
            "off": round(miss[len(miss) // 2]), "checked": len(rows) >= CHECKED_ENOUGH}


def tiers_of(db: Session, ids: set[int]) -> dict[int, int]:
    """0 for raw, 1 to 4 for the goods made of it."""
    return {t: _tier(g) for t, g in db.execute(select(SdeType.type_id, SdeGroup.name).join(SdeGroup, SdeGroup.group_id == SdeType.group_id)
                                               .where(SdeType.type_id.in_(ids)))} if ids else {}


def tax_rate(tax: dict, planet_id: int, system_id: int, sheet: float | None = None) -> tuple[float, str]:
    """(percent, where it comes from): what you typed for the system, else what your wallet
    shows for the planet, else what your scan sheet says, else what the wallet shows for most
    of your other planets, else five."""
    mine = (tax.get("set") or {}).get(str(system_id))
    if mine is not None:
        return float(mine), "set"
    seen = (tax.get("seen") or {}).get(str(planet_id))
    if seen:
        return float(seen), "wallet"
    if sheet is not None:
        return sheet, "sheet"
    others = sorted(float(x) for x in (tax.get("seen") or {}).values())
    return (max(others, key=others.count) if others else TAX_ASSUMED), "assumed"


def set_tax(db: Session, system_id: int, value: str) -> None:
    """Your own rate for a system; blank goes back to what the wallet shows."""
    tax = _json_setting(db, TAX_KEY)
    mine = tax.setdefault("set", {})
    try:
        rate = max(0.0, min(100.0, float(str(value).replace("%", "").replace(",", ".").strip())))
        if not math.isfinite(rate):
            raise ValueError
        mine[str(system_id)] = rate
    except ValueError:
        mine.pop(str(system_id), None)
    row = db.get(Setting, TAX_KEY) or Setting(key=TAX_KEY, value="")
    row.value = json.dumps(tax)
    db.add(row)


def roman(n: int) -> str:
    out = ""
    for v, r in ((50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while n >= v:
            out, n = out + r, n - v
    return out


def _day(f: dict, k: int, price: dict[int, float], tiers: dict[int, int], rate: float) -> dict:
    """The next 24 hours in ISK: what is made at Jita buy, less customs tax going out, less the
    goods brought in (at Jita buy, with half the tax going in). missing: goods without a price."""
    from app.services import pi_sim
    units, value, tax, brought, missing = {}, 0.0, 0.0, 0.0, []
    end = min(pi_sim.HOURS, k + 24)
    for t, row in f["made"].items():
        n = row[end] - row[k]
        units[t] = n
        if n and not price.get(t):
            missing.append(t)
        value += n * price.get(t, 0)
        tax += n * BASE_COST[tiers.get(t, 0)] * rate / 100
    running = sum(units.values()) > 0
    for t, n in f["brought"].items():
        if running and tiers.get(t, 0):                 # (raw is never brought: it was dug here before its extractor went)
            if not price.get(t):
                missing.append(t)
            brought += n * 24 * (price.get(t, 0) + BASE_COST[tiers.get(t, 0)] * rate / 200)
    return {"units": units, "value": value, "tax": tax, "brought": brought, "net": value - tax - brought, "missing": missing}


# ------------------------------------------------------------------ real output, from snapshots
#
# CCP gives only a colony's current state (and updates its storage only when you look at the
# colony in game), never a history. So each planet sync keeps a snapshot, and output is read
# from how storage changed between snapshots:
#   * a finished product (the top tier made on that planet) going up in storage was made;
#   * going down was taken off the planet (to the skyhook or a launch), so it is counted as
#     hauled out, never as lost;
#   * storage at 99%+ means new output and extractor yield is being dropped: counted as full hours;
#   * every program running out before you came back means the planet was stopped: counted as downtime.
# Values are at Jita buy (JBV) on the day of each snapshot.
# Snapshots are added up into one line per planet and day (PiDay) as they come in, and the
# snapshots themselves go after two weeks: the page reads the day lines and the newest snapshot.

SAMPLE_EVERY = timedelta(minutes=25)
KEEP_SAMPLES = timedelta(days=14)
ROLLED_KEY = "pi:rolled"                  # id of the newest snapshot already added up
TIER_QTY = {1: (20, 1800), 2: (5, 3600), 3: (3, 3600), 4: (1, 3600)}      # units per cycle, cycle seconds


def _tier(group_name: str) -> int:
    g = (group_name or "").lower()
    for t in (4, 3, 2, 1):
        if f"tier {t}" in g:
            return t
    return 0


def _snapshot(c: PiColony, sch: dict[int, dict], names: dict[int, str], volumes: dict[int, float],
              by_name: dict[str, int], groups: dict[int, str], now: datetime) -> dict:
    pins = json.loads(c.pins or "[]")
    seen = _aware(c.last_update)
    raw = raws(pins, names, sch, seen, now)
    fed = _fed(pins, raw, now)
    storage: dict[str, float] = {}
    full = False
    factories: dict[str, list] = {}
    extractors = []
    for p in pins:
        kind = pin_kind(names.get(p.get("type_id"), ""), p)
        if kind == "extractor":
            extractors.append([p.get("install_time"), p.get("expiry_time"), p.get("product_type_id"),
                               p.get("qty_per_cycle") or 0, p.get("cycle_time") or 0])
        elif kind == "factory":
            s = sch.get(p["schematic_id"]) or {}
            tid = by_name.get(s.get("name") or "")
            if not tid:
                continue
            cycle = s.get("cycle") or 0
            started = _dt(p.get("last_cycle_start"))
            running = factory_running(cycle, started, now, seen, fed)
            tier = _tier(groups.get(tid, "")) or (1 if cycle == 1800 else 2 if cycle == 3600 else 0)
            f = factories.setdefault(str(tid), [0, 0, tier, cycle])
            f[0] += 1
            f[1] += running
        elif kind in CAPACITY:
            for i in p.get("contents") or []:
                storage[str(i["type_id"])] = storage.get(str(i["type_id"]), 0) + i["amount"]
            if kind != "command":
                used = sum(volumes.get(i["type_id"], 0) * i["amount"] for i in p.get("contents") or [])
                full = full or used >= CAPACITY[kind] * 0.99
    top = max((f[2] for f in factories.values()), default=0)
    return {"storage": storage, "full": full, "factories": factories, "extractors": extractors,
            "supply": _supply(raw, top, sum(1 for f in factories.values() if f[2] == top)),
            "colony_update": c.last_update.isoformat() if c.last_update else None}


def valued_ids(db: Session) -> set[int]:
    """Items a snapshot puts a price on: what's in storage, extracted, or made."""
    pins = [p for c in db.scalars(select(PiColony)) for p in json.loads(c.pins or "[]")]
    ids = {i["type_id"] for p in pins for i in p.get("contents") or []} | {p.get("product_type_id") for p in pins}
    sch_names = {s.get("name") for s in schematics(db).values() if s.get("name")}
    if sch_names:
        ids |= set(db.scalars(select(SdeType.type_id).where(SdeType.name.in_(sch_names))))
    return {i for i in ids if i}


def record_samples(db: Session, now: datetime | None = None) -> int:
    """Keep a snapshot of every colony (at most one per 25 minutes each), and add up what is
    new. Returns how many were kept."""
    from app.db import utcnow
    from app.services import prices
    now = now or utcnow()
    rows = list(db.scalars(select(PiColony)))
    n = 0
    if rows:
        pins = [p for c in rows for p in json.loads(c.pins or "[]")]
        ids = {p.get("type_id") for p in pins} | {i["type_id"] for p in pins for i in p.get("contents") or []}
        ids |= {p.get("product_type_id") for p in pins}
        kinds = list(db.scalars(select(SdeType).where(SdeType.type_id.in_({i for i in ids if i}))))
        names = {t.type_id: t.name for t in kinds}
        volumes = {t.type_id: t.volume or 0 for t in kinds}
        sch = schematics(db)
        sch_names = {s.get("name") for s in sch.values() if s.get("name")}
        by_name = {t.name: t.type_id for t in db.scalars(select(SdeType).where(SdeType.name.in_(sch_names)))} if sch_names else {}
        from app.services.mfg_supply import groups_for
        groups = groups_for(db, set(by_name.values()))
        last = {(s.character_id, s.planet_id) for s in db.scalars(select(PiSample).where(PiSample.taken_at > now - SAMPLE_EVERY))}
        snaps = [(c, _snapshot(c, sch, names, volumes, by_name, groups, now)) for c in rows if (c.character_id, c.planet_id) not in last]
        valued = {int(t) for _c, s in snaps for t in (*s["storage"], *s["factories"])} | \
                 {e[2] for _c, s in snaps for e in s["extractors"] if e[2]}
        price = {**prices.jita_sell(db, valued), **prices.jita_buy(db, valued)} if valued else {}
        for c, snap in snaps:
            mine = {int(t) for t in (*snap["storage"], *snap["factories"])} | {e[2] for e in snap["extractors"] if e[2]}
            snap["price"] = {str(t): price[t] for t in mine if price.get(t)}
            snap["basis"] = "buy"
            db.add(PiSample(character_id=c.character_id, planet_id=c.planet_id, taken_at=now, data=json.dumps(snap)))
            n += 1
        db.flush()
    roll_up(db, now)
    db.commit()
    return n


def _finished(snap: dict) -> tuple[set[str], int]:
    """The planet's finished products: its top-tier factory output (or what it extracts)."""
    facs = snap.get("factories") or {}
    if facs:
        top = max(f[2] for f in facs.values())
        return {t for t, f in facs.items() if f[2] == top}, top
    return {str(e[2]) for e in snap.get("extractors") or [] if e[2]}, 0


def _down_hours(snap: dict, t0: datetime, t1: datetime) -> float:
    """Hours between two snapshots with every program run out. None if they had all ended
    before the colony was last opened: then it works from its stock because you want it to."""
    ends = [e for e in (_dt(x[1]) for x in snap.get("extractors") or [] if x[1]) if e]
    if not ends:
        return 0.0
    last, seen = max(ends), _dt(snap.get("colony_update"))
    if seen and last <= seen:
        return 0.0
    return max(0.0, (t1 - max(t0, last)).total_seconds() / 3600)


def _change(s0: dict, t0: datetime, s1: dict, t1: datetime, to_buy: dict[str, float]) -> dict:
    """What happened on a planet between two snapshots. to_buy: Jita buy over Jita sell today,
    by item: older snapshots were priced at sell, and are brought to buy with it."""
    v = {"made": 0.0, "hauled": 0.0, "down_h": _down_hours(s0, t0, t1),
         "full_h": (t1 - t0).total_seconds() / 3600 if s0.get("full") else 0.0, "units": {}}
    price = s1.get("price") or {}
    for t in _finished(s1)[0]:
        d = (s1["storage"].get(t, 0) or 0) - (s0["storage"].get(t, 0) or 0)
        isk = abs(d) * price.get(t, 0) * (1.0 if s1.get("basis") == "buy" else to_buy.get(t, 1.0))
        if d > 0:
            v["made"] += isk
            v["units"][t] = v["units"].get(t, 0) + d
        elif d < 0:
            v["hauled"] += isk
    return v


def _to_buy(db: Session) -> dict[str, float]:
    from app.services import prices
    ids = valued_ids(db)
    sell, buy = prices.jita_sell(db, ids), prices.jita_buy(db, ids)
    return {str(t): buy[t] / sell[t] for t in ids if sell.get(t) and buy.get(t)}


def _rolled(db: Session) -> int:
    row = db.get(Setting, ROLLED_KEY)
    return int(row.value) if row and (row.value or "").isdigit() else 0


def _newest(db: Session, upto: int | None = None) -> list[PiSample]:
    """Each planet's newest snapshot (up to an id)."""
    q = select(func.max(PiSample.id)).group_by(PiSample.character_id, PiSample.planet_id)
    if upto is not None:
        q = q.where(PiSample.id <= upto)
    return list(db.scalars(select(PiSample).where(PiSample.id.in_(q))))


def _pending(db: Session) -> dict[tuple[int, int, str], dict]:
    """What the snapshots not added up yet say, by (character, planet, day)."""
    done = _rolled(db)
    new = list(db.scalars(select(PiSample).where(PiSample.id > done).order_by(PiSample.taken_at, PiSample.id)))
    if not new:
        return {}
    before = {(s.character_id, s.planet_id): (_aware(s.taken_at), json.loads(s.data or "{}")) for s in _newest(db, done)} if done else {}
    to_buy = _to_buy(db)
    out: dict[tuple[int, int, str], dict] = {}
    for s in new:
        key, now_ = (s.character_id, s.planet_id), (_aware(s.taken_at), json.loads(s.data or "{}"))
        day = out.setdefault((*key, now_[0].strftime("%Y-%m-%d")), {"made": 0.0, "hauled": 0.0, "down_h": 0.0, "full_h": 0.0, "units": {}})
        if key in before:
            v = _change(before[key][1], before[key][0], now_[1], now_[0], to_buy)
            for k in ("made", "hauled", "down_h", "full_h"):
                day[k] += v[k]
            for t, n in v["units"].items():
                day["units"][t] = day["units"].get(t, 0) + n
        before[key] = now_
    return out


def roll_up(db: Session, now: datetime) -> None:
    """Add the new snapshots to the day lines, then drop the ones older than two weeks (each
    planet's newest always stays). Both in the caller's transaction, so nothing counts twice."""
    for (cid, pid, day), v in _pending(db).items():
        row = db.get(PiDay, (cid, pid, day))
        if row is None:
            row = PiDay(character_id=cid, planet_id=pid, day=day, made=0.0, hauled=0.0, down_h=0.0, full_h=0.0, units="{}")
            db.add(row)
        for k in ("made", "hauled", "down_h", "full_h"):
            setattr(row, k, getattr(row, k) + v[k])
        units = json.loads(row.units or "{}")
        for t, n in v["units"].items():
            units[t] = units.get(t, 0) + n
        row.units = json.dumps(units)
    top = db.scalar(select(func.max(PiSample.id)))
    if top:
        mark = db.get(Setting, ROLLED_KEY) or Setting(key=ROLLED_KEY, value="")
        mark.value = str(max(top, _rolled(db)))
        db.add(mark)
        keep = [s.id for s in _newest(db)]
        db.execute(delete(PiSample).where(PiSample.taken_at < now - KEEP_SAMPLES, PiSample.id.not_in(keep)))


def _rate(snap: dict, now: datetime) -> float:
    """ISK an hour a planet makes now, before tax: its finished product at Jita buy, no more of
    it than the raw allows where that can be worked out."""
    fin, top = _finished(snap)
    price = snap.get("price") or {}
    rate = 0.0
    if top:
        for t in fin:
            _n, run, _t, cycle = snap["factories"][t][:4]
            qty, cyc = TIER_QTY.get(top, (0, 3600))
            units = run * qty * 3600 / (cycle or cyc)
            if snap.get("supply") is not None:
                units = min(units, snap["supply"])
            rate += units * price.get(t, 0)
    else:
        for e in snap.get("extractors") or []:
            p = pull({"install_time": e[0], "expiry_time": e[1], "qty_per_cycle": e[3], "cycle_time": e[4]})
            if e[2] and p and p["end"] > now:
                rate += p["avg"] * price.get(str(e[2]), 0)
    return rate


def ledger(db: Session, now: datetime | None = None, character_id: int | None = None) -> dict:
    """Per planet and per month: ISK made (finished goods appearing in storage), ISK hauled out
    (finished goods leaving storage), downtime and full-storage hours, and ISK/h now."""
    from app.db import utcnow
    now = now or utcnow()
    lines = [((d.character_id, d.planet_id, d.day), {"made": d.made, "hauled": d.hauled, "down_h": d.down_h, "full_h": d.full_h,
                                                     "units": json.loads(d.units or "{}")}) for d in db.scalars(select(PiDay))]
    lines += list(_pending(db).items())
    planets: dict[tuple, dict] = {}
    months: dict[str, dict] = {}
    days: dict[str, dict] = {}
    for (cid, pid, day), v in lines:
        if character_id and cid != character_id:
            continue
        at = datetime.fromisoformat(day).replace(tzinfo=now.tzinfo)
        p = planets.setdefault((cid, pid), {"made": 0.0, "hauled": 0.0, "down_h": 0.0, "full_h": 0.0, "isk_h": 0.0,
                                            "since": at, "tier": 0, "full": False, "made_units": {}})
        m = months.setdefault(day[:7], {"made": 0.0, "hauled": 0.0, "down_h": 0.0, "full_h": 0.0})
        one = days.setdefault(day, {"made": 0.0, "hauled": 0.0, "down_h": 0.0, "full_h": 0.0})
        for k in ("made", "hauled", "down_h", "full_h"):
            p[k] += v[k]
            m[k] += v[k]
            one[k] += v[k]
        for t, n in v["units"].items():
            p["made_units"][t] = p["made_units"].get(t, 0) + n
        p["since"] = min(p["since"], at)
    for s in _newest(db):
        p = planets.get((s.character_id, s.planet_id))
        if p:
            snap = json.loads(s.data or "{}")
            p.update(isk_h=_rate(snap, now), tier=_finished(snap)[1], full=bool(snap.get("full")))
    here = set(db.execute(select(PiColony.character_id, PiColony.planet_id)).tuples())      # a colony given up earns nothing now
    return {"planets": planets, "days": days, "months": dict(sorted(months.items(), reverse=True)),
            "isk_h": sum(p["isk_h"] for k, p in planets.items() if k in here),
            "this_month": months.get(now.strftime("%Y-%m"), {}).get("made", 0.0),
            "since": min((p["since"] for p in planets.values()), default=None)}
