"""Industry › Market (your orders: undercut, days of stock) and Industry › Planets (PI)."""
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.esi.sso import MORE_SCOPES
from app.models import (Character, CharacterSkill, Corporation, EntityName, EsiToken, Location,
                        MarketBest, MarketOrder, SdeType, WalletTransaction)
from app.security import require_csrf, require_user
from app.services.assets import type_names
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
def market_page(request: Request, db: Session = Depends(get_db, scope="function")):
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
def pi_page(request: Request, background: BackgroundTasks, sort: str = "soon", db: Session = Depends(get_db, scope="function")):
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
    from app.services import pi
    if pi.missing_schematics(db):
        background.add_task(pi.resolve_schematics_bg)       # names show on the next visit
    by_char = pi.colonies(db, now)
    led = pi.ledger(db, now)
    for lst in by_char.values():
        for c in lst:
            c["value"] = led["planets"].get((c["colony"].character_id, c["colony"].planet_id))
    rows = []
    for ch in chars:
        cols = by_char.get(ch.character_id, [])
        if not cols and not levels.get(ch.character_id):
            continue
        lv = levels.get(ch.character_id, {})
        rows.append({"character": ch, "ready": pi_readiness(lv), "deluge": deluge_readiness(lv), "colonies": cols,
                     "due": min((x["due"] for x in cols), default=9999),
                     "attention": sum(1 for x in cols if x["attention"])})
    if sort == "deluge":
        rows.sort(key=lambda r: (-r["deluge"]["pct"], -r["ready"]["pct"], r["character"].name))
    elif sort == "pi":
        rows.sort(key=lambda r: (-r["ready"]["pct"], -r["deluge"]["pct"], r["character"].name))
    else:
        sort = "soon"
        rows.sort(key=lambda r: (r["due"], r["character"].name))
    from app.services import sync_info
    # Pilots with no colonies are only there for their skills: folded away under the others.
    without = [r for r in rows if not r["colonies"]]
    rows = [r for r in rows if r["colonies"]]
    cols = [c for r in rows for c in r["colonies"]]
    # ISK a day after tax; a planet that can't be played forward counts what it makes now, before tax.
    day = sum(c["day"]["net"] if c["day"] else (c["value"] or {}).get("isk_h", 0) * 24 for c in cols)
    taxes: dict[int, dict] = {}
    typed = pi._json_setting(db, pi.TAX_KEY).get("set") or {}
    for c in cols:
        sid = c["colony"].solar_system_id
        t = taxes.setdefault(sid, {"id": sid, "name": c["system_name"], "n": 0, "rates": set(), "from": set(), "set": typed.get(str(sid))})
        t["n"] += 1
        t["rates"].add(c["tax"])
        t["from"].add(c["tax_from"])
    return render(request, "pi.html", rows=rows, without=without, day=day, ahead=sum(1 for c in cols if c["ahead"]), check=pi.accuracy(db),
                  taxes=sorted(taxes.values(), key=lambda t: t["name"]), now=now, scopes=scope_status(db), sort=sort, tot=pi.totals(by_char), led=led,
                  sync_feeds=sync_info.feeds(db, "industry"))


@router.post("/pi/tax")
async def pi_tax(request: Request, db: Session = Depends(get_db, scope="function")):
    """Your own export tax for each system; an empty field goes by the wallet again."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    from app.services import pi
    for k, v in form.items():
        if k.startswith("tax_") and k[4:].isdigit():
            pi.set_tax(db, int(k[4:]), str(v))
    db.commit()
    return RedirectResponse("/industry/pi", status_code=303)
