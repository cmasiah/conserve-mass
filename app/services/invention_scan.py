"""Where invention effort is worth putting: idle research slots, blueprints not yet fully
researched, and which Tech I blueprints pay best to invent from (or to sell copies of)."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Corporation
from app.models.industry import Blueprint, IndustryJob
from app.models.manufacturing import SdeActivity, SdeProduct, SdeType
from app.services import industry, invention_advisor as adv, mfg_supply as supply

SCIENCE_ACTIVITIES = (3, 4, 5, 7, 8)       # TE, ME, copying, reverse engineering, invention
MAX_ME, MAX_TE = 10, 20
SHIP_CATEGORY = 6


def idle_slots(db: Session) -> list[dict]:
    """Per character with skills: research/copy/invention slots free of how many, and when
    the next one frees up."""
    out = []
    ends: dict[int, list] = {}
    for j in db.scalars(select(IndustryJob).where(IndustryJob.activity_id.in_(SCIENCE_ACTIVITIES))):
        ends.setdefault(j.installer_id, []).append(j.end_date)
    for r in industry.character_overview(db):
        cap = r.capacity.get("science", 0)
        if not r.has_skills or not cap:
            continue
        e = sorted(x for x in ends.get(r.character.character_id, []) if x)
        out.append({"id": r.character.character_id, "name": r.character.name, "cap": cap,
                    "used": r.used.get("science", 0), "free": r.free("science"),
                    "next": e[0] if e else None})
    return sorted(out, key=lambda x: (-x["free"], x["name"]))


def _home_corp_ids(db: Session) -> set[int]:
    return set(db.scalars(select(Corporation.corporation_id).where(Corporation.is_home.is_(True))))


def bpo_gaps(db: Session, limit: int = 60) -> list[dict]:
    """Originals below ME 10 / TE 20 (characters' own and the home corp's); reaction
    formulas are left out. Ones you can invent from come first."""
    corp = _home_corp_ids(db)
    rows = [b for b in db.scalars(select(Blueprint).where(Blueprint.quantity == -1))
            if (b.material_efficiency < MAX_ME or b.time_efficiency < MAX_TE)
            and (b.owner_type == "character" or b.owner_id in corp)]
    if not rows:
        return []
    ids = {b.type_id for b in rows}
    reactions = set(db.scalars(select(SdeActivity.blueprint_type_id).where(
        SdeActivity.blueprint_type_id.in_(ids), SdeActivity.activity == "reaction")))
    inv = set(db.scalars(select(SdeProduct.blueprint_type_id).where(
        SdeProduct.blueprint_type_id.in_(ids), SdeProduct.activity == "invention")))
    names = {t.type_id: t.name for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(ids)))}
    from app.models import Character
    who = {c.character_id: c.name for c in db.scalars(select(Character))}
    who |= {c.corporation_id: (c.name or str(c.corporation_id)) for c in db.scalars(select(Corporation))}
    out = []
    for b in rows:
        if b.type_id in reactions:
            continue
        out.append({"type_id": b.type_id, "name": names.get(b.type_id, f"Type {b.type_id}"),
                    "owner": who.get(b.owner_id, str(b.owner_id)), "me": b.material_efficiency,
                    "te": b.time_efficiency, "invent": b.type_id in inv,
                    "gap": (MAX_ME - b.material_efficiency) + (MAX_TE - b.time_efficiency) / 2})
    out.sort(key=lambda r: (not r["invent"], -r["gap"], r["name"]))
    return out[:limit]


def owned_map(db: Session) -> dict[int, str]:
    """Blueprints you hold, by type: 'BPO' when any original is held, else 'BPC'."""
    out: dict[int, str] = {}
    for tid, q in db.execute(select(Blueprint.type_id, Blueprint.quantity)):
        if q == -1:
            out[tid] = "BPO"
        else:
            out.setdefault(tid, "BPC")
    return out


MAX_CANDIDATES = 250      # keeps a wide scan from taking minutes


def candidates(db: Session, kind: str, scope: str = "") -> list[int]:
    """Tech I blueprints a preset looks at. Ships: every one with an invention route;
    modules and rigs: the ones you hold. `scope` narrows either: 'mine' (you hold the
    blueprint), 'not' (you don't), 'all' (no filter)."""
    inv = {bp for bp, _n in adv.invention_blueprints(db)}
    mine = set(owned_map(db))
    scope = scope or ("all" if kind == "ships" else "mine")
    pool = inv & mine if scope == "mine" else (inv - mine if scope == "not" else inv)
    if kind == "ships":
        ships = set(db.scalars(select(SdeType.type_id).where(SdeType.category_id == SHIP_CATEGORY)))
        out = []
        for bp in pool:
            rt = adv.route(db, bp)
            if rt and any(t.item_id in ships for t in rt.targets):
                out.append(bp)
        return out[:MAX_CANDIDATES]
    return sorted(pool)[:MAX_CANDIDATES]


async def rank(db_factory, kind: str, basis: str = "jita", limit: int = 20, scope: str = "") -> list[dict]:
    """The best Tech I blueprints to invent from, best expected profit per attempt first.
    "modules" ranks per hour of invention time instead (quick turnover)."""
    with db_factory() as db:
        bps = candidates(db, kind, scope)
        held = owned_map(db)
        ids: set[int] = set()
        routes = {bp: adv.route(db, bp) for bp in bps}
        from app.services import mfg
        rec = mfg.recipes(db)
        for rt in routes.values():
            if rt is None:
                continue
            ids |= set(rt.datacores)
            for t in rt.targets:
                ids.add(t.item_id)
                ids |= set(rec[t.item_id].materials) if t.item_id in rec else set()
        ids |= {d.type_id for d in adv.decryptors(db)}
    await adv.ensure_prices(ids)
    rows = []
    with db_factory() as db:
        notes = supply.latest_notes(db, "bpc")
        for bp in bps:
            rt = routes.get(bp)
            if rt is None:
                continue
            for t in rt.targets:
                ev = adv.evaluate(db, bp, t.blueprint_id, basis=basis)
                if not ev or not ev["complete"]:
                    continue
                o = ev["chosen"]
                note = notes.get(t.item_id)
                sell_bpc = note.value * o.runs if note and note.value else 0.0
                hours = max(rt.seconds / 3600, 0.01)
                rows.append({"bp": bp, "target": t.blueprint_id, "name": t.name, "t1": rt.name,
                             "dec": o.name, "chance": o.chance, "runs": o.runs, "me": o.me, "te": o.te,
                             "profit_bpc": o.profit_bpc, "ev": o.ev_attempt, "per_hour": o.ev_attempt / hours,
                             "per_success": o.per_success, "sell_bpc": sell_bpc,
                             "winner": ("Sell BPC" if sell_bpc > o.profit_bpc else "Build") if sell_bpc else "Build",
                             "owned": held.get(bp, "")})
    key = "per_hour" if kind == "modules" else "ev"
    rows = [r for r in rows if r[key] > 0]
    rows.sort(key=lambda r: -r[key])
    return rows[:limit]
