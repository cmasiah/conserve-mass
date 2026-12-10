"""The Jump Planner: a plain route finder for any jump-capable ship the corp can fly.

Pick a ship, its skill levels and two systems and get the jumps in order, each with its distance,
fuel and the jump fatigue it leaves. The routing rules are the corp's own:

- never land in a cyno-jammed system or one with an incursion;
- prefer systems with an alliance (tether) structure: they cost at most one extra jump;
- go around kick-out stations; only when no route exists without them is one used, and
  the jump is marked so you know;
- a high-sec or jammed destination is reached by landing nearby and taking the gates.

The ship list is every hull of the jump-capable groups (CCP's game data, loaded once from
ESI by "Refresh ship data" in Setup), cut down to the ones the pilot has the skills to fly.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.esi import client as esi
from app.models import Character
from app.services import jump
from app.services.bulk_plan import jump_fatigue
from app.services.hauling_v2 import fleet
from app.services.hauling_v2.planner import KICKOUT_KEY, TETHER_KEY, fatigue_holds, marked_systems

log = logging.getLogger(__name__)

CATALOG_KEY = "jump:catalog"
# ESI group id -> what the class is called on the page
GROUPS = {547: "Carrier", 485: "Dreadnought", 4594: "Dreadnought", 1538: "Force Auxiliary",
          659: "Supercarrier", 30: "Titan", 902: "Jump Freighter", 898: "Black Ops", 883: "Capital Industrial"}
CLASS_ORDER = ("Jump Freighter", "Black Ops", "Carrier", "Dreadnought", "Force Auxiliary",
               "Capital Industrial", "Supercarrier", "Titan")
SKILL_JDC, SKILL_JFC, SKILL_JF = "Jump Drive Calibration", "Jump Fuel Conservation", "Jump Freighters"


# ------------------------------------------------------------------ the ship list

async def refresh_catalog(db: Session) -> int:
    """Every published jump-capable hull, with its base range, fuel and the skills to fly it.
    Cached (static data); a hull that fails to load is left out until the next refresh."""
    found: dict[str, list[dict]] = {}
    for gid, label in GROUPS.items():
        try:
            group = await esi.get(f"/universe/groups/{gid}")
        except esi.EsiError as e:
            log.info("Group %s not loaded: %s", gid, e)
            continue
        for tid in group.get("types") or []:
            base = await jump.ship_base(db, int(tid))
            if base:
                found.setdefault(label, []).append({"type_id": int(tid), "name": base["name"]})
    if found:
        jump._set_json(db, CATALOG_KEY, {k: sorted(v, key=lambda r: r["name"]) for k, v in found.items()})
        db.commit()
    return sum(len(v) for v in found.values())


def catalog(db: Session) -> dict[str, list[dict]]:
    """{class: [{type_id, name}]} in page order; empty until the ship data has been loaded."""
    raw = jump._get_json(db, CATALOG_KEY, {}) or {}
    return {k: raw[k] for k in CLASS_ORDER if raw.get(k)}


def class_of(db: Session, type_id: int) -> str:
    for label, ships in catalog(db).items():
        if any(s["type_id"] == type_id for s in ships):
            return label
    return ""


def flyable(db: Session, character_id: int) -> dict[str, list[dict]]:
    """The catalog cut down to what this pilot can fly. With no skills synced nothing can be
    told, so every hull is offered (the page says so)."""
    out: dict[str, list[dict]] = {}
    for label, ships in catalog(db).items():
        keep = [s for s in ships if jump.can_fly(db, character_id, s["type_id"]) is not False]
        if keep:
            out[label] = keep
    return out


def flyable_by_any(db: Session) -> dict[str, list[dict]]:
    """Every ship that at least one of the corp's characters can fly (a ship nobody's skills
    rule out counts: unknown skills don't exclude it)."""
    ids = [c.character_id for c in pilots(db)]
    out: dict[str, list[dict]] = {}
    for label, ships in catalog(db).items():
        keep = [s for s in ships if not ids or any(jump.can_fly(db, cid, s["type_id"]) is not False for cid in ids)]
        if keep:
            out[label] = keep
    return out


def ship_pilots(db: Session, type_ids: list[int]) -> dict[int, list[dict]]:
    """For each hull: the corp's characters who can fly it, best trained first, with the skills
    the hull needs in CCP's order (the first is the hull's own class skill) (Carrier 1 = can sit in it, 4-5 = trained for it), their jump skills and fatigue.
    Characters with no skills synced are listed at the end as unknown."""
    from app.models import CharacterSkill, EntityName
    chars = pilots(db)
    have: dict[int, dict[int, int]] = {}
    for cid, sid, lvl in db.execute(select(CharacterSkill.character_id, CharacterSkill.skill_id, CharacterSkill.active_level)):
        have.setdefault(cid, {})[sid] = lvl
    reqs = {t: {int(k): v for k, v in ((jump._get_json(db, f"jump:ship:{t}", None) or {}).get("req") or {}).items()}
            for t in type_ids}
    named = {SKILL_JDC, SKILL_JFC, SKILL_JF}
    ids = {sid for r in reqs.values() for sid in r}
    names = dict(db.execute(select(EntityName.entity_id, EntityName.name).where(EntityName.entity_id.in_(ids))).all()) if ids else {}
    jump_ids = dict(db.execute(select(EntityName.name, EntityName.entity_id).where(EntityName.name.in_(named))).all())
    fat = {c.character_id: fleet.fatigue_minutes(db, c.character_id) for c in chars}
    out: dict[int, list[dict]] = {}
    for t, req in reqs.items():
        rows = []
        for c in chars:
            mine = have.get(c.character_id)
            if not mine:
                rows.append({"name": c.name, "id": c.character_id, "can": None, "skills": [], "score": -1})
                continue
            can = all(mine.get(sid, 0) >= lvl for sid, lvl in req.items()) if req else None
            if can is False:
                continue
            skills = [{"name": names.get(sid, str(sid)), "level": mine.get(sid, 0), "need": lvl} for sid, lvl in req.items()]
            jl = {k: mine.get(jump_ids.get(k, -1), 0) for k in named}
            f, known = fat[c.character_id]
            rows.append({"name": c.name, "id": c.character_id, "can": can, "skills": skills,
                         "jdc": jl[SKILL_JDC], "jfc": jl[SKILL_JFC], "jf": jl[SKILL_JF],
                         "fatigue": round(f) if known else None,
                         "score": sum(k["level"] for k in skills) * 10 + jl[SKILL_JDC] + jl[SKILL_JFC]})
        rows.sort(key=lambda r: (-r["score"], r["name"]))
        for r in rows:
            r.pop("score")
        out[t] = rows
    return out


def skills_known(db: Session, character_id: int) -> bool:
    return bool(jump._skill_levels(db, character_id))


# ------------------------------------------------------------------ one ship, one pilot

def profile_for(db: Session, char: Character | None, type_id: int, *, jdc: int | None = None, jfc: int | None = None,
                jf: int | None = None) -> jump.Profile | None:
    """The ship as this pilot flies it: base range and fuel with the skills applied (the
    pilot's own levels unless a level is given). None until the ship data is loaded."""
    base = jump._get_json(db, f"jump:ship:{type_id}", None)
    if not base:
        return None
    bonus = jump.bonuses(db)
    levels = jump._skill_levels(db, char.character_id) if char else {}
    lv_jdc = levels.get(SKILL_JDC, 0) if jdc is None else jdc
    lv_jfc = levels.get(SKILL_JFC, 0) if jfc is None else jfc
    lv_jf = levels.get(SKILL_JF, 0) if jf is None else jf
    p = jump.Profile(char.character_id if char else 0, char.name if char else "", ship_type_id=type_id, ship_name=base.get("name"), base=base,
                     bonus=bonus, fuel_type=base.get("fuel_type"))
    p.range_ly = base["range"] * (1 + bonus["range_per_jdc"] * lv_jdc)
    fuel = base["fuel"] * (1 - bonus["fuel_per_jfc"] * lv_jfc)
    if class_of(db, type_id) == "Jump Freighter":
        fuel *= 1 - bonus["fuel_per_jf"] * lv_jf
    p.fuel_per_ly = fuel
    p.skills = {SKILL_JDC: lv_jdc, SKILL_JFC: lv_jfc, SKILL_JF: lv_jf}
    return p


# ------------------------------------------------------------------ the route

@dataclass
class Found:
    route: jump.Route | None = None
    steps: list[dict] = field(default_factory=list)       # for the map and the step list
    jumps: list[dict] = field(default_factory=list)       # the table: one row per jump
    totals: dict = field(default_factory=dict)
    kickout_used: bool = False                            # no route existed without a kick-out system
    error: str | None = None


async def _leg(db: Session, a, b, p: jump.Profile, avoid: set[int], prefer: set[int]) -> jump.Route:
    """The route a → b, going around `avoid` and preferring `prefer`; for a high-sec end,
    also the gates from the landing."""
    paths = None
    if not jump.can_cyno(b):
        cands = jump.landing_candidates(db, b, jump.graph(db, avoid or None))
        paths = await jump.gate_paths([c.system_id for c in cands], b.system_id)
    gates = {o: len(x) - 1 for o, x in (paths or {}).items() if x} or None
    r = jump.plan_route(db, a.system_id, b.system_id, p, gates, prefer=prefer or None, avoid=avoid or None)
    if r.landing and paths:
        r.gate_path = paths.get(r.landing.system_id) or []
    return r


async def find(db: Session, char: Character | None, type_id: int, frm: str, to: str, *, jdc: int | None = None,
               jfc: int | None = None, jf: int | None = None, fatigue: float = 0.0, avoid: set[int] | None = None) -> Found:
    """Everything the page shows for one run. Nothing is stored."""
    out = Found()
    p = profile_for(db, char, type_id, jdc=jdc, jfc=jfc, jf=jf)
    if p is None or not p.ready:
        out.error = "That ship's data isn't loaded yet (press Refresh ship data in Setup)."
        return out
    a, b = jump.find_system(db, frm), jump.find_system(db, to)
    if a is None or b is None:
        out.error = f"Unknown system: {to if a else frm}"
        return out
    tether, kickout = marked_systems(db, TETHER_KEY), marked_systems(db, KICKOUT_KEY)
    ends = {a.system_id, b.system_id}
    told = set(avoid or ()) - ends                         # "Reroute around" on the map
    skip = (kickout - ends) | told
    r = await _leg(db, a, b, p, skip, tether)
    if r.error and skip - told:                            # no way round them: use one, and say so
        r = await _leg(db, a, b, p, told, tether)
        out.kickout_used = not r.error
    if r.error:
        out.error = r.error
        return out
    out.route = r
    prices = await jump.isotope_prices(db)
    price = prices.get(p.fuel_type or 0, 0.0)
    holds = fatigue_holds([lg.ly for lg in r.legs], fatigue) if r.legs else None
    f, wait_total = fatigue, 0.0
    for i, lg in enumerate(r.legs):
        hold = holds["holds"][i] if holds else 0.0
        f = max(0.0, f - hold)
        cooldown, after = jump_fatigue(f, lg.ly)
        badges = []
        if tether and lg.to.system_id in tether:
            badges.append("TETHER")
        elif tether and lg.to.system_id != (r.landing or r.dest).system_id:
            badges.append("NO TETHER")
        if lg.to.system_id in kickout:
            badges.append("KICK-OUT")
        out.jumps.append({"n": i + 1, "from": lg.frm.name, "to": lg.to.name, "sec": lg.to.security,
                          "region": lg.to.region_name or "", "ly": lg.ly, "fuel": lg.fuel,
                          "isk": lg.fuel * price, "hold": hold, "cooldown": cooldown,
                          "fatigue": after, "badges": badges, "last": i == len(r.legs) - 1})
        wait_total += hold
        f = max(0.0, after - cooldown)
    from app.services import kickout
    for j, lg in zip(out.jumps, r.legs):
        st = kickout.in_system(db, lg.to.system_id)
        j["stations"] = st
        if st["kick"]:
            j["kick_names"] = list((await kickout.names_for(db, st["kick"])).values())
    out.steps = jump.trip_steps([(f"{a.name} → {b.name}", "loaded", r)])
    fuel = r.fuel
    out.totals = {"jumps": r.jumps, "ly": r.total_ly, "fuel": fuel, "isk": fuel * price, "price": price,
                  "fuel_name": jump.ISOTOPES.get(p.fuel_type or 0, "isotopes"), "range": p.range_ly,
                  "per_ly": p.fuel_per_ly, "gates": r.gate_jumps, "landing": r.landing, "peak": holds["peak"] if holds else 0.0,
                  "finish": holds["finish"] if holds else 0.0, "plain_finish": holds["plain_finish"] if holds else 0.0,
                  "held": wait_total}
    return out


def pilots(db: Session) -> list[Character]:
    return list(db.scalars(select(Character).order_by(Character.name)))


def live_fatigue(db: Session, character_id: int) -> tuple[float, bool]:
    return fleet.fatigue_minutes(db, character_id)
