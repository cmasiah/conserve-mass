"""Wallet, market orders and planetary industry from ESI.

Needs the optional "wallet & PI" scopes (esi.sso.MORE_SCOPES / MORE_CORP_SCOPES): only
characters linked with them are read. Corp wallets and orders need a Director+ character
with the Accountant / Trader roles; without them ESI says 403 and the corp is skipped.

Same pattern as the other syncs: one owner at a time, its rows and ETag written together,
the write released before the next ESI call.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import json
import logging

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope, utcnow
from app.esi import client as esi
from app.models import (Character, MarketBest, MarketOrder, OrderRecord, PiColony, SyncState, WalletBalance, WalletJournal,
                        WalletTransaction)
from app.services.industry import _corp_get, _corp_token, _tokens_with, _tracked_corp_ids

log = logging.getLogger(__name__)

SCOPE_WALLET = "esi-wallet.read_character_wallet.v1"
SCOPE_ORDERS = "esi-markets.read_character_orders.v1"
SCOPE_PLANETS = "esi-planets.manage_planets.v1"
SCOPE_CORP_WALLET = "esi-wallet.read_corporation_wallets.v1"
SCOPE_CORP_ORDERS = "esi-markets.read_corporation_orders.v1"
SCOPE_STRUCT_MARKET = "esi-markets.structure_markets.v1"
CORP_DIVISIONS = range(1, 8)


def _dt(v):
    from app.services.charinfo import _dt as parse
    return parse(v)


def has_scope(db: Session, scope: str) -> list[int]:
    return [t.character_id for t in _tokens_with(db, scope)]


# ------------------------------------------------------------------ wallet

def store_transactions(db: Session, owner_type: str, owner_id: int, rows: list[dict],
                       division: int = 0) -> int:
    have = set(db.scalars(select(WalletTransaction.transaction_id).where(
        WalletTransaction.transaction_id.in_([r["transaction_id"] for r in rows])))) if rows else set()
    n = 0
    for r in rows:
        if r["transaction_id"] in have:
            continue
        db.add(WalletTransaction(
            transaction_id=r["transaction_id"], owner_type=owner_type, owner_id=owner_id,
            division=division, date=_dt(r["date"]), type_id=r["type_id"], quantity=r["quantity"],
            unit_price=r["unit_price"], is_buy=bool(r.get("is_buy")), location_id=r.get("location_id"),
            journal_ref_id=r.get("journal_ref_id")))
        n += 1
    return n


def store_journal(db: Session, owner_type: str, owner_id: int, rows: list[dict],
                  division: int = 0) -> int:
    have = set(db.scalars(select(WalletJournal.id).where(          # this wallet's lines only: the other
        WalletJournal.owner_type == owner_type, WalletJournal.owner_id == owner_id,   # side of a transfer
        WalletJournal.division == division,                          # has the same id
        WalletJournal.id.in_([r["id"] for r in rows])))) if rows else set()
    n = 0
    for r in rows:
        if r["id"] in have:
            continue
        db.add(WalletJournal(
            id=r["id"], owner_type=owner_type, owner_id=owner_id, division=division,
            date=_dt(r["date"]), ref_type=(r.get("ref_type") or "")[:48], amount=r.get("amount") or 0.0,
            context_id=r.get("context_id"), context_id_type=(r.get("context_id_type") or "")[:32],
            description=(r.get("description") or "")[:300], balance=r.get("balance")))
        n += 1
    return n


SNAPSHOT_EVERY = timedelta(hours=6)


def record_balance(db: Session, owner_type: str, owner_id: int, division: int, balance) -> bool:
    """Keep a balance snapshot when it changed, or when the last one is old enough that the
    history would otherwise have a gap."""
    if balance is None:
        return False
    now = utcnow()
    last = db.scalar(select(WalletBalance).where(
        WalletBalance.owner_type == owner_type, WalletBalance.owner_id == owner_id,
        WalletBalance.division == division).order_by(WalletBalance.at.desc()).limit(1))
    if last is not None and last.balance == float(balance) and now - last.at < SNAPSHOT_EVERY:
        return False
    db.add(WalletBalance(owner_type=owner_type, owner_id=owner_id, division=division, at=now,
                         balance=float(balance)))
    return True


TX_PAGE = 2500           # ESI gives at most this many transactions at a time, newest first
TX_PAGES_MAX = 10


async def _older_transactions(db: Session, owner_type: str, owner_id: int, division: int, page: list[dict],
                              path: str, token: str) -> int:
    """A full page means there may be more since the last sync: read further back (from_id)
    until a page brings nothing new or comes back short. Returns how many were added."""
    added = 0
    for _ in range(TX_PAGES_MAX):
        if len(page) < TX_PAGE:
            break
        oldest = min(r["transaction_id"] for r in page)
        db.commit()                                          # nothing held while asking ESI
        page = await esi.get(path, token=token, params={"from_id": oldest - 1}) or []
        n = store_transactions(db, owner_type, owner_id, page, division)
        added += n
        if not n:
            break
    return added


async def sync_wallets() -> None:
    with session_scope() as db:
        for t in _tokens_with(db, SCOPE_WALLET):
            cid = t.character_id
            try:
                token = await esi.access_token(db, cid)
                try:
                    record_balance(db, "character", cid, 0, await esi.get(f"/characters/{cid}/wallet", token=token))
                except esi.EsiError as e:
                    log.info("Wallet balance for %s unavailable: %s", cid, e)
                db.commit()
                tx = await esi.get_cached_paged(db, f"wallet:tx:char:{cid}",
                                                f"/characters/{cid}/wallet/transactions",
                                                token=token, paged=False)
                if not tx.not_modified:
                    store_transactions(db, "character", cid, tx.data or [])
                    await _older_transactions(db, "character", cid, 0, tx.data or [],
                                              f"/characters/{cid}/wallet/transactions", token)
                db.commit()
                jr = await esi.get_cached_paged(db, f"wallet:journal:char:{cid}",
                                                f"/characters/{cid}/wallet/journal", token=token)
                if not jr.not_modified:
                    store_journal(db, "character", cid, jr.data or [])
                db.commit()
            except (esi.EsiError, esi.NoValidToken) as e:
                log.warning("Wallet sync failed for %s: %s", cid, e)
                db.commit()
        for corp_id in _tracked_corp_ids(db):
            try:
                bal = await _corp_get(db, corp_id, SCOPE_CORP_WALLET, f"wallet:bal:corp:{corp_id}",
                                      f"/corporations/{corp_id}/wallets", paged=False)
                for w in (bal.data if bal is not None and isinstance(bal.data, list) else []):
                    record_balance(db, "corporation", corp_id, int(w.get("division") or 0), w.get("balance"))
                db.commit()
            except esi.EsiError as e:
                log.warning("Corp wallet balances %s failed: %s", corp_id, e)
                db.commit()
            for div in CORP_DIVISIONS:
                try:
                    tx = await _corp_get(db, corp_id, SCOPE_CORP_WALLET, f"wallet:tx:corp:{corp_id}:{div}",
                                         f"/corporations/{corp_id}/wallets/{div}/transactions", paged=False)
                    if tx is None:
                        break                       # nobody with the Accountant role
                    if not tx.not_modified:
                        store_transactions(db, "corporation", corp_id, tx.data or [], div)
                        ctok = await _corp_token(db, corp_id, SCOPE_CORP_WALLET)
                        if ctok:
                            await _older_transactions(db, "corporation", corp_id, div, tx.data or [],
                                                      f"/corporations/{corp_id}/wallets/{div}/transactions", ctok)
                    db.commit()
                    jr = await _corp_get(db, corp_id, SCOPE_CORP_WALLET, f"wallet:journal:corp:{corp_id}:{div}",
                                         f"/corporations/{corp_id}/wallets/{div}/journal")
                    if jr is not None and not jr.not_modified:
                        store_journal(db, "corporation", corp_id, jr.data or [], div)
                    db.commit()
                except esi.EsiError as e:
                    log.warning("Corp wallet %s/%s sync failed: %s", corp_id, div, e)
                    db.commit()
        try:                                       # the reprocessing tax, onto the jobs it was paid for
            from app.services.hauling_v2 import reprocess
            if reprocess.claim_taxes(db):
                db.commit()
        except Exception as e:  # noqa: BLE001 — never stop the wallet sync
            log.warning("Reprocessing tax not matched to jobs: %s", e)
            db.rollback()


# ------------------------------------------------------------------ orders

def replace_orders(db: Session, owner_type: str, owner_id: int, rows: list[dict]) -> None:
    db.execute(delete(MarketOrder).where(MarketOrder.owner_type == owner_type,
                                         MarketOrder.owner_id == owner_id))
    now = utcnow()
    for r in rows:
        if owner_type == "character" and r.get("is_corporation"):
            continue                           # listed under the corp
        db.merge(MarketOrder(
            order_id=r["order_id"], owner_type=owner_type, owner_id=owner_id,
            character_id=r.get("issued_by") or (owner_id if owner_type == "character" else None),
            type_id=r["type_id"], location_id=r["location_id"], region_id=r["region_id"],
            price=r["price"], volume_remain=r["volume_remain"], volume_total=r["volume_total"],
            is_buy=bool(r.get("is_buy_order")), issued=_dt(r["issued"]), duration=r.get("duration") or 90,
            updated_at=now))


FINAL_STATES = ("filled", "cancelled", "expired")


def record_open(db: Session, owner_type: str, owner_id: int) -> None:
    """Copy an owner's open orders into the kept records, and close the ones that are gone."""
    db.flush()
    now = utcnow()
    live = {o.order_id: o for o in db.scalars(select(MarketOrder).where(
        MarketOrder.owner_type == owner_type, MarketOrder.owner_id == owner_id))}
    have = {r.order_id: r for r in db.scalars(select(OrderRecord).where(
        OrderRecord.owner_type == owner_type, OrderRecord.owner_id == owner_id))}
    for oid, o in live.items():
        rec = have.get(oid) or db.get(OrderRecord, oid)
        if rec is None:
            rec = OrderRecord(order_id=oid, placed=o.issued)
            db.add(rec)
        elif rec.state in FINAL_STATES:
            continue                           # ESI's open list is older than its closed list
        rec.owner_type, rec.owner_id, rec.character_id = owner_type, owner_id, o.character_id
        rec.type_id, rec.location_id, rec.region_id = o.type_id, o.location_id, o.region_id
        rec.price, rec.volume_remain, rec.volume_total = o.price, o.volume_remain, o.volume_total
        rec.is_buy, rec.issued, rec.duration = o.is_buy, o.issued, o.duration
        rec.placed = min(rec.placed, o.issued)
        rec.state, rec.closed_at, rec.updated_at = "open", None, now
    for oid, rec in have.items():
        if rec.state == "open" and oid not in live:
            rec.state, rec.closed_at, rec.updated_at = "closed", now, now


def store_order_history(db: Session, owner_type: str, owner_id: int, rows: list[dict],
                        corp_id: int | None = None) -> int:
    """Closed orders from ESI (filled ones are the closed orders with nothing left). A
    character's list also has the orders it placed for its corp: those go under the corp, so
    they are kept even when nobody linked may read the corp's own list."""
    now, new = utcnow(), {}
    for r in rows:
        otype, oid = owner_type, owner_id
        if owner_type == "character" and r.get("is_corporation"):
            if not corp_id:
                continue
            otype, oid = "corporation", corp_id
        issued = _dt(r["issued"])
        rec = new.get(r["order_id"]) or db.get(OrderRecord, r["order_id"])
        if rec is None:
            rec = OrderRecord(order_id=r["order_id"], owner_type=otype, owner_id=oid, placed=issued)
            db.add(rec)
            new[rec.order_id] = rec
        rec.character_id = r.get("issued_by") or rec.character_id or (owner_id if owner_type == "character" else None)
        rec.type_id, rec.location_id, rec.region_id = r["type_id"], r["location_id"], r["region_id"]
        rec.price, rec.volume_remain, rec.volume_total = r["price"], r["volume_remain"], r["volume_total"]
        rec.is_buy, rec.issued, rec.duration = bool(r.get("is_buy_order")), issued, r.get("duration") or 0
        rec.placed = min(rec.placed, issued)
        rec.state = "filled" if not r["volume_remain"] else \
            "cancelled" if r.get("state") == "cancelled" else "expired"
        if rec.state == "expired":
            rec.closed_at = min(issued + timedelta(days=rec.duration), now)
        rec.updated_at = now
    return len(new)


def best_from_orders(orders: list[dict], location_id: int, type_ids: set[int]) -> dict[int, dict]:
    """{type: {best_sell, best_buy, sell_ids}} at one location from an order list."""
    out: dict[int, dict] = {}
    for o in orders:
        if o.get("location_id") != location_id or o.get("type_id") not in type_ids:
            continue
        b = out.setdefault(o["type_id"], {"best_sell": None, "best_buy": None, "sell_ids": []})
        if o.get("is_buy_order"):
            if b["best_buy"] is None or o["price"] > b["best_buy"]:
                b["best_buy"] = o["price"]
        elif b["best_sell"] is None or o["price"] < b["best_sell"]:
            b["best_sell"], b["sell_ids"] = o["price"], [o["order_id"]]
        elif o["price"] == b["best_sell"]:
            b["sell_ids"].append(o["order_id"])
    return out


async def sync_orders() -> None:
    with session_scope() as db:
        for t in _tokens_with(db, SCOPE_ORDERS):
            cid = t.character_id
            try:
                token = await esi.access_token(db, cid)
                res = await esi.get_cached_paged(db, f"orders:char:{cid}", f"/characters/{cid}/orders",
                                                 token=token, paged=False)
                if not res.not_modified:
                    replace_orders(db, "character", cid, res.data or [])
                record_open(db, "character", cid)
                db.commit()
                old = await esi.get_cached_paged(db, f"orders:hist:char:{cid}", f"/characters/{cid}/orders/history",
                                                 token=token)
                if not old.not_modified:
                    who = db.get(Character, cid)
                    store_order_history(db, "character", cid, old.data or [], who.corporation_id if who else None)
                db.commit()
            except (esi.EsiError, esi.NoValidToken) as e:
                log.warning("Order sync failed for %s: %s", cid, e)
                db.commit()
        for corp_id in _tracked_corp_ids(db):
            try:
                res = await _corp_get(db, corp_id, SCOPE_CORP_ORDERS, f"orders:corp:{corp_id}",
                                      f"/corporations/{corp_id}/orders")
                if res is not None and not res.not_modified:
                    replace_orders(db, "corporation", corp_id, res.data or [])
                if res is not None:
                    record_open(db, "corporation", corp_id)
                db.commit()
                old = await _corp_get(db, corp_id, SCOPE_CORP_ORDERS, f"orders:hist:corp:{corp_id}",
                                      f"/corporations/{corp_id}/orders/history")
                if old is not None and not old.not_modified:
                    store_order_history(db, "corporation", corp_id, old.data or [])
                db.commit()
            except esi.EsiError as e:
                log.warning("Corp order sync failed for %s: %s", corp_id, e)
                db.commit()
        wanted: dict[tuple[int, int], set[int]] = {}
        for o in db.scalars(select(MarketOrder)):
            wanted.setdefault((o.location_id, o.region_id), set()).add(o.type_id)
        readers = has_scope(db, SCOPE_STRUCT_MARKET)
        db.commit()
        # Names: the items on the orders, and where the orders are.
        from app.esi import resolver
        await resolver.resolve_names(db, set(db.scalars(select(MarketOrder.type_id)))
                                     | set(db.scalars(select(OrderRecord.type_id).distinct()))
                                     | set(db.scalars(select(WalletTransaction.type_id).distinct())))
        db.commit()
        now_open = {loc for loc, _r in wanted}
        # Closed orders and trades: the wallet page says where they were too, a few lookups at a time.
        before = (set(db.scalars(select(OrderRecord.location_id).distinct()))
                  | set(db.scalars(select(WalletTransaction.location_id).distinct()))) - now_open - {None}
        budget = resolver.LookupBudget(get_settings().max_location_lookups_per_sync)
        for loc in [*now_open, *before]:
            try:
                await resolver.resolve_location(db, loc, budget=budget if loc in before else None)
                db.commit()
            except esi.EsiError:
                db.commit()
    await _refresh_best(wanted, readers)
    # And the home market for what the manufacturing build makes.
    with session_scope() as db:
        from app.services import mfg
        products = mfg.all_products(db)        # every account's builds; never makes a build of its own
        if db.scalar(select(PiColony.planet_id).limit(1)):       # and planetary goods, for Planets > Compare
            from app.services import pi
            products = set(products) | pi.all_goods(db)
    await refresh_home_market(products)


HOME_STALE_MIN = 60


async def refresh_home_market(type_ids: set[int], force: bool = False) -> int:
    """Best prices in the home market structure (manufacturing's Fountain market) for
    these items, when missing or older than an hour. Needs a character with the
    structure-markets scope that can dock there."""
    from datetime import timedelta

    from app.services import mfg, mfg_supply
    with session_scope() as db:
        loc, _name = mfg_supply.home_market(db, mfg.settings(db))
        if not loc or not type_ids:
            return 0
        fresh = set() if force else set(db.scalars(select(MarketBest.type_id).where(
            MarketBest.location_id == loc, MarketBest.type_id.in_(type_ids),
            MarketBest.updated_at >= utcnow() - timedelta(minutes=HOME_STALE_MIN))))
        readers = has_scope(db, SCOPE_STRUCT_MARKET)
    want = set(type_ids) - fresh
    if not want or not readers:
        return 0
    await _refresh_best({(loc, 0): want}, readers)
    # Items with no sell order there: remember that we looked (so it isn't asked again).
    now = utcnow()
    with session_scope() as db:
        for t in want:
            if db.get(MarketBest, (loc, t)) is None:
                db.add(MarketBest(location_id=loc, type_id=t, best_sell=None, best_buy=None, updated_at=now))
        db.commit()
    return len(want)


HOME_DEPTH_LEVELS = 40      # sell orders kept per item, cheapest first
HOME_RETRY = timedelta(minutes=10)   # after a failed read of the structure's market, wait this long
_home_retry_at: dict[int, datetime] = {}

# Home market orders are read by the scheduler, never by a page. A page only says which
# items it prices (queue_home_depth: in memory, no ESI call, no database write); the job
# (refresh_home_depth_due, every few minutes) reads the structure's market ONCE for
# every item kept, when new items were asked for or the orders are an hour old, and only
# while someone has been on the manufacturing pages lately.
HOME_NEW_EVERY = timedelta(minutes=10)    # newly asked items: one read at most this often
HOME_IDLE_AFTER = timedelta(hours=2)      # nobody on the manufacturing pages this long: stop reading
_home_queue: set[int] = set()             # items a page asked for that are not kept yet
_home_kept: dict[int, set[int]] = {}      # {home market: items kept}, a mirror of the table's keys
_home_asked_at: datetime | None = None    # a page last asked
_home_read_at: dict[int, datetime] = {}   # {home market: last read tried}


def queue_home_depth(db: Session, type_ids, s: dict) -> int:
    """A page prices these items: have their home market orders kept from now on. Costs
    nothing on a page load: one database read the first time after a restart, then only
    set arithmetic in memory. Returns how many were newly asked for."""
    global _home_asked_at
    from app.models import HomeDepth
    from app.services import mfg_supply
    loc, _name = mfg_supply.home_market(db, s)
    if not loc or loc < 100_000_000:
        return 0
    _home_asked_at = utcnow()
    kept = _home_kept.get(loc)
    if kept is None:
        kept = _home_kept[loc] = set(db.scalars(select(HomeDepth.type_id).where(HomeDepth.location_id == loc)))
    new = set(type_ids) - kept - _home_queue
    _home_queue.update(new)
    return len(new)


async def refresh_home_depth_due() -> int:
    """The scheduler's job: read the home market's sell orders when it is time to.
      * items newly asked for: at once, but no more often than HOME_NEW_EVERY;
      * otherwise when the kept orders are an hour old;
      * never while nobody has opened a manufacturing page for HOME_IDLE_AFTER.
    One read of the structure's market covers every item kept. Returns items read."""
    from sqlalchemy import func

    from app.models import HomeDepth
    from app.services import mfg, mfg_supply
    now = utcnow()
    if _home_asked_at is None or now - _home_asked_at > HOME_IDLE_AFTER:
        return 0
    with session_scope() as db:
        loc, _name = mfg_supply.home_market(db, mfg.settings(db))
        if not loc or loc < 100_000_000:
            return 0
        kept = set(db.scalars(select(HomeDepth.type_id).where(HomeDepth.location_id == loc)))
        oldest = db.scalar(select(func.min(HomeDepth.updated_at)).where(HomeDepth.location_id == loc))
    _home_kept[loc] = kept
    new = _home_queue - kept
    last = _home_read_at.get(loc)
    stale = bool(kept) and oldest is not None and now - _aware(oldest) >= timedelta(minutes=HOME_STALE_MIN)
    if not ((new and (last is None or now - last >= HOME_NEW_EVERY)) or stale):
        return 0
    if _home_retry_at.get(loc, now) > now:              # the last read failed: wait it out
        return 0
    _home_read_at[loc] = now
    n = await refresh_home_depth(kept | new, force=True)
    if n:
        _home_kept[loc] = kept | new
        _home_queue.difference_update(new)
    return n


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=utcnow().tzinfo)


def sell_levels(orders: list[dict], location_id: int, type_ids: set[int]) -> dict[int, list]:
    """{type: [[price, volume], ...]} cheapest first: the sell orders at one location, orders
    at the same price added together."""
    by: dict[int, dict[float, int]] = {}
    for o in orders:
        if o.get("location_id") != location_id or o.get("is_buy_order") or o.get("type_id") not in type_ids:
            continue
        lv = by.setdefault(o["type_id"], {})
        lv[o["price"]] = lv.get(o["price"], 0) + int(o.get("volume_remain") or 0)
    return {t: [[p, v] for p, v in sorted(lv.items())][:HOME_DEPTH_LEVELS] for t, lv in by.items()}


async def refresh_home_depth(type_ids: set[int], force: bool = False) -> int:
    """The home market's sell orders for these items (a build's materials and products), with
    the volume at each price, when missing or older than an hour. One read of the structure's market
    covers them all. Needs a character with the structure-markets scope that can dock
    there; an NPC station is not read. Returns how many items were looked up."""
    import json as _json

    from app.models import HomeDepth
    from app.services import mfg, mfg_supply
    with session_scope() as db:
        loc, _name = mfg_supply.home_market(db, mfg.settings(db))
        if not loc or loc < 100_000_000 or not type_ids:
            return 0
        fresh = set() if force else set(db.scalars(select(HomeDepth.type_id).where(
            HomeDepth.location_id == loc, HomeDepth.type_id.in_(type_ids),
            HomeDepth.updated_at >= utcnow() - timedelta(minutes=HOME_STALE_MIN))))
        readers = has_scope(db, SCOPE_STRUCT_MARKET)
    want = set(type_ids) - fresh
    if not want or not readers or (not force and _home_retry_at.get(loc, utcnow()) > utcnow()):
        return 0
    orders = None
    for cid in readers:
        try:
            with session_scope() as db:
                token = await esi.access_token(db, cid)
            orders = await _all_pages(f"/markets/structures/{loc}", token)
            break
        except (esi.EsiError, esi.NoValidToken):
            continue
    if orders is None:                       # nobody could read it: keep what we had, ask again later
        _home_retry_at[loc] = utcnow() + HOME_RETRY
        return 0
    _home_retry_at.pop(loc, None)
    got = sell_levels(orders, loc, want)
    best = best_from_orders(orders, loc, want)
    now = utcnow()
    with session_scope() as db:
        for t in want:                       # no order there is an answer too: an empty list
            db.merge(HomeDepth(location_id=loc, type_id=t, levels=_json.dumps(got.get(t, [])), updated_at=now))
            # the same read gives the best prices (what a product sells for there)
            b = best.get(t) or {"best_sell": None, "best_buy": None, "sell_ids": []}
            db.merge(MarketBest(location_id=loc, type_id=t, best_sell=b["best_sell"], best_buy=b["best_buy"],
                                sell_ids=",".join(str(i) for i in b["sell_ids"]), updated_at=now))
        db.commit()
    return len(want)


async def _refresh_best(wanted: dict[tuple[int, int], set[int]], readers: list[int]) -> None:
    """Best competing prices where we have orders: NPC stations from the region's public
    orders (per type), structures from the structure market (needs a character that can
    dock there and the structure-markets scope)."""
    found: dict[tuple[int, int], dict] = {}
    for (loc, region), types in wanted.items():
        try:
            if loc < 100_000_000:
                for tid in types:
                    orders = await esi.get(f"/markets/{region}/orders",
                                           params={"order_type": "all", "type_id": tid})
                    for t, b in best_from_orders(orders or [], loc, {tid}).items():
                        found[(loc, t)] = b
            else:
                orders = None
                for cid in readers:
                    try:
                        with session_scope() as db:
                            token = await esi.access_token(db, cid)
                        orders = await _all_pages(f"/markets/structures/{loc}", token)
                        break
                    except (esi.EsiError, esi.NoValidToken):
                        continue
                got = best_from_orders(orders or [], loc, types)
                for t, b in got.items():
                    found[(loc, t)] = b
                if orders is not None:
                    # The market was read and these have no order in it any more: say so, or
                    # the last price seen (an order long gone) would be undercut for ever.
                    for t in set(types) - set(got):
                        found[(loc, t)] = {"best_sell": None, "best_buy": None, "sell_ids": []}
        except esi.EsiError as e:
            log.info("Market prices at %s unavailable: %s", loc, e)
    if not found:
        return
    now = utcnow()
    with session_scope() as db:
        for (loc, t), b in found.items():
            db.merge(MarketBest(location_id=loc, type_id=t, best_sell=b["best_sell"], best_buy=b["best_buy"],
                                sell_ids=",".join(str(i) for i in b["sell_ids"]), updated_at=now))
        db.commit()


async def _all_pages(path: str, token: str) -> list:
    out, page = [], 1
    while True:
        data = await esi.get(path, token=token, params={"page": page})
        out += data or []
        if not data or len(data) < 1000 or page >= 50:
            return out
        page += 1


# ------------------------------------------------------------------ planets

def _trim_pin(p: dict) -> dict:
    ex = p.get("extractor_details") or {}
    return {k: v for k, v in {
        "pin_id": p.get("pin_id"), "type_id": p.get("type_id"), "schematic_id": p.get("schematic_id"),
        "expiry_time": p.get("expiry_time"), "install_time": p.get("install_time"),
        "last_cycle_start": p.get("last_cycle_start"),
        "product_type_id": ex.get("product_type_id"), "qty_per_cycle": ex.get("qty_per_cycle"),
        "cycle_time": ex.get("cycle_time"), "heads": len(ex.get("heads") or []) or None,
        "at": [round(p["latitude"], 5), round(p["longitude"], 5)] if p.get("latitude") is not None and p.get("longitude") is not None else None,
        "contents": [{"type_id": c["type_id"], "amount": c["amount"]} for c in p.get("contents") or []] or None,
    }.items() if v is not None}


def _layout(detail: dict) -> str:
    """How a colony is wired: who sends what where, and the links it goes over."""
    return json.dumps({"routes": [[r.get("source_pin_id"), r.get("destination_pin_id"), r.get("content_type_id"), r.get("quantity"),
                                   r.get("waypoints") or []]
                                  for r in detail.get("routes") or []],
                       "links": [[x.get("source_pin_id"), x.get("destination_pin_id"), x.get("link_level") or 0]
                                 for x in detail.get("links") or []]})


async def sync_planets() -> None:
    with session_scope() as db:
        for t in _tokens_with(db, SCOPE_PLANETS):
            cid = t.character_id
            try:
                token = await esi.access_token(db, cid)
                res = await esi.get_cached_paged(db, f"planets:{cid}", f"/characters/{cid}/planets",
                                                 token=token, paged=False)
                if res.not_modified:
                    db.commit()
                    continue
                # Hold "nothing changed" back until the colonies are stored: if a planet's
                # details can't be read now, the next run reads the list again.
                state = db.get(SyncState, f"planets:{cid}")
                etag, expires = state.etag, state.expires_at
                state.etag, state.expires_at = None, None
                db.commit()
                # Only the planets opened in game since the last read: nothing else can have changed.
                was = {c.planet_id: c for c in db.scalars(select(PiColony).where(PiColony.character_id == cid))}
                listed = res.data or []
                todo = [p for p in listed if (c := was.get(p["planet_id"])) is None or not c.layout or not c.last_update
                        or c.last_update != _dt(p.get("last_update")) or c.num_pins != (p.get("num_pins") or 0)
                        or c.upgrade_level != (p.get("upgrade_level") or 0)]
                db.commit()
                colonies = []
                for p in todo:
                    detail = await esi.get(f"/characters/{cid}/planets/{p['planet_id']}", token=token) or {}
                    colonies.append((p, [_trim_pin(x) for x in detail.get("pins") or []], _layout(detail)))
                from app.services import pi
                for p, pins, _l in colonies:
                    if p["planet_id"] in was:
                        pi.note_visit(db, was[p["planet_id"]], pins, _dt(p.get("last_update")))
                gone = [i for i in was if i not in {p["planet_id"] for p in listed}] + [p["planet_id"] for p in todo]
                db.execute(delete(PiColony).where(PiColony.character_id == cid, PiColony.planet_id.in_(gone)))
                db.expire_all()
                now = utcnow()
                for p, pins, layout in colonies:
                    db.add(PiColony(character_id=cid, planet_id=p["planet_id"], layout=layout,
                                    planet_type=p.get("planet_type") or "", solar_system_id=p["solar_system_id"],
                                    upgrade_level=p.get("upgrade_level") or 0, num_pins=p.get("num_pins") or 0,
                                    last_update=_dt(p.get("last_update")), pins=json.dumps(pins), updated_at=now))
                state = db.get(SyncState, f"planets:{cid}")
                state.etag, state.expires_at = etag, expires
                db.commit()
                from app.esi import resolver
                await resolver.resolve_names(db, {i for _c, pins, _l in colonies for p in pins
                                                  for i in [p.get("product_type_id"), p.get("type_id"),
                                                            *[x["type_id"] for x in p.get("contents") or []]] if i})
                db.commit()
                await pi.resolve_schematics(db, {p.get("schematic_id") for _c, pins, _l in colonies
                                                 for p in pins if p.get("schematic_id")})
            except (esi.EsiError, esi.NoValidToken) as e:
                log.warning("Planet sync failed for %s: %s", cid, e)
                db.commit()
        # Factory names: also for colonies ESI didn't resend (unchanged since the last sync).
        from app.services import pi, prices
        await pi.resolve_schematics(db, pi.schematic_ids(db))
        try:
            pi.forecast_all(db)
            pi.close_visits(db, utcnow())
            pi.learn_rates(db, utcnow())
            db.commit()
        except Exception:  # noqa: BLE001 — a page without a forecast still shows what EVE last said
            log.exception("PI forecast failed")
            db.rollback()
        try:                                   # real output is read from these snapshots
            await prices.ensure(pi.valued_ids(db) | (pi.all_goods(db) if db.scalar(select(PiColony.planet_id).limit(1)) else set()))
            pi.record_samples(db)
        except Exception:  # noqa: BLE001 — a missed snapshot is caught up on the next sync
            log.exception("PI snapshot failed")
