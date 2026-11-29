"""Manufacturing: where materials come from and what products are worth.

- Prices per material group (Jita buy or sell, plus shipping to the build hub if wanted).
- Selling: market price or a price set by hand (kept with history), less broker fee and
  sales tax for the market you sell in.
- Blueprint copy costs per run (kept with history).
- Stockpiles (watched asset places) and jobs already running: what they cover.
- Blueprints the plan needs against the originals and copies you own.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (AssetWatch, Blueprint, IndustryJob, MarketPrice, MfgPriceNote, SdeType,
                        SyncState)

PRICE_SOURCES = {"buy": "Jita buy", "sell": "Jita sell"}
SELL_MODES = {"order": "Sell order (broker fee + sales tax)",
              "instant": "Sell to buy orders (sales tax only)",
              "exempt": "No fees (contract / corp sale)"}
DEFAULT_MARKETS = [{"name": "Jita", "broker": 1.5, "tax": 3.37},
                   {"name": "FTN", "broker": 1.0, "tax": 3.37}]
JOB_ACTIVITIES = {1: "manufacturing", 9: "reaction", 11: "reaction"}
RUNNING = ("active", "ready", "paused")


# ------------------------------------------------------------------ buying

def source_for(s: dict, group_id: int | None) -> tuple[str, bool]:
    """(buy | sell, add shipping?) for a material group, falling back to the default."""
    v = (s.get("group_sources") or {}).get(str(group_id)) or ""
    side, _, ship = v.partition("+")
    if side not in PRICE_SOURCES:
        side = s.get("price_source", "buy") if s.get("price_source") in PRICE_SOURCES else "buy"
        ship = "ship" if s.get("ship_default") else ""
    return side, ship == "ship"


def material_prices(db: Session, ids, s: dict, hub: str,
                    adjusted: dict[int, float]) -> tuple[dict[int, float], dict[int, dict]]:
    """{type: ISK each} and {type: how it was worked out}. A missing side falls back to
    the other side, then to CCP's average."""
    ids = set(ids)
    rows = {p.type_id: p for p in db.scalars(select(MarketPrice).where(MarketPrice.type_id.in_(ids)))} if ids else {}
    tinfo = {t.type_id: t for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(ids)))} if ids else {}
    route = (s.get("shipping") or {}).get(hub) or {}
    per_m3 = float(route.get("isk_m3") or 0)
    coll = float(route.get("collateral_pct") or 0)
    price, detail = {}, {}
    for tid in ids:
        t = tinfo.get(tid)
        side, ship = source_for(s, t.group_id if t else None)
        row = rows.get(tid)
        base, label = None, PRICE_SOURCES[side]
        if row is not None:
            first, other = (row.jita_buy, row.jita_sell) if side == "buy" else (row.jita_sell, row.jita_buy)
            base = first
            if not base and other:
                base, label = other, PRICE_SOURCES["sell" if side == "buy" else "buy"] + " (no " + PRICE_SOURCES[side].split()[1] + " orders)"
        if not base and adjusted.get(tid):
            base, label = adjusted[tid], "CCP average (no Jita price yet)"
        if not base:
            continue
        vol = (t.packaged_volume or t.volume or 0) if t else 0
        ship_isk = (vol * per_m3 + base * coll / 100) if ship and (per_m3 or coll) else 0.0
        price[tid] = base + ship_isk
        detail[tid] = {"base": base, "source": label, "ship": ship_isk, "volume": vol,
                       "updated": row.updated_at if row is not None else None}
    return price, detail


def prices_age(db: Session, ids) -> datetime | None:
    """When the oldest Jita price among these was fetched (None if none are)."""
    ids = set(ids)
    if not ids:
        return None
    return db.scalar(select(func.min(MarketPrice.updated_at)).where(MarketPrice.type_id.in_(ids)))


def unpriced(db: Session, ids, max_age) -> set[int]:
    """Types with no Jita price, or one older than max_age (for a background refresh)."""
    from app.db import utcnow
    ids = set(ids)
    fresh = set(db.scalars(select(MarketPrice.type_id).where(
        MarketPrice.type_id.in_(ids), MarketPrice.updated_at >= utcnow() - max_age))) if ids else set()
    return ids - fresh


# ------------------------------------------------------------------ hand-set prices

def latest_notes(db: Session, kind: str, ids=None) -> dict[int, MfgPriceNote]:
    q = select(MfgPriceNote).where(MfgPriceNote.kind == kind)
    if ids is not None:
        q = q.where(MfgPriceNote.type_id.in_(set(ids)))
    out: dict[int, MfgPriceNote] = {}
    for n in db.scalars(q.order_by(MfgPriceNote.set_at, MfgPriceNote.id)):
        out[n.type_id] = n                       # the newest wins
    return out


def history(db: Session, kind: str, type_id: int, limit: int = 20) -> list[MfgPriceNote]:
    return list(db.scalars(select(MfgPriceNote).where(
        MfgPriceNote.kind == kind, MfgPriceNote.type_id == type_id)
        .order_by(MfgPriceNote.set_at.desc(), MfgPriceNote.id.desc()).limit(limit)))


def add_note(db: Session, kind: str, type_id: int, value: float, note: str = "") -> MfgPriceNote:
    from app.db import utcnow
    row = MfgPriceNote(kind=kind, type_id=type_id, value=value, note=note[:200], set_at=utcnow())
    db.add(row)
    db.flush()
    return row


# ------------------------------------------------------------------ selling

def market(s: dict, name: str | None = None) -> dict:
    markets = s.get("markets") or DEFAULT_MARKETS
    name = name or s.get("sell_market") or markets[0]["name"]
    return next((m for m in markets if m["name"] == name), markets[0])


def sell_fee_pct(s: dict, mode: str | None = None, market_name: str | None = None) -> float:
    mode = mode or s.get("sell_mode", "order")
    m = market(s, market_name)
    if mode == "exempt":
        return 0.0
    return float(m.get("tax") or 0) + (float(m.get("broker") or 0) if mode == "order" else 0.0)


def sell_prices(db: Session, ids, s: dict) -> dict[int, dict]:
    """{product: {gross, net, source, note}}: a price set by hand wins, else Jita."""
    ids = set(ids)
    notes = latest_notes(db, "sell", ids)
    rows = {p.type_id: p for p in db.scalars(select(MarketPrice).where(MarketPrice.type_id.in_(ids)))} if ids else {}
    fee = sell_fee_pct(s)
    side = s.get("sell_source", "sell")
    out = {}
    for tid in ids:
        n = notes.get(tid)
        if n is not None and n.value <= 0:
            n = None                                   # cleared: back to the market price
        row = rows.get(tid)
        mkt = None
        if row is not None:
            mkt = (row.jita_sell or row.jita_buy) if side == "sell" else (row.jita_buy or row.jita_sell)
        gross, source = (n.value, "your price") if n is not None else (mkt, PRICE_SOURCES.get(side, "Jita sell"))
        if not gross:
            out[tid] = {"gross": None, "net": None, "source": "no price", "note": None,
                        "market": mkt, "fee_pct": fee}
            continue
        out[tid] = {"gross": gross, "net": gross * (1 - fee / 100), "source": source, "note": n,
                    "market": mkt, "fee_pct": fee}
    return out


# ------------------------------------------------------------------ stockpiles and jobs

def stockpiles(db: Session) -> list[AssetWatch]:
    return list(db.scalars(select(AssetWatch).order_by(AssetWatch.label, AssetWatch.id)))


def stock(db: Session, which: str) -> dict[int, int]:
    """Units on hand: which = "all" (every watched place) or "w<watch id>". For "all",
    goods held for other people's open bulk jobs are taken off, like on the Materials page
    (which place holds them isn't known, so one stockpile keeps its full count)."""
    if not which:
        return {}
    from app.web.routes.assets import _context, material_places
    wid = int(which[1:]) if which.startswith("w") and which[1:].isdigit() else None
    out: dict[int, int] = {}
    for tid, rows in material_places(db, "watched", _context(db)).items():
        if wid is None:
            n = sum(r["qty"] for r in rows)
        else:
            n = sum(r["qty"] for r in rows if r["watch_id"] == wid)
        if n > 0:
            out[tid] = n
    return out


def assets_synced(db: Session) -> tuple[datetime | None, datetime | None]:
    """(oldest, newest) successful asset sync among characters and corps."""
    q = select(func.min(SyncState.last_success_at), func.max(SyncState.last_success_at)).where(
        SyncState.key.like("assetsync:%"), SyncState.last_success_at.is_not(None))
    lo, hi = db.execute(q).one()
    return lo, hi


def running_jobs(db: Session, recipes: dict) -> tuple[dict[int, int], dict[int, list[IndustryJob]]]:
    """Units coming out of manufacturing and reaction jobs that are running (or done but
    not delivered), per product."""
    units: dict[int, int] = defaultdict(int)
    jobs: dict[int, list[IndustryJob]] = defaultdict(list)
    for j in db.scalars(select(IndustryJob).where(IndustryJob.status.in_(RUNNING),
                                                  IndustryJob.activity_id.in_(list(JOB_ACTIVITIES)))):
        if not j.product_type_id:
            continue
        r = recipes.get(j.product_type_id)
        units[j.product_type_id] += (j.runs or 0) * (r.units_per_run if r else 1)
        jobs[j.product_type_id].append(j)
    return dict(units), dict(jobs)


# ------------------------------------------------------------------ blueprints

def coverage(db: Session, steps) -> list[dict]:
    """Per blueprint the plan uses: runs and copies needed, and what you own."""
    need: dict[int, dict] = {}
    for st in steps:
        bp = st.recipe.blueprint_type_id
        d = need.setdefault(bp, {"blueprint_type_id": bp, "products": [], "runs": 0, "copies": 0,
                                 "activity": st.recipe.activity, "bpo_planned": False,
                                 "me": st.me, "te": st.te})
        d["products"].append(st.type_id)
        d["runs"] += st.runs
        d["copies"] += 0 if st.bpo or st.recipe.activity == "reaction" else len(st.jobs)
        d["bpo_planned"] = d["bpo_planned"] or st.bpo or st.recipe.activity == "reaction"
    if not need:
        return []
    owned: dict[int, list[Blueprint]] = defaultdict(list)
    for b in db.scalars(select(Blueprint).where(Blueprint.type_id.in_(list(need)))):
        owned[b.type_id].append(b)
    out = []
    for bp, d in need.items():
        bs = owned.get(bp, [])
        originals = [b for b in bs if not b.is_copy]
        copies = [b for b in bs if b.is_copy]
        copy_runs = sum(max(b.runs, 0) for b in copies)
        best = max(bs, key=lambda b: (b.material_efficiency, b.time_efficiency), default=None)
        if originals:
            status = "original"
        elif copy_runs >= d["runs"]:
            status = "covered"
        elif copy_runs:
            status = "short"
        else:
            status = "missing"
        d.update({"originals": len(originals), "copies_owned": len(copies), "copy_runs": copy_runs,
                  "short_runs": 0 if status in ("original", "covered") else d["runs"] - copy_runs,
                  "best_me": best.material_efficiency if best else None,
                  "best_te": best.time_efficiency if best else None, "status": status,
                  "me_low": bool(best) and best.material_efficiency < d["me"]})
        out.append(d)
    order = {"missing": 0, "short": 1, "covered": 2, "original": 3}
    return sorted(out, key=lambda d: (order[d["status"]], -d["runs"]))


# ------------------------------------------------------------------ hauling between stockpiles

def stock_by_place(db: Session) -> dict[int, dict[int, int]]:
    """{watch id: {type: units}} for every watched place."""
    from app.web.routes.assets import _context, material_places
    out: dict[int, dict[int, int]] = defaultdict(dict)
    for tid, rows in material_places(db, "watched", _context(db)).items():
        for r in rows:
            if r["watch_id"] and r["qty"] > 0:
                out[r["watch_id"]][tid] = out[r["watch_id"]].get(tid, 0) + r["qty"]
    return dict(out)


def watch_system(db: Session, w: AssetWatch) -> str:
    """The solar system a watched place is in (for jump routes)."""
    from app.models import Asset, Location, MapSystem
    if w.kind == "system":
        s = db.get(MapSystem, w.target_id)
        return s.name if s else ""
    site = w.target_id
    if w.kind == "container":
        a = db.get(Asset, w.target_id)
        site = a.site_id if a else None
    loc = db.get(Location, site) if site else None
    return (loc.system_name or "") if loc else ""


def allocate(wanted: dict[int, int], places: dict[int, dict[int, int]]) -> dict[int, dict[int, int]]:
    """Split what's wanted across other places, the one holding most of each item first.
    Returns {watch id: {type: units}}."""
    out: dict[int, dict[int, int]] = defaultdict(dict)
    for tid, n in wanted.items():
        for wid, held in sorted(places.items(), key=lambda kv: -kv[1].get(tid, 0)):
            if n <= 0:
                break
            take = min(held.get(tid, 0), n)
            if take > 0:
                out[wid][tid] = take
                n -= take
    return {w: d for w, d in out.items() if d}


def haul_lists(db: Session, moves: dict[int, dict[int, int]], price: dict[int, float],
               names: dict[int, str]) -> list[dict]:
    """One list per place to haul from: items, m3 (packaged), value, its system."""
    watches = {w.id: w for w in db.scalars(select(AssetWatch).where(AssetWatch.id.in_(list(moves))))} if moves else {}
    ids = {t for d in moves.values() for t in d}
    tinfo = {t.type_id: t for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(ids)))} if ids else {}
    out = []
    for wid, items in moves.items():
        w = watches.get(wid)
        rows = []
        for tid, n in sorted(items.items(), key=lambda kv: names.get(kv[0], "")):
            t = tinfo.get(tid)
            vol = ((t.packaged_volume or t.volume or 0) if t else 0) * n
            rows.append({"type_id": tid, "name": names.get(tid, f"Type {tid}"), "qty": n,
                         "m3": vol, "value": n * price.get(tid, 0)})
        out.append({"watch_id": wid, "label": (w.label if w else "") or f"Watched place {wid}",
                    "system": watch_system(db, w) if w else "", "items": rows,
                    "m3": sum(r["m3"] for r in rows), "value": sum(r["value"] for r in rows)})
    return sorted(out, key=lambda h: -h["value"])
