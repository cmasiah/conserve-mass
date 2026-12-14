"""Planetary Interaction: what each colony is doing, read from the pins ESI gave us.

Per colony: its extractors (what they pull, how many heads, how much an hour, when they end),
its factories (what they make and whether the cycle is still running), its storage (how full)
and one overall state, so the page can colour what needs a hand first.
Nothing here is fetched at page time; the sync stores the pins and the schematic names.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.esi import client as esi
from app.models import MapSystem, PiColony, SdeType, Setting

log = logging.getLogger(__name__)

SCHEMATICS_KEY = "pi:schematics"          # {schematic_id: {"name", "cycle"}}
SOON = timedelta(hours=6)                 # an extractor ending inside this is amber
# m3 a structure holds; anything not listed has no storage of its own
CAPACITY = {"launchpad": 10_000.0, "storage": 12_000.0, "command": 500.0, "spaceport": 10_000.0}
# EVE type ids of the planet classes (CCP's image server has an icon for each)
PLANET_TYPE_ID = {"temperate": 11, "ice": 12, "gas": 13, "oceanic": 2014, "lava": 2015, "barren": 2016, "storm": 2017, "plasma": 2063}
PLANET_TYPES = ("barren", "gas", "ice", "lava", "oceanic", "plasma", "storm", "temperate")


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
    return {int(k): v for k, v in raw.items()}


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


def _bar(value: float, cap: float) -> int:
    return max(0, min(100, round(value / cap * 100))) if cap else 0


def colonies(db: Session, now: datetime) -> dict[int, list[dict]]:
    """{character_id: [colony view]}, each colony with its extractors, factories and storage."""
    rows = list(db.scalars(select(PiColony)))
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
    out: dict[int, list[dict]] = {}
    for c in rows:
        ext, fac, store = [], [], []
        exts = [_dt(p.get("expiry_time")) for p in pins_by[c] if p.get("expiry_time")]
        fed = not exts or any(e and e > now for e in exts)
        seen = _aware(c.last_update)
        for p in pins_by[c]:
            kind = pin_kind(names.get(p.get("type_id"), ""), p)
            if kind == "extractor":
                end = _dt(p.get("expiry_time"))
                cycle = p.get("cycle_time") or 3600
                per_hour = (p.get("qty_per_cycle") or 0) * 3600 / cycle
                left = (end - now) if end else None
                state = "stopped" if left is not None and left.total_seconds() <= 0 else \
                    "soon" if left is not None and left < SOON else "ok"
                total = ((end - _dt(p.get("install_time"))).total_seconds()
                         if end and p.get("install_time") else 0)
                ext.append({"product": names.get(p["product_type_id"], str(p["product_type_id"])),
                            "heads": p.get("heads") or 0, "per_hour": per_hour, "end": end, "left": left,
                            "state": state, "pct": round(100 - left.total_seconds() / total * 100) if total and left
                            and left.total_seconds() > 0 else (100 if state == "stopped" else 0)})
            elif kind == "factory":
                s = sch.get(p["schematic_id"]) or {}
                cycle = s.get("cycle") or 0
                started = _dt(p.get("last_cycle_start"))
                running = factory_running(cycle, started, now, seen, fed)
                fac.append({"name": s.get("name") or "", "cycle": cycle,
                            "running": running, "known": bool(cycle and started)})
            elif kind in CAPACITY:
                vol = sum((sde[i["type_id"]].volume or 0) * i["amount"] for i in p.get("contents") or []
                          if i["type_id"] in sde)
                cap = CAPACITY[kind]
                store.append({"kind": kind, "used": vol, "cap": cap, "pct": _bar(vol, cap),
                              "contents": [(names.get(i["type_id"], str(i["type_id"])), i["amount"])
                                        for i in sorted(p.get("contents") or [], key=lambda x: -x["amount"])][:4]})
        ext.sort(key=lambda e: e["end"] or now + timedelta(days=999))
        # The same schematic in several factories is one line with a count.
        groups: dict[str, dict] = {}
        for f in fac:
            g = groups.setdefault(f["name"], {"name": f["name"], "n": 0, "running": 0, "idle": 0})
            g["n"] += 1
            g["running"] += f["running"]
            g["idle"] += f["known"] and not f["running"]
        idle = sum(1 for f in fac if f["known"] and not f["running"])
        full = any(s["pct"] >= 99 for s in store if s["kind"] != "command")
        first = ext[0] if ext else None
        state = ("stopped" if any(e["state"] == "stopped" for e in ext) else
                 "idle" if not ext else
                 "soon" if first and first["state"] == "soon" else "ok")
        sysrow = systems.get(c.solar_system_id)
        out.setdefault(c.character_id, []).append({
            "colony": c, "system": sysrow.name if sysrow else str(c.solar_system_id),
            "planet": c.planet_type if c.planet_type in PLANET_TYPES else "barren",
            "planet_id": PLANET_TYPE_ID.get(c.planet_type, 2016),
            "extractors": ext, "factories": fac, "fac_groups": sorted(groups.values(), key=lambda g: (g["name"] == "", g["name"])),
            "storage": store, "idle": idle, "full": full,
            "per_hour": sum(e["per_hour"] for e in ext), "heads": sum(e["heads"] for e in ext),
            "next_end": first["end"] if first else None, "state": state,
            "attention": state in ("stopped", "soon", "idle") or full or idle > 0})
    for lst in out.values():
        lst.sort(key=lambda x: (x["next_end"] is None, x["next_end"] or now))
    return out


def totals(by_char: dict[int, list[dict]]) -> dict:
    cols = [c for lst in by_char.values() for c in lst]
    return {"colonies": len(cols), "stopped": sum(1 for c in cols if c["state"] == "stopped"),
            "soon": sum(1 for c in cols if c["state"] == "soon"),
            "idle": sum(c["idle"] for c in cols), "full": sum(1 for c in cols if c["full"]),
            "per_hour": sum(c["per_hour"] for c in cols), "heads": sum(c["heads"] for c in cols)}


# ------------------------------------------------------------------ real output, from snapshots
#
# CCP gives only a colony's current state (and updates its storage only when you look at the
# colony in game), never a history. So each planet sync keeps a snapshot, and output is read
# from how storage changed between snapshots:
#   * a finished product (the top tier made on that planet) going up in storage was made;
#   * going down was taken off the planet (to the skyhook or a launch), so it is counted as
#     hauled out, never as lost;
#   * storage at 99%+ means new output and extractor yield is being dropped: counted as full hours;
#   * every extractor expired means the planet was stopped: counted as downtime.
# Values are at Jita sell on the day of each snapshot.

SAMPLE_EVERY = timedelta(minutes=25)
TIER_QTY = {1: (20, 1800), 2: (5, 3600), 3: (3, 3600), 4: (1, 3600)}      # units per cycle, cycle seconds


def _tier(group_name: str) -> int:
    g = (group_name or "").lower()
    for t in (4, 3, 2, 1):
        if f"tier {t}" in g:
            return t
    return 0


def _snapshot(db: Session, c: PiColony, names: dict[int, str], by_name: dict[str, int],
              groups: dict[int, str], now: datetime) -> dict:
    pins = json.loads(c.pins or "[]")
    sch = schematics(db)
    exts = [_dt(p.get("expiry_time")) for p in pins if p.get("expiry_time")]
    fed = not exts or any(e and e > now for e in exts)
    seen = _aware(c.last_update)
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
            used = 0.0
            for i in p.get("contents") or []:
                storage[str(i["type_id"])] = storage.get(str(i["type_id"]), 0) + i["amount"]
            if kind != "command":
                vol_ids = [i["type_id"] for i in p.get("contents") or []]
                vols = {t.type_id: t.volume or 0 for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(vol_ids)))} if vol_ids else {}
                used = sum(vols.get(i["type_id"], 0) * i["amount"] for i in p.get("contents") or [])
                full = full or used >= CAPACITY[kind] * 0.99
    return {"storage": storage, "full": full, "factories": factories, "extractors": extractors,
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
    """Keep a snapshot of every colony (at most one per 25 minutes each). Returns how many."""
    from app.models import PiSample
    from app.services import prices
    now = now or __import__("app.db", fromlist=["utcnow"]).utcnow()
    rows = list(db.scalars(select(PiColony)))
    if not rows:
        return 0
    pins = [p for c in rows for p in json.loads(c.pins or "[]")]
    ids = {p.get("type_id") for p in pins} | {i["type_id"] for p in pins for i in p.get("contents") or []}
    ids |= {p.get("product_type_id") for p in pins}
    names = {t.type_id: t.name for t in db.scalars(select(SdeType).where(SdeType.type_id.in_({i for i in ids if i})))}
    sch_names = {s.get("name") for s in schematics(db).values() if s.get("name")}
    by_name = {t.name: t.type_id for t in db.scalars(select(SdeType).where(SdeType.name.in_(sch_names)))} if sch_names else {}
    from app.services.mfg_supply import groups_for
    groups = groups_for(db, set(by_name.values()))
    last = {(s.character_id, s.planet_id): s.taken_at for s in db.scalars(
        select(PiSample).where(PiSample.taken_at > now - SAMPLE_EVERY))}
    n = 0
    for c in rows:
        if (c.character_id, c.planet_id) in last:
            continue
        snap = _snapshot(db, c, names, by_name, groups, now)
        valued = {int(t) for t in snap["storage"]} | {int(t) for t in snap["factories"]} | \
                 {e[2] for e in snap["extractors"] if e[2]}
        jita = prices.jita_sell(db, valued) if valued else {}
        snap["price"] = {str(k): v for k, v in jita.items() if v}
        db.add(PiSample(character_id=c.character_id, planet_id=c.planet_id, taken_at=now, data=json.dumps(snap)))
        n += 1
    db.commit()
    return n


def _finished(snap: dict) -> tuple[set[str], int]:
    """The planet's finished products: its top-tier factory output (or what it extracts)."""
    facs = snap.get("factories") or {}
    if facs:
        top = max(f[2] for f in facs.values())
        return {t for t, f in facs.items() if f[2] == top}, top
    return {str(e[2]) for e in snap.get("extractors") or [] if e[2]}, 0


def _stopped(snap: dict, at: datetime) -> bool:
    ex = snap.get("extractors") or []
    ends = [_dt(e[1]) for e in ex if e[1]]
    return bool(ends) and all(e <= at for e in ends)


def ledger(db: Session, now: datetime | None = None, character_id: int | None = None) -> dict:
    """Per planet and per month: ISK made (finished goods appearing in storage), ISK hauled out
    (finished goods leaving storage), downtime and full-storage hours, and ISK/h now."""
    from app.models import PiSample
    now = now or __import__("app.db", fromlist=["utcnow"]).utcnow()
    q = select(PiSample).order_by(PiSample.planet_id, PiSample.character_id, PiSample.taken_at)
    if character_id:
        q = q.where(PiSample.character_id == character_id)
    by_planet: dict[tuple, list] = {}
    for s in db.scalars(q):
        by_planet.setdefault((s.character_id, s.planet_id), []).append((s.taken_at, json.loads(s.data or "{}")))
    planets: dict[tuple, dict] = {}
    months: dict[str, dict] = {}
    for key, seq in by_planet.items():
        latest = seq[-1][1]
        fin, top = _finished(latest)
        price = latest.get("price") or {}
        rate = 0.0
        if top:
            for t in fin:
                n, run, _tier_, cycle = latest["factories"][t]
                qty, cyc = TIER_QTY.get(top, (0, 3600))
                rate += run * qty * 3600 / (cycle or cyc) * price.get(t, 0)
        else:
            for e in latest.get("extractors") or []:
                end = _dt(e[1])
                if e[2] and e[4] and end and end > now:
                    rate += e[3] * 3600 / e[4] * price.get(str(e[2]), 0)
        p = {"made": 0.0, "hauled": 0.0, "down_h": 0.0, "full_h": 0.0, "isk_h": rate, "since": seq[0][0],
             "tier": top, "full": bool(latest.get("full")), "made_units": {}}
        for (t0, s0), (t1, s1) in zip(seq, seq[1:]):
            dt_h = (t1 - t0).total_seconds() / 3600
            m = months.setdefault(t1.strftime("%Y-%m"), {"made": 0.0, "hauled": 0.0, "down_h": 0.0, "full_h": 0.0})
            if _stopped(s0, t0):
                p["down_h"] += dt_h; m["down_h"] += dt_h
            if s0.get("full"):
                p["full_h"] += dt_h; m["full_h"] += dt_h
            pr = s1.get("price") or {}
            for t in _finished(s1)[0]:
                d = (s1["storage"].get(t, 0) or 0) - (s0["storage"].get(t, 0) or 0)
                v = abs(d) * pr.get(t, 0)
                if d > 0:
                    p["made"] += v; m["made"] += v
                    p["made_units"][t] = p["made_units"].get(t, 0) + d
                elif d < 0:
                    p["hauled"] += v; m["hauled"] += v
        planets[key] = p
    return {"planets": planets, "months": dict(sorted(months.items(), reverse=True)),
            "isk_h": sum(p["isk_h"] for p in planets.values()),
            "this_month": months.get(now.strftime("%Y-%m"), {}).get("made", 0.0),
            "since": min((p["since"] for p in planets.values()), default=None)}
