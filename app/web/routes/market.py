"""Industry › Market (your orders: undercut, days of stock) and Industry › Planets (PI)."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import timedelta

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.esi.sso import MORE_SCOPES
from app.models import (Character, CharacterSkill, Corporation, EntityName, EsiToken, Location,
                        MapSystem, MarketBest, MarketOrder, PiColony, SdeType, WalletTransaction)
from app.security import require_user
from app.services.assets import type_names
from app.services.charinfo import _dt
from app.web.templating import render

router = APIRouter(prefix="/industry", dependencies=[Depends(require_user)])
SELL_WINDOW = timedelta(days=14)


def scope_status(db: Session) -> dict:
    """How many linked characters have the wallet & PI scopes, and how many don't."""
    toks = list(db.scalars(select(EsiToken).where(EsiToken.is_valid.is_(True))))
    have = [t for t in toks if set(MORE_SCOPES) <= t.scope_set]
    return {"have": len(have), "missing": len(toks) - len(have)}


# ------------------------------------------------------------------ market

def order_rows(db: Session, now) -> list[dict]:
    orders = list(db.scalars(select(MarketOrder)))
    names = type_names(db, {o.type_id for o in orders})
    locs = {loc.location_id: loc for loc in db.scalars(select(Location).where(
        Location.location_id.in_({o.location_id for o in orders})))} if orders else {}
    who = {c.character_id: c.name for c in db.scalars(select(Character))}
    corps = {c.corporation_id: (c.ticker or c.name or str(c.corporation_id)) for c in db.scalars(select(Corporation))}
    # Sold per day over the last two weeks, per (owner, type), from wallet transactions.
    sold: dict[tuple, int] = defaultdict(int)
    for t in db.scalars(select(WalletTransaction).where(WalletTransaction.is_buy.is_(False),
                                                         WalletTransaction.date >= now - SELL_WINDOW)):
        sold[(t.owner_type, t.owner_id, t.type_id)] += t.quantity
    out = []
    for o in orders:
        b = db.get(MarketBest, (o.location_id, o.type_id))
        mine_best = b is not None and str(o.order_id) in (b.sell_ids or "").split(",")
        if o.is_buy:
            rival = b.best_buy if b else None
            beaten = rival is not None and rival > o.price
            gap = (rival - o.price) if beaten else 0.0
        else:
            rival = b.best_sell if b else None
            beaten = rival is not None and rival < o.price and not mine_best
            gap = (o.price - rival) if beaten else 0.0
        per_day = sold[(o.owner_type, o.owner_id, o.type_id)] / SELL_WINDOW.days
        loc = locs.get(o.location_id)
        out.append({
            "order": o, "name": names.get(o.type_id, f"Type {o.type_id}"),
            "where": loc.name if loc and loc.name else str(o.location_id),
            "who": corps.get(o.owner_id, str(o.owner_id)) if o.owner_type == "corporation"
            else who.get(o.owner_id, str(o.owner_id)),
            "rival": rival, "beaten": beaten, "gap": gap, "gap_pct": gap / o.price * 100 if o.price else 0,
            "checked": b.updated_at if b else None, "per_day": per_day,
            "days_left": (o.volume_remain / per_day) if per_day and not o.is_buy else None,
            "expires": o.issued + timedelta(days=o.duration) if o.issued else None,
            "value": o.price * o.volume_remain})
    return sorted(out, key=lambda r: (not r["beaten"], r["order"].is_buy, r["name"]))


@router.get("/market")
def market_page(request: Request, db: Session = Depends(get_db)):
    now = utcnow()
    rows = order_rows(db, now)
    sells = [r for r in rows if not r["order"].is_buy]
    return render(request, "market.html", rows=rows, now=now, scopes=scope_status(db),
                  listed=sum(r["value"] for r in sells), undercut=sum(1 for r in rows if r["beaten"]),
                  escrow=sum(r["value"] for r in rows if r["order"].is_buy))


# ------------------------------------------------------------------ planets

# (skill, short label, level for "ready"). Planets and command centre upgrades must be V to run
# six full colonies; the three scanning skills only need IV.
PI_SKILLS = [("Interplanetary Consolidation", "Planets", 5), ("Command Center Upgrades", "Command centre", 5),
             ("Planetology", "Planetology", 4), ("Advanced Planetology", "Adv. planetology", 4),
             ("Remote Sensing", "Remote sensing", 4)]
# The Deluge: Upwell Hauler V, Transport Ships I, Spaceship Command III and Industry V let you fly
# it; Transport Ships V is what makes it fully ready (its warp and cloak bonuses are per level).
DELUGE_FLY = {"Upwell Hauler": 5, "Transport Ships": 1, "Spaceship Command": 3, "Industry": 5}
DELUGE_SKILLS = [("Spaceship Command", "Spaceship cmd", 3), ("Industry", "Industry", 5),
                 ("Transport Ships", "Transport ships", 5), ("Upwell Hauler", "Upwell hauler", 5)]
ALL_SKILLS = [n for n, _s, _l in PI_SKILLS + DELUGE_SKILLS]


def _track(levels: dict[str, int], table) -> dict:
    items = [{"name": n, "short": short, "level": min(levels.get(n, 0), 5), "target": lv} for n, short, lv in table]
    got = sum(min(i["level"], i["target"]) for i in items)
    full = sum(i["target"] for i in items)
    return {"skills": items, "pct": round(got / full * 100)}


def pi_readiness(levels: dict[str, int]) -> dict:
    ic = levels.get("Interplanetary Consolidation", 0)
    ccu = levels.get("Command Center Upgrades", 0)
    out = _track(levels, PI_SKILLS)
    out.update({"planets": 1 + ic, "cc": ccu, "levels": {n: levels.get(n, 0) for n, _w, _l in PI_SKILLS}})
    return out


def deluge_readiness(levels: dict[str, int]) -> dict:
    out = _track(levels, DELUGE_SKILLS)
    out["can_fly"] = all(levels.get(n, 0) >= lv for n, lv in DELUGE_FLY.items())
    return out


@router.get("/pi")
def pi_page(request: Request, sort: str = "pi", db: Session = Depends(get_db)):
    now = utcnow()
    chars = list(db.scalars(select(Character).order_by(Character.name)))
    names = {e.entity_id: e.name for e in db.scalars(select(EntityName).where(EntityName.name.in_(ALL_SKILLS)))}
    for t in db.scalars(select(SdeType).where(SdeType.name.in_(ALL_SKILLS))):
        names.setdefault(t.type_id, t.name)
    by_name = {v: k for k, v in names.items()}
    levels: dict[int, dict[str, int]] = defaultdict(dict)
    if by_name:
        for s in db.scalars(select(CharacterSkill).where(CharacterSkill.skill_id.in_(list(by_name.values())))):
            levels[s.character_id][names[s.skill_id]] = s.active_level or 0
    colonies = list(db.scalars(select(PiColony)))
    systems = {m.system_id: m.name for m in db.scalars(select(MapSystem).where(
        MapSystem.system_id.in_({c.solar_system_id for c in colonies})))} if colonies else {}
    products = type_names(db, {p.get("product_type_id") for c in colonies for p in json.loads(c.pins or "[]")
                               if p.get("product_type_id")})
    per_char: dict[int, list[dict]] = defaultdict(list)
    for c in colonies:
        pins = json.loads(c.pins or "[]")
        extractors = []
        for p in pins:
            if p.get("product_type_id"):
                end = _dt(p.get("expiry_time"))
                extractors.append({"product": products.get(p["product_type_id"], str(p["product_type_id"])),
                                   "end": end, "left": (end - now) if end else None,
                                   "heads": p.get("heads"), "per_hour": (p.get("qty_per_cycle") or 0) * 3600 /
                                   (p.get("cycle_time") or 3600)})
        ends = [e["end"] for e in extractors if e["end"]]
        per_char[c.character_id].append({
            "colony": c, "system": systems.get(c.solar_system_id, str(c.solar_system_id)),
            "extractors": sorted(extractors, key=lambda e: e["end"] or now),
            "factories": sum(1 for p in pins if p.get("schematic_id")),
            "next_end": min(ends) if ends else None,
            "stopped": bool(ends) and min(ends) <= now})
    rows = []
    for ch in chars:
        cols = sorted(per_char.get(ch.character_id, []), key=lambda x: x["next_end"] or now + timedelta(days=999))
        if not cols and not levels.get(ch.character_id):
            continue
        lv = levels.get(ch.character_id, {})
        rows.append({"character": ch, "ready": pi_readiness(lv), "deluge": deluge_readiness(lv),
                     "colonies": cols, "next_end": min((x["next_end"] for x in cols if x["next_end"]), default=None)})
    if sort == "deluge":
        rows.sort(key=lambda r: (-r["deluge"]["pct"], -r["ready"]["pct"], r["character"].name))
    elif sort == "colonies":
        rows.sort(key=lambda r: (r["next_end"] is None, r["next_end"] or now, r["character"].name))
    else:
        sort = "pi"
        rows.sort(key=lambda r: (-r["ready"]["pct"], -r["deluge"]["pct"], r["character"].name))
    return render(request, "pi.html", rows=rows, now=now, scopes=scope_status(db), sort=sort)
