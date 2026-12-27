"""A build's products sold off the market.

A hull sold by private contract never reaches the wallet's market lines, so a build's actual
sale stayed empty. A finished item exchange one of your characters put up (for itself or for
its corporation) is read once: each kind of item in it that a started or past build makes
becomes a BuildSale row. The Planner (planner.actuals) gives a row to the oldest build of
that item with units left to sell. You can move a row to another build, say it is not a
build's sale, retype its price, or type in a sale the app never saw.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import BuildSale, EntityName

SOLD = ("finished", "finished_issuer", "finished_contractor")
CHECKED_KEY = "sales:checked"        # contract ids already looked into (newest last)
CHECKED_KEEP = 600
READ_PER_RUN = 15                    # item lists fetched per sync: one ESI call each
NOT_A_SALE = "none"


def _dt(v) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)


def is_sale(row: dict) -> bool:
    """An item exchange that was accepted and paid for."""
    return row.get("type") == "item_exchange" and row.get("status") in SOLD and (row.get("price") or 0) > 0


def products(db: Session) -> set[int]:
    """Every item a started or past build (anyone's) set out to sell."""
    from app.services import planner
    from app.services.jump import _get_json
    out: set[int] = set()
    for key in (planner.STARTED_KEY, planner.PAST_KEY):
        for builds in (_get_json(db, key, {}) or {}).values():
            for b in builds or []:
                out |= {int(t) for t in ((b.get("plan") or {}).get("sell_units") or {})}
    return out


def unread(db: Session, rows: list[dict]) -> list[dict]:
    """Of these contracts, the sales not looked into yet (at most READ_PER_RUN, oldest first).
    Nothing is worth reading while no build has anything to sell."""
    from app.services.jump import _get_json
    sales = [r for r in rows if is_sale(r)]
    if not sales or not products(db):
        return []
    checked = set(_get_json(db, CHECKED_KEY, []) or [])
    ids = [int(r["contract_id"]) for r in sales]
    have = set(db.scalars(select(BuildSale.contract_id).where(BuildSale.contract_id.in_(ids))))
    todo = [r for r in sales if int(r["contract_id"]) not in checked and int(r["contract_id"]) not in have]
    return sorted(todo, key=lambda r: str(r.get("date_completed") or ""))[:READ_PER_RUN]


def store(db: Session, row: dict, items: list[dict]) -> int:
    """Keep what this finished contract sold of the items builds make. The contract's price is
    shared between those kinds by units (a contract of one kind, the usual case, keeps it
    whole). Returns how many rows were added; the contract is not looked into again."""
    from app.services.jump import change_json
    cid = int(row["contract_id"])
    want = products(db)
    sold: dict[int, int] = {}
    for i in items or []:
        if i.get("is_included", True) and int(i.get("type_id") or 0) in want:
            sold[int(i["type_id"])] = sold.get(int(i["type_id"]), 0) + int(i.get("quantity") or 1)
    added = 0
    if sold and not db.scalar(select(BuildSale.id).where(BuildSale.contract_id == cid).limit(1)):
        units = sum(sold.values())
        when = _dt(row.get("date_completed")) or _dt(row.get("date_accepted")) or utcnow()
        for t, n in sold.items():
            db.add(BuildSale(contract_id=cid, seller_id=row.get("issuer_id"), buyer_id=row.get("acceptor_id"),
                             date=when, type_id=t, quantity=n, price=float(row.get("price") or 0) * n / units))
            added += 1
    change_json(db, CHECKED_KEY, [], lambda seen: None if cid in seen else (list(seen) + [cid])[-CHECKED_KEEP:])
    return added


# ------------------------------------------------------------------ by hand

def add(db: Session, type_id: int, units: int, price: float, build_id: str | None = None,
        when: datetime | None = None) -> BuildSale:
    """A sale the app never saw (an older contract, a character that is not linked, a trade)."""
    row = BuildSale(contract_id=None, date=when or utcnow(), type_id=int(type_id), quantity=max(1, int(units)),
                    price=max(0.0, float(price)), build_id=build_id or None)
    db.add(row)
    db.flush()
    return row


def change(db: Session, sale_id: int, *, build: str | None = None, price: float | None = None,
           reset_price: bool = False) -> bool:
    """Move a sale ("auto" = back to the oldest build with units left, "none" = not a build's
    sale, else that build), and/or retype its price (reset_price puts the contract's back)."""
    row = db.get(BuildSale, sale_id)
    if row is None:
        return False
    if build is not None:
        row.build_id = None if build in ("", "auto") else build[:16]
    if reset_price:
        row.price_typed = None
    elif price is not None:
        row.price_typed = None if abs(price - (row.price or 0)) < 0.005 else max(0.0, float(price))
    db.flush()
    return True


def remove(db: Session, sale_id: int) -> bool:
    """Only a sale typed by hand can be removed: a contract's row would be read again."""
    row = db.get(BuildSale, sale_id)
    if row is None or row.contract_id is not None:
        return False
    db.execute(delete(BuildSale).where(BuildSale.id == sale_id))
    return True


# ------------------------------------------------------------------ for the page

def rows_for(db: Session, builds: list[dict], act: dict[str, dict], names: dict[int, str]) -> list[dict]:
    """Every off-market sale that touches these builds (or could: it sold something they
    make), newest first, with the build each landed on and the builds it can be moved to."""
    by_id = {b["id"]: b for b in builds}
    types = {int(t) for b in builds for t in ((b.get("plan") or {}).get("sell_units") or {})}
    if not builds:
        return []
    q = select(BuildSale).where(or_(BuildSale.type_id.in_(types), BuildSale.build_id.in_(list(by_id))))
    sales = list(db.scalars(q.order_by(BuildSale.date.desc(), BuildSale.id.desc())))
    landed: dict[int, list[str]] = {}
    for bid, a in act.items():
        for s in a.get("sales") or []:
            landed.setdefault(s["id"], []).append(bid)
    who_ids = {s.buyer_id for s in sales if s.buyer_id} | {s.seller_id for s in sales if s.seller_id}
    who = {e.entity_id: e.name for e in db.scalars(select(EntityName).where(EntityName.entity_id.in_(who_ids)))} \
        if who_ids else {}
    out = []
    for s in sales:
        can = [b for b in builds if str(s.type_id) in ((b.get("plan") or {}).get("sell_units") or {})]
        out.append({
            "id": s.id, "contract_id": s.contract_id, "date": s.date, "type_id": s.type_id,
            "name": names.get(s.type_id) or str(s.type_id), "units": s.quantity,
            "price": s.price_typed if s.price_typed is not None else s.price, "contract_price": s.price,
            "retyped": s.price_typed is not None, "by_hand": s.contract_id is None,
            "buyer": who.get(s.buyer_id, ""), "seller": who.get(s.seller_id, ""),
            "choice": s.build_id or "auto",
            "on": [by_id[b]["name"] for b in landed.get(s.id, []) if b in by_id],
            "builds": [{"id": b["id"], "name": b["name"]} for b in can]})
    return out
