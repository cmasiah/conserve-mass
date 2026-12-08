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
                running = bool(cycle and started and started + timedelta(seconds=cycle) > now)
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
        full = any(s["pct"] >= 90 for s in store if s["kind"] != "command")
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
