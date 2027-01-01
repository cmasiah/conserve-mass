"""Manufacturing: where materials come from and what products are worth.

- Prices per material group (Jita buy or sell, plus shipping to the build hub if wanted).
- Selling: market price or a price set by hand (kept with history), less broker fee and
  sales tax for the market you sell in.
- Blueprint copy costs per run (kept with history).
- Stockpiles (watched asset places) and jobs already running: what they cover.
- Blueprints the plan needs against the originals and copies you own.
"""
from __future__ import annotations

import bisect
import math

from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (AssetWatch, Blueprint, IndustryJob, MarketPrice, MfgPriceNote, SdeType,
                        SyncState)

PRICE_SOURCES = {"buy": "Jita buy", "sell": "Jita sell"}
# Buying can also walk Jita's sell orders for the quantity needed (big buys move price), or
# the home market's (Fountain): all of what is listed there ("fountain"), or only the orders
# under the usual price ("low"). What the home market cannot cover is bought the usual way.
BUY_SOURCES = {**PRICE_SOURCES, "depth": "Jita sell orders (depth)", "fountain": "Fountain market",
               "low": "Cheapest of the usual price and Fountain"}
HOME_SOURCES = ("fountain", "low")
HOME_BOOK_MAX_AGE_H = 6     # home market orders older than this are not priced from
JITA_REGION = 10000002
JITA_STATION = 60003760
DEPTH_MAX_AGE_MIN = 30
DEPTH_LEVELS = 200
DEFAULT_MARKETS = [{"name": "Jita", "broker": 1.5, "tax": 3.37},
                   {"name": "Fountain", "broker": 1.0, "tax": 3.37}]
MAX_MARKETS = 6
JOB_ACTIVITIES = {1: "manufacturing", 9: "reaction", 11: "reaction"}
RUNNING = ("active", "ready", "paused")


# ------------------------------------------------------------------ buying

# Materials are priced by category, top down. Depth walks Jita's sell orders for the
# quantity bought; "+ship" adds Import-from-Jita shipping.
CATEGORIES = [("minerals", "Minerals"), ("pi", "Planetary Industry"), ("moon", "Moon Materials"),
              ("ice", "Ice Products"), ("gas", "Gas"), ("salvage", "Salvage"),
              ("datacores", "Datacores"), ("commodities", "Commodities"), ("other", "Everything else")]
CATEGORY_DEFAULTS = {"gas": "depth+ship", "salvage": "depth+ship", "commodities": "depth+ship",
                     "datacores": "depth+ship"}

# Components are always built from their blueprints, never bought, and are valued at
# what they cost to build (EVE files them under Commodity, which would price them as
# trade goods with shipping).
ALWAYS_BUILD_GROUPS = {"Capital Construction Components", "Advanced Capital Construction Components",
                       "Construction Components", "Structure Components", "Subsystem Components",
                       "Hybrid Tech Components"}

# Shopping-list extra and rounding apply to base materials only:
#   gentle: minerals, moon, ice, gas, salvage, planetary, fuel blocks and datacores -> a
#           tidy step (456 -> 500, 1,150 -> 1,200, 88,550 -> 90,000)
#   exact:  everything else (reaction intermediates, trade goods...) -> what's needed
# Fuel blocks and datacores used to jump 1-2-5-10 (98,765 with 15% extra -> 200,000), which
# tied up ISK for nothing; they round like the rest now.
ROUND_GENTLE = {"minerals", "moon", "ice", "gas", "salvage", "pi", "datacores"}
ROUND_GENTLE_GROUPS = {"Fuel Block", "Datacores"}


def round_rule(cat: str | None, group: str | None) -> str:
    if cat in ROUND_GENTLE or (group or "") in ROUND_GENTLE_GROUPS:
        return "gentle"
    return "exact"
SOURCE_CHOICES = {"buy": "JBV", "sell": "JSV", "depth": "Market depth", "depth+ship": "Depth + shipping",
                  "fountain": "Fountain market", "low": "Cheapest: JBV or Fountain"}
SOURCE_SHORT = {"buy": "JBV", "sell": "JSV", "depth": "Depth", "fountain": "Fountain", "low": "Fountain / JBV"}


def category_of(group_name: str, category_name: str) -> str:
    """Which pricing category an item falls in, from its group and category names."""
    g, c = (group_name or "").lower(), (category_name or "").lower()
    if g == "mineral":
        return "minerals"
    if c.startswith("planetary"):
        return "pi"
    if g == "moon materials":
        return "moon"
    if g == "ice product":
        return "ice"
    if "gas" in g or "cloud" in g or "fullerene" in g:
        return "gas"
    if "salvage" in g:
        return "salvage"
    if g == "datacores":
        return "datacores"
    if c == "commodity":
        return "commodities"
    return "other"


def groups_for(db: Session, ids) -> dict[int, str]:
    """{type: its group name} (from the blueprint data)."""
    from app.models import SdeGroup
    ids = set(ids)
    if not ids:
        return {}
    types = list(db.scalars(select(SdeType).where(SdeType.type_id.in_(ids))))
    groups = {g.group_id: g.name for g in db.scalars(select(SdeGroup).where(
        SdeGroup.group_id.in_({t.group_id for t in types})))}
    return {t.type_id: groups.get(t.group_id, "") for t in types}


# Rules by item or group: an entry is a group name ("Fuel Block"), an item name, or
# "t<type id>". Names match ignoring case and a trailing "s" ("fuel blocks" = "Fuel Block").
def rule_key(text: str) -> str:
    k = " ".join((text or "").lower().split())
    return k[:-1] if len(k) > 3 and k.endswith("s") else k


def rule_hit(entries, type_id: int, group: str, name: str = "") -> bool:
    if f"t{type_id}" in entries:
        return True
    keys = {rule_key(e) for e in entries if not (e[:1] == "t" and e[1:].isdigit())}
    return bool(keys) and ((bool(group) and rule_key(group) in keys) or (bool(name) and rule_key(name) in keys))


def rule_matches(entries, products: dict[int, tuple[str, str]]) -> list[dict]:
    """What each rule entry covers among buildable items ({type: (name, group)}):
    [{entry, n, names}] in entry order; n = 0 flags an entry that matches nothing."""
    out = []
    for e in entries:
        hit = sorted(nm for t, (nm, g) in products.items() if rule_hit([e], t, g, nm))
        out.append({"entry": e, "n": len(hit), "names": hit})
    return out


def fixed_price(s: dict, type_id: int, group: str) -> float | None:
    """A buy price you set for an item or its group (e.g. fuel blocks from a corp mate)."""
    fx = s.get("fixed_buy") or {}
    v = fx.get(f"t{type_id}")
    if v is None and group:
        v = fx.get(group)
    return float(v) if v else None


def categories_for(db: Session, ids) -> dict[int, str]:
    from app.models import SdeCategory, SdeGroup
    ids = set(ids)
    if not ids:
        return {}
    types = list(db.scalars(select(SdeType).where(SdeType.type_id.in_(ids))))
    groups = {g.group_id: g.name for g in db.scalars(select(SdeGroup).where(
        SdeGroup.group_id.in_({t.group_id for t in types})))}
    cats = {c.category_id: c.name for c in db.scalars(select(SdeCategory).where(
        SdeCategory.category_id.in_({t.category_id for t in types})))}
    return {t.type_id: category_of(groups.get(t.group_id, ""), cats.get(t.category_id, "")) for t in types}


ITEM_CYCLE = ("buy", "depth", "depth+ship")      # the per-item button: JBV → Depth → Depth + ship
ITEM_SOURCES = ITEM_CYCLE + HOME_SOURCES         # what one item can be set to (the Plan menu)


def source_for(s: dict, cat: str | None, type_id: int | None = None) -> tuple[str, bool]:
    """(buy | sell | depth, add shipping?) for an item: its own setting (the per-item
    button), else its material category's."""
    v = (s.get("item_sources") or {}).get(str(type_id)) if type_id is not None else None
    v = v or (s.get("cat_sources") or {}).get(cat or "other") or CATEGORY_DEFAULTS.get(cat or "other", "buy")
    side, _, ship = v.partition("+")
    if side not in BUY_SOURCES:
        side = "buy"
    return side, ship == "ship"


def usual_for(s: dict, cat: str | None, type_id: int | None = None) -> tuple[str, bool, str]:
    """(side, add shipping?, home mode) for an item. Home mode is "" or "fountain" / "low":
    then side is what prices the units the home market does not cover: the item's category
    source, or JBV when the category itself is set to the home market."""
    side, ship = source_for(s, cat, type_id)
    if side not in HOME_SOURCES:
        return side, ship, ""
    mode = side
    side, ship = source_for(s, cat)
    if side in HOME_SOURCES:
        side, ship = "buy", False
    return side, ship, mode


def shipping_rate(s: dict, direction: str = "import") -> dict:
    """{isk_m3, collateral_pct, discount_pct} for Import from / Export to Jita."""
    imp = {"isk_m3": 200.0, "collateral_pct": 0.5, "discount_pct": 0.0, **(s.get("import") or {})}
    if direction == "import" or s.get("export_same", True):
        return imp
    return {"isk_m3": 200.0, "collateral_pct": 0.5, "discount_pct": 0.0, **(s.get("export") or {})}


def ship_cost(rate: dict, volume: float, value: float) -> float:
    per_m3 = float(rate.get("isk_m3") or 0) * (1 - float(rate.get("discount_pct") or 0) / 100)
    return volume * per_m3 + value * float(rate.get("collateral_pct") or 0) / 100


def walk(levels: list, qty: int) -> tuple[float | None, int, float | None]:
    """Average price to buy qty off sell orders (cheapest first): (average, orders used,
    worst price paid). Past the listed volume the last price is assumed."""
    if not levels or qty <= 0:
        return None, 0, None
    left, cost, used, worst = qty, 0.0, 0, None
    for price, vol in levels:
        take = min(left, vol)
        cost += take * price
        left -= take
        used += 1
        worst = price
        if left <= 0:
            break
    if left > 0:
        cost += left * worst
    return cost / qty, used, worst


def take_home(levels: list, qty: int, usual: float | None, only_cheaper: bool) -> dict:
    """Buying qty off the home market's sell orders, cheapest first: {units, cost, avg,
    worst, rest}. only_cheaper stops at the first order that is not under the usual price
    (those units are better bought the usual way); rest is what is left to buy elsewhere."""
    left, cost, units, worst = max(qty, 0), 0.0, 0, None
    for price, vol in levels:
        if left <= 0 or (only_cheaper and usual is not None and price >= usual):
            break
        take = min(left, vol)
        cost += take * price
        units += take
        left -= take
        worst = price
    return {"units": units, "cost": cost, "avg": cost / units if units else None, "worst": worst, "rest": left}


def home_levels(db: Session, s: dict, ids) -> dict[int, tuple[list, object, int]]:
    """{type: (levels, fetched at, units listed)} in the home market, for items looked up
    recently enough to price from (an empty list: looked up, none for sale)."""
    import json as _json
    from datetime import timedelta
    from app.db import utcnow
    from app.models import HomeDepth
    ids = set(ids)
    loc, _name = home_market(db, s)
    if not loc or not ids:
        return {}
    out = {}
    for d in db.scalars(select(HomeDepth).where(HomeDepth.location_id == loc, HomeDepth.type_id.in_(ids),
                                                HomeDepth.updated_at >= utcnow() - timedelta(hours=HOME_BOOK_MAX_AGE_H))):
        lv = _json.loads(d.levels or "[]")
        out[d.type_id] = (lv, d.updated_at, sum(v for _p, v in lv))
    return out


def quotes(db: Session, s: dict, ids) -> dict[int, dict]:
    """What an item sells for in each place, side by side and before shipping or fees:
    {type: {jbv, jsv, ftn, listed (units for sale in the home market), best ("ftn" when its
    cheapest order is under both Jita prices)}}. Prices already kept: nothing is fetched."""
    ids = {t for t in ids if t}
    if not ids:
        return {}
    rows = {p.type_id: p for p in db.scalars(select(MarketPrice).where(MarketPrice.type_id.in_(ids)))}
    home = home_levels(db, s, ids)
    out = {}
    for t in ids:
        p, book = rows.get(t), home.get(t)
        real = p is not None and p.source != "esi"              # (CCP's average is no Jita price)
        jbv, jsv = (p.jita_buy, p.jita_sell) if real else (None, None)
        ftn = book[0][0][0] if book and book[0] else None
        jita = [x for x in (jbv, jsv) if x]
        out[t] = {"jbv": jbv, "jsv": jsv, "ftn": ftn, "listed": book[2] if book else None,
                  "best": "ftn" if ftn and jita and ftn < min(jita) else None}
    return out


def depth_levels(db: Session, ids) -> dict[int, tuple[list, object, int]]:
    """{type: (levels, fetched at, units listed)}."""
    import json as _json
    from app.models import MarketDepth
    ids = set(ids)
    out = {}
    for d in db.scalars(select(MarketDepth).where(MarketDepth.type_id.in_(ids))) if ids else []:
        lv = _json.loads(d.levels or "[]")
        out[d.type_id] = (lv, d.updated_at, sum(v for _p, v in lv))
    return out


async def ensure_depth(type_ids: set[int], force: bool = False) -> None:
    """Fetch Jita 4-4 sell orders per type (ESI, public). Network first, then one short
    write; skipped for types fetched in the last half hour."""
    import json as _json
    from datetime import timedelta
    from app.db import session_scope, utcnow
    from app.esi import client as esi
    from app.models import MarketDepth
    with session_scope() as db:
        fresh = set() if force else set(db.scalars(select(MarketDepth.type_id).where(
            MarketDepth.type_id.in_(type_ids),
            MarketDepth.updated_at >= utcnow() - timedelta(minutes=DEPTH_MAX_AGE_MIN))))
    got = {}
    for tid in sorted(set(type_ids) - fresh):
        try:
            orders = await esi.get(f"/markets/{JITA_REGION}/orders",
                                   params={"order_type": "sell", "type_id": tid})
        except esi.EsiError:
            continue
        lv = sorted(([o["price"], o["volume_remain"]] for o in orders or []
                     if o.get("location_id") == JITA_STATION and not o.get("is_buy_order")),
                    key=lambda x: x[0])[:DEPTH_LEVELS]
        got[tid] = lv
    if not got:
        return
    now = utcnow()
    with session_scope() as db:
        for tid, lv in got.items():
            db.merge(MarketDepth(type_id=tid, levels=_json.dumps(lv), updated_at=now))
        db.commit()


def material_prices(db: Session, ids, s: dict, hub: str, adjusted: dict[int, float],
                    qty: dict[int, int] | None = None) -> tuple[dict[int, float], dict[int, dict]]:
    """{type: ISK each} and {type: how it was worked out}. A missing side falls back to
    the other side, then to CCP's average. Groups priced by depth walk Jita's sell orders
    for `qty` (Jita sell until the order book or the quantity is known).

    The home market (Fountain) is checked for every item: detail["fountain"] says what is
    listed there and what buying its cheaper orders would save. With "auto_fountain" on, an
    item is bought there by itself when its orders cover the whole quantity for less than
    the usual price (never an item you set a price source for yourself, or a fixed price).
    An item or category set to the home market is priced from those orders, and the rest
    the usual way (detail["split"])."""
    ids = set(ids)
    qty = qty or {}
    depth = depth_levels(db, [t for t in ids if qty.get(t)])
    home = home_levels(db, s, ids)
    rows = {p.type_id: p for p in db.scalars(select(MarketPrice).where(MarketPrice.type_id.in_(ids)))} if ids else {}
    tinfo = {t.type_id: t for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(ids)))} if ids else {}
    rate = shipping_rate(s, "import")
    cats = categories_for(db, ids)
    grp = groups_for(db, ids)
    price, detail = {}, {}
    # A buy order in Jita pays the broker fee on top of its price (optional: see buy_order_fee).
    jita = next((m for m in (s.get("markets") or DEFAULT_MARKETS) if m["name"].lower() == "jita"), None) or {}
    buy_fee = float(jita.get("broker") or 0) / 100 if s.get("buy_order_fee") else 0.0
    auto_home = bool(s.get("auto_fountain", True))
    own = s.get("item_sources") or {}                   # items you set a price source for yourself
    for tid in ids:
        t = tinfo.get(tid)
        fx = fixed_price(s, tid, grp.get(tid, ""))
        if fx is not None:
            price[tid] = fx
            detail[tid] = {"base": fx, "source": "Your fixed price", "ship": 0.0, "volume": 0,
                           "short": "Fixed", "fixed": True, "category": cats.get(tid, "other"),
                           "updated": None}
            _home_offer(detail[tid], home.get(tid), qty.get(tid, 0), fx)
            continue
        side, ship, mode = usual_for(s, cats.get(tid), tid)
        want_side = side
        row = rows.get(tid)
        extra = {}
        if side == "depth":
            d = depth.get(tid)
            avg, used, worst = walk(d[0], qty.get(tid, 0)) if d else (None, 0, None)
            if avg:
                extra = {"depth": {"orders": used, "worst": worst, "top": d[0][0][0], "listed": d[2],
                                   "short": qty.get(tid, 0) > d[2], "updated": d[1]}}
            side = "sell"
        base, label = None, PRICE_SOURCES[side]
        if extra:
            base, label = avg, f"Jita sell orders, {extra['depth']['orders']} deep"
        elif row is not None:
            first, other = (row.jita_buy, row.jita_sell) if side == "buy" else (row.jita_sell, row.jita_buy)
            base = first
            if not base and other:
                base, label = other, PRICE_SOURCES["sell" if side == "buy" else "buy"] + " (no " + PRICE_SOURCES[side].split()[1] + " orders)"
            if base and row.source == "esi":
                # Jita could not be read: this is CCP's universe-wide average, not a Jita price
                label, extra = "CCP average (Jita prices unavailable)", {**extra, "ccp_avg": True}
        if not base and adjusted.get(tid):
            base, label = adjusted[tid], "CCP average (no Jita price yet)"
        if not base:
            continue
        vol = (t.packaged_volume or t.volume or 0) if t else 0
        ship_isk = ship_cost(rate, vol, base) if ship else 0.0
        # only a real Jita buy price is a buy order: not the sell side, depth or CCP's average
        broker = base * buy_fee if (want_side == "buy" and label == PRICE_SOURCES["buy"]) else 0.0
        price[tid] = base + ship_isk + broker
        detail[tid] = {"base": base, "source": label, "ship": ship_isk, "volume": vol, "broker": broker,
                       "ship_m3": float(rate.get("isk_m3") or 0) * (1 - float(rate.get("discount_pct") or 0) / 100) if ship else 0,
                       "ship_coll": float(rate.get("collateral_pct") or 0) if ship else 0,
                       "short": ("CCP avg" if extra.get("ccp_avg") else SOURCE_SHORT.get(want_side, "JBV")) + (" + ship" if ship else ""),
                       "category": cats.get(tid, "other"),
                       "updated": row.updated_at if row is not None else None, **extra}
        d = detail[tid]
        _home_offer(d, home.get(tid), qty.get(tid, 0), price[tid])
        if not mode and auto_home and qty.get(tid) and str(tid) not in own and home.get(tid):
            # all of it is listed there for less: buy it there, nobody has to click
            whole = take_home(home[tid][0], qty[tid], price[tid], only_cheaper=False)
            if not whole["rest"] and whole["cost"] < qty[tid] * price[tid]:
                mode, d["home_auto"] = "fountain", True
        if not mode:
            continue
        # Set to the home market: its orders first (all of them, or only the cheaper ones),
        # the rest at the usual price worked out above.
        d["home_mode"] = mode
        d["short"] = SOURCE_SHORT[mode]
        book = home.get(tid)
        if book is None:                            # not looked up yet: the usual price for now
            d["home_pending"] = True
            continue
        n = qty.get(tid, 0) or 1
        got = take_home(book[0], n, price[tid], only_cheaper=mode == "low")
        if not got["units"]:
            d["source"] = f"{label} (nothing {'cheaper ' if mode == 'low' and book[0] else ''}in the Fountain market)"
            continue
        usual = price[tid]
        price[tid] = (got["cost"] + got["rest"] * usual) / n
        d["split"] = {"units": got["units"], "avg": got["avg"], "worst": got["worst"], "rest": got["rest"],
                      "rest_price": usual, "rest_source": label}
        d.update({"base": price[tid], "ship": 0.0, "broker": 0.0, "ship_m3": 0, "ship_coll": 0,
                  "source": "Fountain market" + (f", rest {label}" if got["rest"] else "")})
    return price, detail


def _home_offer(d: dict, book, qty: int, usual: float) -> None:
    """Add detail["fountain"]: what the home market lists for this item, and what buying
    its orders under the usual price would save for this quantity."""
    if book is None:
        return
    levels, at, listed = book
    n = qty or 1
    cheap = take_home(levels, n, usual, only_cheaper=True)
    every = take_home(levels, n, usual, only_cheaper=False)
    d["fountain"] = {"top": levels[0][0] if levels else None, "listed": listed, "updated": at,
                     "units": cheap["units"], "avg": cheap["avg"],
                     "saves": cheap["units"] * usual - cheap["cost"] if cheap["units"] else 0.0,
                     "all_units": every["units"], "all_avg": every["avg"], "covers": every["rest"] == 0 and bool(levels)}


def prices_age(db: Session, ids) -> datetime | None:
    """When the oldest Jita price among these was fetched (None if none are)."""
    ids = set(ids)
    if not ids:
        return None
    return db.scalar(select(func.min(MarketPrice.updated_at)).where(MarketPrice.type_id.in_(ids)))


def depth_types(db: Session, ids, s: dict) -> set[int]:
    """Types whose group buys by depth."""
    ids = set(ids)
    if not ids:
        return set()
    cats = categories_for(db, ids)
    grp = groups_for(db, ids)
    return {t for t in ids if usual_for(s, cats.get(t), t)[0] == "depth"
            and fixed_price(s, t, grp.get(t, "")) is None}


def depth_wanted(db: Session, ids, s: dict) -> set[int]:
    """Types whose group buys by depth and whose order book is missing or stale."""
    from datetime import timedelta
    from app.db import utcnow
    want = depth_types(db, ids, s)
    have = {t for t, (_l, at, _n) in depth_levels(db, want).items()
            if at and at >= utcnow() - timedelta(minutes=DEPTH_MAX_AGE_MIN)}
    return want - have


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


def histories(db: Session, kind: str, ids, limit: int = 20) -> dict[int, list[MfgPriceNote]]:
    """history() for many items in one read: {item: its notes, newest first, at most limit}.
    Every item asked for is in the answer (an empty list when it has no notes)."""
    out: dict[int, list[MfgPriceNote]] = {t: [] for t in set(ids)}
    if not out:
        return out
    for n in db.scalars(select(MfgPriceNote).where(MfgPriceNote.kind == kind, MfgPriceNote.type_id.in_(set(out)))
                        .order_by(MfgPriceNote.set_at.desc(), MfgPriceNote.id.desc())):
        if len(out[n.type_id]) < limit:
            out[n.type_id].append(n)
    return out


def add_note(db: Session, kind: str, type_id: int, value: float, note: str = "") -> MfgPriceNote:
    from app.db import utcnow
    row = MfgPriceNote(kind=kind, type_id=type_id, value=value, note=note[:200], set_at=utcnow())
    db.add(row)
    db.flush()
    return row


# ------------------------------------------------------------------ selling

# How a product is sold. Capitals, freighters and the like go on a private contract at a
# flat price (no fees, no shipping: they're jumped or bridged to the buyer); everything
# else goes on the market, in Fountain (the home market structure) or Jita, whichever
# brings more after fees, and for Jita the shipping there.
SALE_CHANNELS = {"contract": "Contract (flat price)", "jbv": "Corp at JBV",
                 "fountain": "Fountain market", "jita": "Jita market", "best": "Best of Fountain / Jita"}
CONTRACT_GROUPS = {"Carrier", "Dreadnought", "Lancer Dreadnought", "Force Auxiliary", "Supercarrier",
                   "Titan", "Capital Industrial Ship", "Freighter", "Jump Freighter",
                   "Industrial Command Ship"}
HOME_MARKET_DEFAULT = "C-N4OD - Fountain of Life"


def default_channel(group: str) -> str:
    return "contract" if group in CONTRACT_GROUPS else "best"


def channel_for(s: dict, type_id: int, group: str) -> str:
    v = (s.get("sale_channels") or {}).get(str(type_id))
    return v if v in SALE_CHANNELS else default_channel(group)


def undercut(price: float | None) -> float | None:
    """One tick under a sell order: EVE only takes 4 significant digits on a price change
    (41,230,000 -> 41,220,000)."""
    if not price or price <= 0:
        return None
    exp = math.floor(math.log10(price))
    if price == 10 ** exp:      # 10,000 -> 9,999: just under a round number the finer tick applies
        exp -= 1
    tick = 10 ** max(exp - 3, -2)
    return round(price - tick, 2)


BOOK_MAX_AGE_H = 6          # an order book older than this isn't used to pick a selling price
BAIT_SHARE = 0.01           # orders that together hold under this share of what you sell are skipped


def jita_floor(levels: list, units: int = 0) -> float | None:
    """The Jita sell price to list under: the cheapest sell order, skipping orders too small
    to matter (together under 1% of what you're selling), so one unit put up at a silly price
    doesn't set the price for a whole batch. One unit to sell: simply the cheapest order."""
    if not levels:
        return None
    floor = max(1, math.ceil(max(0, units) * BAIT_SHARE))
    seen = 0
    for price, vol in levels:
        seen += vol
        if seen >= floor:
            return float(price)
    return float(levels[-1][0])


def books_wanted(db: Session, ids) -> set[int]:
    """Products whose Jita order book is missing or stale (it sets their selling price)."""
    from datetime import timedelta
    from app.db import utcnow
    ids = set(ids)
    have = {t for t, (_l, at, _n) in depth_levels(db, ids).items()
            if at and _aware(at) >= utcnow() - timedelta(minutes=DEPTH_MAX_AGE_MIN)}
    return ids - have


def _aware(d):
    from datetime import timezone
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def home_market(db: Session, s: dict) -> tuple[int | None, str]:
    """(location id, name) of the market structure you sell in (Fountain)."""
    from app.models import Location
    hm = s.get("home_market") or {}
    if hm.get("location_id"):
        return int(hm["location_id"]), hm.get("name") or str(hm["location_id"])
    from app.services import memo

    def default():                          # looked up by name: once a request, not once a caller
        loc = db.scalar(select(Location).where(Location.name.like(f"{HOME_MARKET_DEFAULT}%")))
        return (loc.location_id, loc.name) if loc else (None, HOME_MARKET_DEFAULT)
    return memo.remember(db, ("mfg", "home_market_default"), default)


def market_fee(s: dict, name: str) -> float:
    """Broker fee + sales tax (a sell order) for a market by name, as you set them."""
    m = next((m for m in (s.get("markets") or DEFAULT_MARKETS) if m["name"].lower() == name.lower()), None)
    if m is None:
        m = next(d for d in DEFAULT_MARKETS if d["name"].lower() == name.lower())
    return float(m.get("tax") or 0) + float(m.get("broker") or 0)


def sell_prices(db: Session, ids, s: dict, units: dict[int, int] | None = None) -> dict[int, dict]:
    """{product: {gross, net, source, note, channel, options, ...}} per unit.

    contract: your flat price as it is (no fees, no shipping); with none set there is no
    price (the Jita feed means nothing for a hull sold on contract). jbv: sold to corp members on a contract at Jita buy value, nothing off. fountain: one tick under the cheapest sell order in your home
    market structure (Jita's when it has none), less your Fountain fees. jita: one tick
    under Jita's cheapest sell, less your Jita fees and the shipping there. best: the one
    of those two that brings more. A price you set is used as the listing price.

    Jita's cheapest sell is read from its order book (see jita_floor: orders too small to
    matter for `units` are skipped); with no recent book, the feed's average of the cheapest
    5% stands in. Each answer carries home_at: when the Fountain price was read."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import MarketBest
    ids = set(ids)
    if not ids:
        return {}
    units = units or {}
    books = {t: lv for t, (lv, at, _n) in depth_levels(db, ids).items()
             if lv and at and _aware(at) >= utcnow() - timedelta(hours=BOOK_MAX_AGE_H)}
    notes = latest_notes(db, "sell", ids)
    jita = {p.type_id: p for p in db.scalars(select(MarketPrice).where(MarketPrice.type_id.in_(ids)))}
    home_id, home_name = home_market(db, s)
    home = {b.type_id: b for b in db.scalars(select(MarketBest).where(
        MarketBest.location_id == home_id, MarketBest.type_id.in_(ids)))} if home_id else {}
    tinfo = {t.type_id: t for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(ids)))}
    groups = groups_for(db, ids)
    rate = shipping_rate(s, "export")
    f_fee, j_fee = market_fee(s, "Fountain"), market_fee(s, "Jita")
    out = {}
    for tid in ids:
        n = notes.get(tid)
        if n is not None and n.value <= 0:
            n = None                                   # cleared: back to the market
        j = jita.get(tid)
        jita_sell = (j.jita_sell or j.jita_buy) if j is not None else None
        # What to list under in Jita: the real cheapest order when its book is known.
        jita_low = jita_floor(books.get(tid) or [], units.get(tid, 0)) or jita_sell
        h = home.get(tid)
        home_sell = h.best_sell if h is not None else None
        home_at = h.updated_at if h is not None else None
        channel = channel_for(s, tid, groups.get(tid, ""))
        if channel == "contract":
            gross = n.value if n is not None else None
            src = "your contract price"
            out[tid] = {"gross": gross, "net": gross, "source": src, "note": n, "market": jita_sell,
                        "fee_pct": 0.0, "export": 0.0, "channel": channel, "options": {},
                        "home": home_sell, "home_name": home_name} if gross else \
                {"gross": None, "net": None, "source": "no contract price set", "note": None, "market": jita_sell,
                 "fee_pct": 0.0, "export": 0.0, "channel": channel, "options": {}, "home": home_sell,
                 "home_name": home_name}
            continue
        if channel == "jbv":
            # Sold to corp members on a contract at Jita buy value: no fees, no shipping.
            jbv = (j.jita_buy if j is not None else None) or None
            out[tid] = {"gross": jbv, "net": jbv, "source": "Jita buy value (corp contract)" if jbv else "no Jita buy price yet",
                        "note": None, "market": jita_sell, "jbv": jbv, "fee_pct": 0.0, "export": 0.0,
                        "channel": channel, "options": {}, "home": home_sell, "home_name": home_name}
            continue
        vol = (tinfo[tid].packaged_volume or tinfo[tid].volume or 0) if tid in tinfo else 0
        opts = {}
        f_list = n.value if n is not None else undercut(home_sell or jita_low)
        if f_list:
            opts["fountain"] = {"gross": f_list, "fee_pct": f_fee, "export": 0.0,
                                "net": f_list * (1 - f_fee / 100),
                                "source": ("your price" if n is not None else
                                           f"undercut in {home_name}" if home_sell else "undercut Jita · Fountain empty")}
        j_list = n.value if n is not None else undercut(jita_low)
        if j_list:
            export = ship_cost(rate, vol, j_list)
            opts["jita"] = {"gross": j_list, "fee_pct": j_fee, "export": export,
                            "net": j_list * (1 - j_fee / 100) - export,
                            "source": "your price" if n is not None else "undercut in Jita"}
        if channel == "best":
            pick = max(opts, key=lambda k: opts[k]["net"]) if opts else None
        else:
            pick = channel if channel in opts else None
        o = opts.get(pick) if pick else None
        out[tid] = {"gross": o["gross"] if o else None, "net": o["net"] if o else None,
                    "source": o["source"] if o else "no price", "note": n, "market": jita_sell,
                    "fee_pct": o["fee_pct"] if o else 0.0, "export": o["export"] if o else 0.0,
                    "channel": channel, "sold_in": pick, "options": opts,
                    "home": home_sell, "home_name": home_name, "home_at": home_at if home_sell else None,
                    "jita_low": jita_low, "jita_book": tid in books}
    # Jita could not be read and CCP's universe-wide average stood in: say so on every sale
    # price that rests on it (not on your own price, a Fountain order or Jita's order book).
    for tid, v in out.items():
        j = jita.get(tid)
        if j is None or j.source != "esi" or v.get("note") is not None or not v.get("gross"):
            continue
        fed = v["channel"] == "jbv" or (tid not in books and (v.get("sold_in") == "jita" or not v.get("home")))
        if fed and v["channel"] != "contract":
            v["ccp_avg"] = True
            v["source"] = "CCP average (Jita prices unavailable)"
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


def job_systems(db: Session, jobs) -> dict[int, int | None]:
    """{job id: the system it runs in}, from the structure or station the job is in. None
    while that place has not been looked up yet (or cannot be: no access)."""
    from app.models import Location, MfgStructure
    ids = {i for j in jobs for i in (j.facility_id, j.location_id) if i}
    if not ids:
        return {j.job_id: None for j in jobs}
    where = {loc.location_id: loc.system_id for loc in db.scalars(select(Location).where(Location.location_id.in_(ids)))
             if loc.system_id}
    for st in db.scalars(select(MfgStructure).where(MfgStructure.structure_id.in_(ids))):
        if st.system_id:
            where.setdefault(st.structure_id, st.system_id)
    return {j.job_id: where.get(j.facility_id or 0) or where.get(j.location_id or 0) for j in jobs}


def running_jobs(db: Session, recipes: dict, systems: set[int] | None = None,
                 elsewhere: list | None = None, skip: dict | None = None) -> tuple[dict[int, int], dict[int, list[IndustryJob]]]:
    """Units coming out of manufacturing and reaction jobs that are running (or done but
    not delivered), per product. systems: only jobs in these systems count (your hubs): a
    job somewhere else does not feed a build here. A job whose place is not known yet is
    counted; it is left out once the place is known to be elsewhere. elsewhere: a list the
    jobs left out are added to. skip: {job id: runs} another committed build counts as its
    own (Planner): those runs are not coming for this list."""
    skip = {int(k): int(v) for k, v in (skip or {}).items()}
    units: dict[int, int] = defaultdict(int)
    jobs: dict[int, list[IndustryJob]] = defaultdict(list)
    rows = list(db.scalars(select(IndustryJob).where(IndustryJob.status.in_(RUNNING),
                                                     IndustryJob.activity_id.in_(list(JOB_ACTIVITIES)))))
    where = job_systems(db, rows) if systems is not None else {}
    for j in rows:
        if not j.product_type_id:
            continue
        if systems is not None and where.get(j.job_id) is not None and where[j.job_id] not in systems:
            if elsewhere is not None:
                elsewhere.append(j)
            continue
        r = recipes.get(j.product_type_id)
        runs = max(0, (j.runs or 0) - skip.get(j.job_id, 0))
        if not runs:
            continue
        units[j.product_type_id] += runs * (r.units_per_run if r else 1)
        jobs[j.product_type_id].append(j)
    for j in delivered_unseen(db):
        # Delivered, and the hangar it went to has not been read since: its output is in
        # neither list for up to an hour (the game lets assets be read once an hour), and
        # the plan would ask for it again. It counts here until a newer hangar read has it.
        if systems is not None and (job_systems(db, [j]).get(j.job_id) not in (None, *systems)):
            continue
        r = recipes.get(j.product_type_id)
        units[j.product_type_id] += max(0, (j.runs or 0) - skip.get(j.job_id, 0)) * (r.units_per_run if r else 1)
    return {t: n for t, n in units.items() if n}, dict(jobs)


UNSEEN_FOR = timedelta(hours=3)          # never longer than this, whatever the hangar reads do


def delivered_unseen(db: Session) -> list:
    """Jobs delivered a short while ago whose output no hangar read can hold yet: the read of
    the owner's assets on file was taken before the delivery. An asset list is a snapshot
    the game makes at most once an hour; the one on file was taken an hour before it expires."""
    from app.db import utcnow
    from app.models import JobHistory, SyncState
    now = utcnow()
    rows = list(db.scalars(select(JobHistory).where(JobHistory.status == "delivered", JobHistory.closed_at >= now - UNSEEN_FOR,
                                                    JobHistory.activity_id.in_(list(JOB_ACTIVITIES)))))
    out, taken_at = [], {}
    for j in rows:
        if not j.product_type_id:
            continue
        key = f"assetsync:{'corp' if j.owner_type == 'corporation' else 'char'}:{j.owner_id}"
        if key not in taken_at:
            st = db.get(SyncState, key)
            taken_at[key] = ((st.expires_at - timedelta(hours=1)) if st is not None and st.expires_at is not None
                             else (st.last_success_at if st is not None else None))
        snap = taken_at[key]
        aware = lambda d: d if d is None or d.tzinfo else d.replace(tzinfo=now.tzinfo)      # noqa: E731
        if snap is None or aware(snap) < aware(j.closed_at):
            out.append(j)
    return out


# ------------------------------------------------------------------ blueprints

def jobs_without_a_copy(jobs: list[int], copies: list[int]) -> list[int]:
    """The jobs (runs each) no owned copy can run. A job runs from ONE copy, so that copy
    needs at least the job's runs: ten 1-run copies do not cover one 10-run job. A copy with
    runs left over goes on to another job. Largest jobs first, each on the smallest copy
    that still fits it."""
    left = sorted(max(c, 0) for c in copies)
    out = []
    for runs in sorted(jobs, reverse=True):
        i = next((i for i, c in enumerate(left) if c >= runs), None)
        if i is None:
            out.append(runs)
            continue
        rest = left.pop(i) - runs
        if rest > 0:
            bisect.insort(left, rest)
    return out


def coverage(db: Session, steps, held: dict | None = None) -> list[dict]:
    """Per blueprint the plan uses: runs and copies needed, and what you own. Copies are
    matched job by job (see jobs_without_a_copy), not by adding up their runs. A copy that
    is in a running job is in use: it covers nothing more. held: {item: runs} other committed
    builds still have to install (Planner): their copies are taken out first, run by run."""
    from app.models import IndustryJob
    need: dict[int, dict] = {}
    for st in steps:
        bp = st.recipe.blueprint_type_id
        d = need.setdefault(bp, {"blueprint_type_id": bp, "products": [], "runs": 0, "copies": 0,
                                 "activity": st.recipe.activity, "bpo_planned": False,
                                 "me": st.me, "te": st.te, "jobs": []})
        d["products"].append(st.type_id)
        d["runs"] += st.runs
        d["jobs"] += [] if st.bpo or st.recipe.activity == "reaction" else list(st.jobs)
        d["copies"] += 0 if st.bpo or st.recipe.activity == "reaction" else len(st.jobs)
        d["bpo_planned"] = d["bpo_planned"] or st.bpo or st.recipe.activity == "reaction"
    if not need:
        return []
    owned: dict[int, list[Blueprint]] = defaultdict(list)
    for b in db.scalars(select(Blueprint).where(Blueprint.type_id.in_(list(need)))):
        owned[b.type_id].append(b)
    in_use = set(db.scalars(select(IndustryJob.blueprint_id).where(IndustryJob.status == "active",
                                                                   IndustryJob.blueprint_type_id.in_(list(need)))))
    held = {int(t): int(n) for t, n in (held or {}).items() if n and int(n) > 0}
    out = []
    for bp, d in need.items():
        bs = owned.get(bp, [])
        originals = [b for b in bs if not b.is_copy]
        copies = [b for b in bs if b.is_copy]
        free = sorted(max(b.runs, 0) for b in copies if b.item_id not in in_use)
        d["in_use"] = len(copies) - len(free)
        d["held_runs"] = 0
        for _ in range(sum(held.get(t, 0) for t in d["products"])):       # one run at a time, smallest copy first
            if not free:
                break
            d["held_runs"] += 1
            if free[0] <= 1:
                free.pop(0)
            else:
                free[0] -= 1
        copy_runs = sum(max(b.runs, 0) for b in copies)
        best = max(bs, key=lambda b: (b.material_efficiency, b.time_efficiency), default=None)
        # jobs planned on an Original (or a reaction formula) need no copy; the rest one each
        jobs = d.pop("jobs") or ([d["runs"]] if d["bpo_planned"] else [])
        uncovered = jobs_without_a_copy(jobs, free)
        if originals:
            status = "original"
        elif not free:
            status = "missing"
        elif uncovered:
            status = "short"
        else:
            status = "covered"
        d.update({"originals": len(originals), "copies_owned": len(copies), "copy_runs": copy_runs,
                  "short_runs": 0 if status in ("original", "covered") else sum(uncovered),
                  "short_jobs": 0 if status in ("original", "covered") else len(uncovered),
                  "best_me": best.material_efficiency if best else None,
                  # the jobs (runs each) no owned copy can run, whatever the status: with an
                  # original in hand these are the copies to make first (see science_plan)
                  "uncovered": [] if d["bpo_planned"] else list(uncovered),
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


def manual_stock(db: Session, text: str) -> tuple[dict[int, int], list[str]]:
    """Items pasted as a stockpile (an EVE inventory copy, or `name qty` lines):
    {type: units} and the names that aren't items."""
    from app.services.jump import parse_items
    items, bad = parse_items(text or "")
    if not items:
        return {}, bad
    names = {it.name.lower() for it in items}
    ids = {t.name.lower(): t.type_id for t in db.scalars(
        select(SdeType).where(func.lower(SdeType.name).in_(names)))}
    out: dict[int, int] = {}
    for it in items:
        tid = ids.get(it.name.lower())
        if tid is None:
            bad.append(it.name)
        elif it.qty > 0:
            out[tid] = out.get(tid, 0) + it.qty
    return out, bad


def stock_by_site(db: Session) -> dict[tuple[int, int], dict[int, int]]:
    """{(watch id, structure id): {type: units}} for every watched place."""
    from app.web.routes.assets import watched_by_site
    return watched_by_site(db)


PERSONAL_HANGAR_FLAGS = ("Hangar", "Unlocked", "Locked")      # not ship cargo, fits or fleet hangars


def character_hangars(db: Session, structure_ids: set[int]) -> dict[tuple[int, int], dict[int, int]]:
    """{(character id, structure id): {type: units}} for what characters keep in their own
    hangars at these structures. Only what sits in a watched place counts: the stockpile
    totals add everyone up, this keeps the owner and never looks at unwatched assets."""
    if not structure_ids:
        return {}
    from app.web.routes.assets import watched_character_hangars
    return {k: v for k, v in watched_character_hangars(db, PERSONAL_HANGAR_FLAGS).items() if k[1] in structure_ids}


def site_info(db: Session, ids) -> dict[int, dict]:
    """{structure id: {name, system, system_id}}."""
    from app.models import Location, MapSystem, MfgStructure
    ids = {i for i in ids if i}
    if not ids:
        return {}
    out = {}
    for loc in db.scalars(select(Location).where(Location.location_id.in_(ids))):
        if loc.name:
            out[loc.location_id] = {"name": loc.name, "system": loc.system_name or "",
                                    "system_id": loc.system_id}
    for m in db.scalars(select(MfgStructure).where(MfgStructure.structure_id.in_(ids - set(out)))):
        sysrow = db.get(MapSystem, m.system_id) if m.system_id else None
        out[m.structure_id] = {"name": m.name, "system": sysrow.name if sysrow else "", "system_id": m.system_id}
    for loc in db.scalars(select(Location).where(Location.location_id.in_(ids - set(out)))):
        out[loc.location_id] = {"name": f"Structure {loc.location_id}", "system": loc.system_name or "",
                                "system_id": loc.system_id}
    for i in ids - set(out):
        out[i] = {"name": f"Structure {i}", "system": "", "system_id": None}
    return out


# Moving stock between structures of one system: the ship for the volume.
def local_ship(m3: float) -> str:
    if m3 <= 9_000:
        return "Blockade runner"
    if m3 <= 45_000:
        return "Deep space transport"
    return "Freighter"


def stock_choice(data: dict) -> dict:
    """What covers the build: mode "watched" (watched places, minus the ones
    switched off, plus anything pasted), "pasted" (only what's pasted) or
    "none". `home` is the place it's built at (the rest can be hauled there);
    None pools every chosen place. Old builds stored one `stockpile` key."""
    if "stock_mode" in data:
        mode = data["stock_mode"] if data["stock_mode"] in ("watched", "pasted", "none") else "watched"
        return {"mode": mode, "off": {int(x) for x in data.get("stock_off") or []},
                "home": data.get("stock_home"), "site": data.get("build_site"),
                "manual": data.get("stock_manual") or ""}
    old = data.get("stockpile") or ""
    home = int(old[1:]) if old[:1] == "w" and old[1:].isdigit() else None
    return {"mode": "watched", "off": set(), "home": home, "site": None, "manual": ""}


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


def plan_hauls(plan, site: int, rsite: int | None, at_home: dict[int, dict[int, int]],
               others: dict[int, dict[int, int]], item_site: dict[int, int] | None = None) -> tuple[dict, dict, dict]:
    """Where stock has to move, by where each material is used: reaction inputs to the
    reaction structure, inputs of items moved to another hub to that hub's structure, the
    rest to the build structure. Stock already where it's used stays put. Returns (before
    you start, after making): {(from, to): {type: n}}, plus {site: {material: [what it feeds]}}. After making: what one structure
    makes for a job in another (reaction products to the Sotiyo, a Capital Core from R3W)."""
    from collections import defaultdict as dd
    item_site = item_site or {}

    def where(st) -> int:
        if st.recipe.activity == "reaction":
            return rsite or site
        return item_site.get(st.type_id, site)
    use: dict = dd(lambda: dd(int))              # {site: {material: n}}
    feeds: dict = dd(lambda: dd(list))           # {site: {material: [what it's for]}}
    made_at: dict[int, int] = {}
    made_n = dd(int)
    for st in plan.steps:
        w = where(st)
        for m, q in st.materials.items():
            use[w][m] += q
            if st.type_id not in feeds[w][m]:
                feeds[w][m].append(st.type_id)
        made_at[st.type_id] = w
        made_n[st.type_id] += st.runs * st.recipe.units_per_run
    moves: dict = dd(lambda: dd(int))
    delivered = dd(lambda: dd(int))              # {site: {type: from stock}}
    avail = {h: dict(d) for h, d in at_home.items()}
    pool = {o: dict(d) for o, d in others.items()}
    for t, used in plan.from_stock.items():
        left = used
        want = {w: d.get(t, 0) for w, d in use.items() if d.get(t, 0)}
        if not want:                              # a build-list product taken from stock
            want = {site: used}
        # 1) what already sits where it's used
        for w in list(want):
            take = min(want[w], avail.get(w, {}).get(t, 0), left)
            if take:
                want[w] -= take; left -= take; avail[w][t] -= take; delivered[w][t] += take
        # 2) the other structures you build in, then 3) everywhere else
        for w in list(want):
            srcs = [x for x in avail if x != w] + sorted(pool, key=lambda o: -pool[o].get(t, 0))
            for src in srcs:
                if want[w] <= 0 or left <= 0:
                    break
                bag = avail[src] if src in avail else pool[src]
                take = min(want[w], bag.get(t, 0), left)
                if take > 0:
                    moves[(src, w)][t] += take
                    bag[t] -= take; want[w] -= take; left -= take; delivered[w][t] += take
    after: dict = dd(lambda: dd(int))
    for t, src in made_at.items():
        n_left = made_n[t]
        for w, d in use.items():
            if w == src or not d.get(t):
                continue
            need = d[t] - delivered[w].get(t, 0)
            if need > 0 and n_left > 0:
                q = min(need, n_left)
                after[(src, w)][t] += q
                n_left -= q
    return ({k: dict(v) for k, v in moves.items() if v}, {k: dict(v) for k, v in after.items() if v},
            {w: dict(d) for w, d in feeds.items()})


def haul_lists(db: Session, moves: dict, price: dict[int, float], names: dict[int, str],
               labels: dict[int, list[str]] | None = None, stage: str = "before",
               feeds: dict | None = None) -> list[dict]:
    """One list per move {(from structure, to structure): {type: n}}: items, m3 (packaged),
    value, and how: "local" (same system: a blockade runner, DST or freighter by volume)
    or "jump" (another system: a jump freighter haul). `labels`: the watched places in
    each source. stage: "before" you start, or "after" reactions."""
    if not moves:
        return []
    ids = {t for d in moves.values() for t in d}
    tinfo = {t.type_id: t for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(ids)))} if ids else {}
    sites = site_info(db, {s for k in moves for s in k})
    out = []
    for (src, dst), items in moves.items():
        info = sites.get(src, {"name": f"Structure {src}", "system": "", "system_id": None})
        to = sites.get(dst, {"name": f"Structure {dst}", "system": "", "system_id": None})
        rows = []
        for tid, n in sorted(items.items(), key=lambda kv: names.get(kv[0], "")):
            t = tinfo.get(tid)
            vol = ((t.packaged_volume or t.volume or 0) if t else 0) * n
            used_for = ((feeds or {}).get(dst) or {}).get(tid) or []
            rows.append({"type_id": tid, "name": names.get(tid, f"Type {tid}"), "qty": n,
                         "m3": vol, "value": n * price.get(tid, 0),
                         "for": [names.get(x, f"Type {x}") for x in used_for]})
        m3 = sum(r["m3"] for r in rows)
        same = bool(info["system"]) and ((to["system_id"] is not None and info["system_id"] == to["system_id"])
                                         or (bool(to["system"]) and info["system"] == to["system"]))
        out.append({"site_id": src, "label": info["name"], "places": (labels or {}).get(src) or [],
                    "system": info["system"], "system_id": info["system_id"], "to_site": dst, "to_label": to["name"],
                    "to_system": to["system"], "to_system_id": to["system_id"],
                    "items": rows, "m3": m3, "value": sum(r["value"] for r in rows), "stage": stage,
                    "how": "local" if same else "jump", "ship": local_ship(m3) if same else "Jump freighter"})
    return sorted(out, key=lambda h: (h["how"] != "local", -h["value"]))
