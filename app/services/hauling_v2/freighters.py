"""Freighters for single-system hauls (no jump drive needed: pickup and drop in one system).

Which freighters there are: every assembled Providence, Charon, Obelisk or Fenrir in the
corp's or a linked character's hangars (a freighter lent to you counts while you hold it),
plus freighters you plan to have (Setup › Freighters, for "if I buy a third Obelisk").

What each one holds: the hull's cargo (CCP's game data) × (1 + 5% per level of the racial
Freighter skill of the character who owns it) × each Expanded Cargohold II / ORE Expanded
Cargohold fitted in its low slots. The same bonus numbers as the jump freighters use.

How many runs: loads fill the biggest holds first; a "round" is every freighter carrying
one load at the same time.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Asset, Character, EntityName
from app.services import jump

# CCP's base cargo (m³) for each freighter: used until the game data is loaded.
HULLS = {"Providence": (435_000.0, "Amarr"), "Charon": (465_000.0, "Caldari"),
         "Obelisk": (440_000.0, "Gallente"), "Fenrir": (435_000.0, "Minmatar")}
PLANNED_KEY = "hv2:freighters:planned"
DEFAULT_SKILL = 4                 # for a corp-owned or planned freighter with no pilot known


@dataclass
class Freighter:
    name: str                     # "Providence · Aldois" or "Obelisk (planned)"
    hull: str
    hold: float                   # m³ with skills and fit
    skill: int
    t2: int = 0
    ore: int = 0
    owner: str = ""
    planned: bool = False
    item_id: int | None = None
    notes: list[str] = field(default_factory=list)


def hold_m3(db: Session, hull: str, skill: int, t2: int = 0, ore: int = 0) -> float:
    """A freighter's hold: base × racial skill × expanders (game data when loaded)."""
    base, _race = HULLS[hull]
    tid = db.scalar(select(EntityName.entity_id).where(EntityName.name == hull))
    cached = jump._get_json(db, f"frt:ship:{tid}", None) if tid else None
    if cached and cached.get("cargo"):
        base = float(cached["cargo"])
    b = jump.bonuses(db)
    return (base * (1 + b["cargo_per_racial"] * skill) * (1 + b["t2_expander_cargo"]) ** t2
            * (1 + b["ore_expander_cargo"]) ** ore)


async def load_bases(db: Session) -> None:
    """Fetch each freighter's base cargo from CCP's game data once (cached for good)."""
    from app.esi import client as esi
    for hull in HULLS:
        tid = db.scalar(select(EntityName.entity_id).where(EntityName.name == hull))
        if not tid or jump._get_json(db, f"frt:ship:{tid}", None):
            continue
        try:
            info = await esi.get(f"/universe/types/{tid}")
        except Exception:  # noqa: BLE001 — the built-in numbers stand in
            continue
        if info.get("capacity"):
            jump._set_json(db, f"frt:ship:{tid}", {"name": hull, "cargo": info["capacity"]})
    db.commit()


def owned(db: Session) -> list[Freighter]:
    """Assembled freighters in linked characters' and the corp's hangars."""
    ids = dict(db.execute(select(EntityName.entity_id, EntityName.name).where(EntityName.name.in_(list(HULLS)))).all())
    if not ids:
        return []
    names = {c.character_id: c.name for c in db.scalars(select(Character))}
    out = []
    for a in db.scalars(select(Asset).where(Asset.type_id.in_(list(ids)), Asset.is_singleton.is_(True))
                        .order_by(Asset.item_id)):
        hull = ids[a.type_id]
        race = HULLS[hull][1]
        if a.owner_type == "character":
            skill = jump._skill_levels(db, a.owner_id).get(f"{race} Freighter")
            owner = names.get(a.owner_id, str(a.owner_id))
        else:
            skill, owner = None, "corp hangar"
        fit = jump.hull_fit(db, a.item_id)
        f = Freighter(name=f"{hull} · {owner}", hull=hull, skill=DEFAULT_SKILL if skill is None else skill,
                      t2=fit["t2"], ore=fit["ore"], owner=owner, item_id=a.item_id, hold=0.0)
        if skill is None:
            f.notes.append(f"{race} Freighter skill not known: level {DEFAULT_SKILL} assumed")
        f.hold = hold_m3(db, hull, f.skill, f.t2, f.ore)
        out.append(f)
    return out


def planned(db: Session) -> list[Freighter]:
    rows = jump._get_json(db, PLANNED_KEY, []) or []
    out = []
    for r in rows:
        hull = r.get("hull")
        if hull not in HULLS:
            continue
        sk, t2, ore = int(r.get("skill", DEFAULT_SKILL)), int(r.get("t2", 3)), int(r.get("ore", 0))
        out.append(Freighter(name=f"{hull} (planned)", hull=hull, skill=sk, t2=t2, ore=ore, planned=True,
                             hold=hold_m3(db, hull, sk, t2, ore)))
    return out


def add_planned(db: Session, hull: str, skill: int, t2: int, ore: int) -> None:
    if hull not in HULLS:
        raise ValueError("Pick a freighter")
    t2, ore = max(0, min(3, t2)), max(0, min(3, ore))
    if t2 + ore > 3:
        raise ValueError("A freighter has 3 low slots")
    rows = jump._get_json(db, PLANNED_KEY, []) or []
    rows.append({"hull": hull, "skill": max(0, min(5, skill)), "t2": t2, "ore": ore})
    jump._set_json(db, PLANNED_KEY, rows)


def remove_planned(db: Session, index: int) -> None:
    rows = jump._get_json(db, PLANNED_KEY, []) or []
    if 0 <= index < len(rows):
        rows.pop(index)
        jump._set_json(db, PLANNED_KEY, rows)


def runs(m3: float, fleet: list[Freighter]) -> dict:
    """How the volume splits across the freighters: rounds (all fly at once), loads per
    freighter, and the last round's partial loads."""
    fleet = sorted([f for f in fleet if f.hold > 0], key=lambda f: -f.hold)
    if not fleet or m3 <= 0:
        return {"rounds": 0, "loads": 0, "per": [], "capacity": 0.0, "m3": m3}
    per_round = sum(f.hold for f in fleet)
    left, rounds, per = m3, 0, {id(f): [] for f in fleet}
    while left > 1e-6:
        rounds += 1
        for f in fleet:
            if left <= 1e-6:
                break
            take = min(f.hold, left)
            per[id(f)].append(take)
            left -= take
    rows = [{"name": f.name, "hull": f.hull, "hold": f.hold, "loads": len(per[id(f)]),
             "m3": sum(per[id(f)]), "planned": f.planned, "skill": f.skill, "t2": f.t2, "ore": f.ore,
             "notes": f.notes} for f in sorted(fleet, key=lambda f: (f.planned, -f.hold))]
    return {"rounds": rounds, "loads": sum(r["loads"] for r in rows), "per": rows,
            "capacity": per_round, "m3": m3, "min_loads": math.ceil(m3 / max(f.hold for f in fleet))}


def plans(db: Session, m3: float) -> dict:
    """Runs with the freighters you have, and with the planned ones added (if any)."""
    have = owned(db)
    plan = planned(db)
    return {"have": runs(m3, have), "with_planned": runs(m3, have + plan) if plan else None,
            "fleet": have, "planned": plan}
