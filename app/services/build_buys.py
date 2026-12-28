"""Materials a build bought by contract instead of on the market.

Minerals bought from a corp mate never reach the wallet's market lines, so a build's actual
profit kept the planned figure for them. A finished item exchange one of your characters
accepted and paid for is read once; what it held of the items any started or past build
planned to buy is kept (build_buys), each at its share of the price paid, split by Jita buy
value. The Planner then gives those units to builds the way it gives market purchases."""
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import BuildBuy, EntityName, MarketPrice

DONE = ("finished", "finished_issuer", "finished_contractor")
CHECKED_KEY = "buys:checked"         # contract ids already looked into (newest last)
CHECKED_KEEP = 600
READ_PER_RUN = 15                    # item lists fetched per sync: one ESI call each


def _dt(v) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)


def is_purchase(row: dict, mine: set[int]) -> bool:
    """An item exchange one of your characters accepted and paid for, put up by someone who
    is not one of your characters (moving things between your own is not a purchase)."""
    return (row.get("type") == "item_exchange" and row.get("status") in DONE and (row.get("price") or 0) > 0
            and row.get("acceptor_id") in mine and row.get("issuer_id") not in mine)


def wanted(db: Session) -> set[int]:
    """Every item a started or past build (anyone's) planned to buy."""
    from app.services import planner
    from app.services.jump import _get_json
    out: set[int] = set()
    for key in (planner.STARTED_KEY, planner.PAST_KEY):
        for builds in (_get_json(db, key, {}) or {}).values():
            for b in builds or []:
                out |= {int(t) for t in ((b.get("plan") or {}).get("buy_units") or {})}
    return out


def unread(db: Session, rows: list[dict], mine: set[int]) -> list[dict]:
    """Of these contracts, the purchases not looked into yet (at most READ_PER_RUN, oldest
    first). Nothing is worth reading while no build planned to buy anything."""
    from app.services.jump import _get_json
    buys = [r for r in rows if is_purchase(r, mine)]
    if not buys or not wanted(db):
        return []
    checked = set(_get_json(db, CHECKED_KEY, []) or [])
    ids = [int(r["contract_id"]) for r in buys]
    have = set(db.scalars(select(BuildBuy.contract_id).where(BuildBuy.contract_id.in_(ids))))
    todo = [r for r in buys if int(r["contract_id"]) not in checked and int(r["contract_id"]) not in have]
    return sorted(todo, key=lambda r: str(r.get("date_completed") or ""))[:READ_PER_RUN]


def store(db: Session, row: dict, items: list[dict]) -> int:
    """Keep what this finished contract held of the items builds planned to buy. The price
    paid is shared between everything in the contract by Jita buy value (by units when no
    price is known), so an item's share is about what it would have cost at Jita buy.
    Returns how many rows were added; the contract is not looked into again."""
    from app.services.jump import change_json
    cid = int(row["contract_id"])
    got: dict[int, int] = {}
    for i in items or []:
        if i.get("is_included", True) and int(i.get("type_id") or 0):
            got[int(i["type_id"])] = got.get(int(i["type_id"]), 0) + int(i.get("quantity") or 1)
    want = wanted(db) & set(got)
    added = 0
    if want and not db.scalar(select(BuildBuy.id).where(BuildBuy.contract_id == cid).limit(1)):
        jbv = {p.type_id: float(p.jita_buy or 0) for p in db.scalars(select(MarketPrice).where(MarketPrice.type_id.in_(set(got))))}
        worth = {t: n * jbv.get(t, 0.0) for t, n in got.items()}
        if not all(worth.values()):                   # an item without a price: share by units instead
            worth = {t: float(n) for t, n in got.items()}
        whole = sum(worth.values()) or 1.0
        paid = float(row.get("price") or 0)
        when = _dt(row.get("date_completed")) or _dt(row.get("date_accepted")) or utcnow()
        for t in sorted(want):
            db.add(BuildBuy(contract_id=cid, buyer_id=row.get("acceptor_id"), seller_id=row.get("issuer_id"), date=when,
                            type_id=t, quantity=got[t], price=paid * worth[t] / whole))
            added += 1
    change_json(db, CHECKED_KEY, [], lambda seen: None if cid in seen else (list(seen) + [cid])[-CHECKED_KEEP:])
    return added


def rows_for(db: Session, builds: list[dict], act: dict[str, dict], names: dict[int, str]) -> list[dict]:
    """Every contract purchase of something these builds planned to buy, newest first: what
    was paid, how that sits against Jita buy today, and the builds its units counted for."""
    by_id = {b["id"]: b for b in builds}
    types = {int(t) for b in builds for t in ((b.get("plan") or {}).get("buy_units") or {})}
    if not builds or not types:
        return []
    buys = list(db.scalars(select(BuildBuy).where(BuildBuy.type_id.in_(types)).order_by(BuildBuy.date.desc(), BuildBuy.id.desc())))
    if not buys:
        return []
    landed: dict[int, dict[str, int]] = {}
    for bid, a in act.items():
        for x in a.get("buys") or []:
            landed.setdefault(x["id"], {})[bid] = landed.get(x["id"], {}).get(bid, 0) + x["units"]
    who_ids = {x.seller_id for x in buys if x.seller_id} | {x.buyer_id for x in buys if x.buyer_id}
    who = {e.entity_id: e.name for e in db.scalars(select(EntityName).where(EntityName.entity_id.in_(who_ids)))}
    jbv = {p.type_id: float(p.jita_buy or 0) for p in db.scalars(select(MarketPrice).where(MarketPrice.type_id.in_({x.type_id for x in buys})))}
    out = []
    for x in buys:
        each = float(x.price or 0) / x.quantity if x.quantity else 0.0
        on = landed.get(x.id, {})
        out.append({
            "id": x.id, "contract_id": x.contract_id, "date": x.date, "type_id": x.type_id,
            "name": names.get(x.type_id) or str(x.type_id), "units": x.quantity, "price": x.price, "each": each,
            "jbv": jbv.get(x.type_id) or 0.0, "vs_jbv": (each / jbv[x.type_id]) if jbv.get(x.type_id) else None,
            "seller": who.get(x.seller_id, ""), "buyer": who.get(x.buyer_id, ""),
            "counted": sum(on.values()), "on": [by_id[b]["name"] for b in on if b in by_id]})
    return out
