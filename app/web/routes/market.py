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
                        MapSystem, MarketBest, MarketOrder, PiColony, WalletTransaction)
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

# The five Planet Management skills, by how much they matter for running six full colonies.
PI_SKILLS = [("Interplanetary Consolidation", "planets", 5), ("Command Center Upgrades", "CC level", 5),
             ("Planetology", "scan", 5), ("Advanced Planetology", "scan", 5), ("Remote Sensing", "range", 5)]


def pi_readiness(levels: dict[str, int]) -> dict:
    ic = levels.get("Interplanetary Consolidation", 0)
    ccu = levels.get("Command Center Upgrades", 0)
    got = sum(min(levels.get(n, 0), lv) for n, _w, lv in PI_SKILLS)
    full = sum(lv for _n, _w, lv in PI_SKILLS)
    core = (ic + ccu) / 10                      # 6 planets and a level 5 command centre
    return {"pct": round(got / full * 100), "core_pct": round(core * 100), "planets": 1 + ic,
            "cc": ccu, "levels": {n: levels.get(n, 0) for n, _w, _l in PI_SKILLS}}


@router.get("/pi")
def pi_page(request: Request, db: Session = Depends(get_db)):
    now = utcnow()
    chars = list(db.scalars(select(Character).order_by(Character.name)))
    names = {e.entity_id: e.name for e in db.scalars(select(EntityName).where(
        EntityName.name.in_([n for n, _w, _l in PI_SKILLS])))}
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
        rows.append({"character": ch, "ready": pi_readiness(levels.get(ch.character_id, {})),
                     "colonies": cols, "next_end": min((x["next_end"] for x in cols if x["next_end"]), default=None)})
    rows.sort(key=lambda r: (r["next_end"] is None, r["next_end"] or now, r["character"].name))
    return render(request, "pi.html", rows=rows, now=now, scopes=scope_status(db), skills=PI_SKILLS)
