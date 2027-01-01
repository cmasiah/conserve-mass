"""Industry › Market (your orders: undercut, days of stock) and Industry › Planets (PI)."""
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.esi.sso import MORE_SCOPES
from app.models import (Character, CharacterSkill, Corporation, EntityName, EsiToken, Location,
                        MarketBest, MarketOrder, SdeType, WalletTransaction)
from app.security import require_csrf, require_user
from app.services.assets import type_names
from app.web.templating import flash, render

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


VIEWS = (("today", "Today"), ("planets", "Planets"), ("run", "Reset run"), ("map", "Map"), ("find", "Find"), ("compare", "Compare"), ("history", "History"))
TIERS = ((0, "All"), (1, "P1"), (2, "P2"), (3, "P3"), (4, "P4"))
GROUPS = (("pilot", "Pilot"), ("system", "System"), ("product", "Product"))


def _pilots(db: Session, by_char: dict[int, list[dict]]) -> list[dict]:
    """Every pilot with colonies or planet skills: what they run and how ready they are."""
    names = {e.entity_id: e.name for e in db.scalars(select(EntityName).where(EntityName.name.in_(ALL_SKILLS)))}
    for t in db.scalars(select(SdeType).where(SdeType.name.in_(ALL_SKILLS))):
        names.setdefault(t.type_id, t.name)
    levels: dict[int, dict[str, int]] = defaultdict(dict)
    if names:
        for s in db.scalars(select(CharacterSkill).where(CharacterSkill.skill_id.in_(list(names)))):
            levels[s.character_id][names[s.skill_id]] = s.active_level or 0
    rows = []
    for ch in db.scalars(select(Character).order_by(Character.name)):
        cols = by_char.get(ch.character_id, [])
        if not cols and not levels.get(ch.character_id):
            continue
        lv = levels.get(ch.character_id, {})
        deluge = deluge_readiness(lv)
        rows.append({"character": ch, "ready": pi_readiness(lv), "deluge": deluge, "colonies": cols,
                     "hauler": lv.get("Upwell Hauler", 0) if deluge["can_fly"] else 0,
                     "due": min((x["due"] for x in cols), default=9999), "attention": sum(1 for x in cols if x["attention"])})
    rows.sort(key=lambda r: (r["due"], r["character"].name))
    return rows


def _around(db: Session, cols: list[dict], days: int, hub: str, within: int, basis: str) -> dict:
    """The scanned planets near a hub and what they could make: for the Find and Map views."""
    from app.services import jump, mfg, mfg_supply, pi, pi_compare as cmp, pi_scan
    from app.services.hauling_v2 import pricing
    s = pricing.load_settings(db)
    at = jump.find_system(db, hub) if hub else None
    at = at or jump.find_system(db, s.home)
    hubs = sorted({s.home, *s.hubs, *(c["system_name"] for c in cols), *([at.name] if at else [])} - {""})
    dist = jump.gate_distances(db, at.system_id) if at else {}
    near = {x for x, d in dist.items() if d <= within}
    sch, every = pi.recipes(db), pi.all_goods(db)
    named = dict(db.execute(select(SdeType.type_id, SdeType.name).where(
        SdeType.type_id.in_(every | {t for x in sch.values() for t in (x["out"], *x["in"])}))).tuples().all())
    worth, _at = cmp.prices(db, every, basis, mfg_supply.home_market(db, mfg.settings(db))[0])
    found = pi_scan.scans(db, near | {c["colony"].solar_system_id for c in cols})
    digs = pi_scan.digs(sch, named, pi.tiers_of(db, every), worth)
    k, heads, known = pi_scan.per_head(cols, found, days)
    every_spot = pi_scan.free(db, found, cols, dist, digs, k, heads)          # (near the hub, and wherever you are already)
    spots = [p for p in every_spot if p["system_id"] in near or not near]
    return {"at": at, "hubs": hubs, "dist": dist, "digs": digs, "spots": spots, "all": every_spot, "known": known, "heads": heads, "every": every, "named": named, "tier": {d["id"]: d["tier"] for d in digs}}


@router.get("/pi")
def pi_page(request: Request, background: BackgroundTasks, view: str = "today", group: str = "pilot", days: int = 0,
            price: str = "", tier: int = 0, hub: str = "", within: int = 0, make: str = "",
            db: Session = Depends(get_db, scope="function")):
    from app.services import mfg, mfg_supply, pi, pi_compare as cmp, pi_page as pp, sync_info
    now = utcnow()
    view = view if view in dict(VIEWS) else "today"
    group = group if group in dict(GROUPS) else "pilot"
    asked = days
    within = within if 0 < within <= 12 else 12 if view == "map" else 5
    if days not in pp.PROGRAMS:                             # the length you picked last, in this browser
        kept = request.cookies.get("pi_days", "")
        days = int(kept) if kept.isdigit() and int(kept) in pp.PROGRAMS else 4
    if pi.missing_schematics(db):
        background.add_task(pi.resolve_schematics_bg)       # names show on the next visit
    by_char = pi.colonies(db, now)
    led = pi.ledger(db, now)
    everyone = _pilots(db, by_char)
    rows = [r for r in everyone if r["colonies"]]
    cols = []
    for r in rows:
        for c in r["colonies"]:
            c["value"] = led["planets"].get((c["colony"].character_id, c["colony"].planet_id))
            c["pilot"] = r["character"]
            cols.append(c)
    made = {t for c in cols if c["fc"] for t in c["fc"]["made"]} | {i["type_id"] for c in cols if not c["fc"] for p in c["pins"] for i in p.get("contents") or []}
    vol = pp.volumes(db, made)
    for c in cols:
        c["lane"] = pp.lane(c, vol, now)
        c["take"] = pp.goods(c, vol)
    # ISK a day after tax; a planet that can't be played forward counts what it makes now, before tax.
    ctx = {"day": sum(c["day"]["net"] if c["day"] else (c["value"] or {}).get("isk_h", 0) * 24 for c in cols),
           "pad": {"isk": sum(g["isk"] for c in cols for g in c["take"]), "m3": sum(g["m3"] for c in cols for g in c["take"])},
           "first": min((c["due"] for c in cols), default=None), "ahead": sum(1 for c in cols if c["ahead"])}
    if view == "today":
        todo = [n for c in cols if (n := pp.needs(c, c["lane"]["best"], days))]
        ctx["todo"] = sorted(todo, key=lambda n: (bool(n.get("later")), n["h"], -n["loss"]))
        ctx["ticks"] = [(h, now + timedelta(hours=h)) for h in range(0, pp.SPAN + 1, 24)]
        ctx["lanes"] = [{k: c["lane"][k] for k in ("isk", "m3", "best", "stop", "ends")} for c in cols]
        ctx["seg"] = pp.SEG
        every = pi.all_goods(db)
        ctx["builds"] = cmp.build_needs(db, every, cols, {t: n for t, n in db.execute(
            select(SdeType.type_id, SdeType.name).where(SdeType.type_id.in_(every))).tuples()}) if cols else []
    elif view == "planets":
        packs: dict[str, dict] = {}
        for c in cols:
            title = (c["pilot"].name if group == "pilot" else c["system_name"] if group == "system" else
                     ", ".join(sorted(c["names"].get(t, "") for t in c["fc"]["made"])) if c["fc"] and c["fc"]["made"] else "Other")
            p = packs.setdefault(title, {"title": title, "pilot": c["pilot"] if group == "pilot" else None, "colonies": []})
            p["colonies"].append(c)
        for p in packs.values():
            p["colonies"].sort(key=lambda c: c["due"])
            p["net"] = sum(c["day"]["net"] if c["day"] else 0 for c in p["colonies"])
            p["attention"] = sum(1 for c in p["colonies"] if c["attention"])
        ctx.update(packs=sorted(packs.values(), key=lambda p: p["colonies"][0]["due"]), group=group, groups=GROUPS, everyone=everyone)
    elif view == "run":
        from app.services import planner
        held = planner.reserved(db) if cols else {}
        ctx.update(runs=pp.runs(rows, vol, days, pp.destinations(db), held), programs=pp.PROGRAMS)
    elif view in ("map", "find"):
        from app.services import pi_scan
        basis = request.cookies.get("pi_price", "")
        basis = basis if basis in dict(cmp.BASES) else "buy"
        a = _around(db, cols, days, hub, within, basis)
        ctx.update(a=a, within=within, jumps_to=pi_scan.JUMPS, basis=dict(cmp.BASES)[basis], programs=pp.PROGRAMS)
        if view == "map":
            ctx["chart"] = pi_scan.chart(db, cols, a["spots"], a["at"], a["dist"], within)
        else:
            needs = [n for n in cmp.build_needs(db, a["every"], cols, a["named"]) if n["left"]]
            pick = next((d for d in a["digs"] if str(d["id"]) == make), None)
            rows_ = [{"spot": p, "make": o} for p in a["spots"] for o in [next((o for o in p["offers"] if not pick or o["id"] == pick["id"]), None)] if o]
            rows_.sort(key=lambda x: pi_scan.rank(x["spot"], x["make"]))
            dug = {d["id"] for d in a["digs"]}
            ctx.update(spots=rows_, pick=pick, short=[n for n in needs if n["id"] in dug],
                       plan=pi_scan.plan(everyone, a["all"], [n["id"] for n in needs if n["id"] in dug], within))
    elif view == "compare":
        bases = dict(cmp.BASES)
        basis = price if price in bases else request.cookies.get("pi_price", "")
        basis = basis if basis in bases else "buy"
        sch = pi.recipes(db)
        ids = {t for s in sch.values() for t in (s["out"], *s["in"])}
        named = dict(db.execute(select(SdeType.type_id, SdeType.name).where(SdeType.type_id.in_(ids))).tuples().all())
        home, home_name = mfg_supply.home_market(db, mfg.settings(db))
        worth, at = cmp.prices(db, pi.all_goods(db), basis, home)
        # Inputs at what buying them costs: nobody fills a day's need at the buy price.
        pay = worth if basis in ("sell", "home") else cmp.prices(db, pi.all_goods(db), "sell", home)[0]
        rates = sorted(c["tax"] for c in cols)
        tax, raw_h = rates[len(rates) // 2] if rates else pi.TAX_ASSUMED, cmp.raw_an_hour(cols, days)
        lines = cmp.rows(sch, named, pi.tiers_of(db, ids), pp.volumes(db, ids), worth, tax, days, raw_h,
                         max((c["colony"].upgrade_level for c in cols), default=5), pay)
        mine: dict[tuple[int, str], int] = defaultdict(int)
        for c in cols:
            for t in c["fc"]["made"] if c["fc"] else ():
                mine[(t, "factory" if any(r.get("brought") for r in c["raws"]) else "dug")] += 1
        tier = tier if tier in dict(TIERS) else 0
        ctx.update(lines=[x for x in lines if not tier or x["tier"] == tier], yours=cmp.yours(cols, lines), mine=mine, basis=basis, bases=cmp.BASES,
                   tier=tier, tiers=TIERS, programs=pp.PROGRAMS, tax=tax, raw_h=raw_h, priced_at=at, home_name=home_name)
    else:
        ctx["hist"] = pp.history(db, led, now)
    taxes: dict[int, dict] = {}
    typed = pi._json_setting(db, pi.TAX_KEY).get("set") or {}
    for c in cols:
        sid = c["colony"].solar_system_id
        t = taxes.setdefault(sid, {"id": sid, "name": c["system_name"], "n": 0, "rates": set(), "from": set(), "set": typed.get(str(sid))})
        t["n"] += 1
        t["rates"].add(c["tax"])
        t["from"].add(c["tax_from"])
    from app.services import pi_scan
    res = render(request, "pi.html", view=view, sheets=pi_scan.status(db), agree=pi_scan.agreement(db) if view in ("find", "map") else None, views=VIEWS, days=days, rows=rows, check=pi.accuracy(db), pilots=len(everyone),
                 taxes=sorted(taxes.values(), key=lambda t: t["name"]), now=now, scopes=scope_status(db), tot=pi.totals(by_char), led=led,
                 sync_feeds=sync_info.feeds(db, "industry"), **ctx)
    if asked in pp.PROGRAMS:
        res.set_cookie("pi_days", str(asked), max_age=365 * 86400, httponly=True, samesite="lax")
    if view == "compare" and price:
        res.set_cookie("pi_price", ctx["basis"], max_age=365 * 86400, httponly=True, samesite="lax")
    return res


@router.get("/pi/planet/{character_id}/{planet_id}/window")
def pi_planet(request: Request, character_id: int, planet_id: int, db: Session = Depends(get_db, scope="function")):
    """One planet close up, for the pop-up."""
    from app.services import pi, pi_page as pp
    now = utcnow()
    c = next((x for x in pi.colonies(db, now, only=(character_id, planet_id)).get(character_id, [])), None)
    if c is None:
        raise HTTPException(404)
    kept = request.cookies.get("pi_days", "")
    days = int(kept) if kept.isdigit() and int(kept) in pp.PROGRAMS else 4
    pilot = db.get(Character, character_id)
    return render(request, "partials/pi/planet.html", c=c, up=pp.close_up(db, c, now), raws=pp.advice(c, days), bring=pp.bring(c, days), days=days,
                  pilot=pilot.name if pilot else "", now=now)


@router.post("/pi/scan")
async def pi_scan_read(request: Request):
    """Read a scan sheet: the link you paste, or with none every sheet kept, again. Or forget one."""
    import asyncio
    from app.db import session_scope
    from app.services import pi_scan
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    link, gone = str(form.get("link", "")).strip()[:500], str(form.get("drop", ""))
    try:
        if gone:
            with session_scope() as db:
                pi_scan.drop(db, gone)
            return RedirectResponse("/industry/pi?view=find", status_code=303)
        with session_scope() as db:
            todo = [pi_scan.link_ids(link)] if link else [(x["id"], x["gid"]) for x in pi_scan.status(db)]
        if not todo:
            raise ValueError("Paste the sheet's link first")
        for sheet, gid in todo:
            title, planets = await asyncio.to_thread(pi_scan.read, sheet, gid)    # the network first, then one short write
            with session_scope() as db:
                pi_scan.store(db, sheet, gid, title, planets, utcnow())
    except ValueError as e:
        flash(request, str(e), "error")
    return RedirectResponse("/industry/pi?view=find", status_code=303)


@router.post("/pi/dest")
async def pi_dest(request: Request, db: Session = Depends(get_db, scope="function")):
    """Where a product goes when you haul it home: the sale hangar or the stockpile."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    from app.services import pi_page as pp
    if str(form.get("type_id", "")).isdigit():
        pp.set_destination(db, int(str(form["type_id"])), str(form.get("to", "")))
        db.commit()
    return RedirectResponse("/industry/pi?view=run", status_code=303)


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
