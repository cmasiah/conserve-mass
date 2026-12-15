"""Jita 4-4 prices for valuing cargo (bulk jobs, collateral) and fuel.

Source: Janice (janice.e-351.com) when an API key is saved (Setup > Discord), otherwise
Fuzzwork's market aggregates (one request covers hundreds of item types, no key).
"Jita buy" is the top 5% of buy orders by volume (what you'd get selling now, without one
odd high order skewing it). If Fuzzwork can't be reached, CCP's universe-wide average
price is used instead and marked as an estimate.

Prices are cached in market_prices for about an hour.
"""
import logging
import os
from datetime import timedelta

import re

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import session_scope, utcnow
from app.esi import client as esi
from app.models import MarketPrice

log = logging.getLogger(__name__)

JITA_STATION = 60003760
FUZZWORK_URL = "https://market.fuzzwork.co.uk/aggregates/"
MAX_AGE = timedelta(hours=1)
CHUNK = 200


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def parse_fuzzwork(data: dict) -> dict[int, tuple[float | None, float | None]]:
    """{type_id: (jita_buy, jita_sell)} from Fuzzwork's aggregates JSON."""
    out = {}
    for k, v in (data or {}).items():
        try:
            tid = int(k)
        except ValueError:
            continue
        buy, sell = (v or {}).get("buy") or {}, (v or {}).get("sell") or {}
        out[tid] = (_num(buy.get("percentile")) or _num(buy.get("max")),
                    _num(sell.get("percentile")) or _num(sell.get("min")))
    return out


async def _fuzzwork(type_ids: list[int]) -> dict[int, tuple]:
    out = {}
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "conserve-mass-ops"}) as c:
        for i in range(0, len(type_ids), CHUNK):
            chunk = type_ids[i:i + CHUNK]
            r = await c.get(FUZZWORK_URL, params={"station": JITA_STATION,
                                                  "types": ",".join(map(str, chunk))})
            r.raise_for_status()
            out.update(parse_fuzzwork(r.json()))
    return out


JANICE_URL = "https://janice.e-351.com/api/rest/v2/pricer"
JANICE_KEY = "prices:janice_key"     # settings row; JANICE_API_KEY in .env works too
JITA_MARKET = 2                      # Janice's market id for Jita 4-4


def janice_key(db: Session | None = None) -> str:
    """The Janice API key: the one saved on Setup > Discord, else JANICE_API_KEY from .env."""
    from app.models import Setting
    if db is None:
        with session_scope() as s:
            return janice_key(s)
    row = db.get(Setting, JANICE_KEY)
    return (row.value if row and row.value else os.environ.get("JANICE_API_KEY", "")).strip()


def set_janice_key(db: Session, key: str) -> None:
    from app.models import Setting
    key = (key or "").strip()
    row = db.get(Setting, JANICE_KEY)
    if not key:
        if row is not None:
            db.delete(row)
        return
    db.merge(Setting(key=JANICE_KEY, value=key))


def parse_janice(data) -> dict[int, tuple[float | None, float | None]]:
    """{type_id: (jita_buy, jita_sell)} from Janice's pricer answer (a list, one per item):
    the top-5% averages when given, else the immediate prices."""
    out = {}
    for row in data if isinstance(data, list) else []:
        tid = ((row or {}).get("itemType") or {}).get("eid")
        if not tid:
            continue
        top, now = row.get("top5AveragePrices") or {}, row.get("immediatePrices") or {}
        out[int(tid)] = (_num(top.get("buyPrice")) or _num(now.get("buyPrice")),
                         _num(top.get("sellPrice")) or _num(now.get("sellPrice")))
    return out


async def _janice(type_ids: list[int], key: str) -> dict[int, tuple]:
    out = {}
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "conserve-mass-ops", "X-ApiKey": key,
                                                      "Content-Type": "text/plain", "Accept": "application/json"}) as c:
        for i in range(0, len(type_ids), CHUNK):
            from app.services import janice_usage
            try:
                r = await c.post(JANICE_URL, params={"market": JITA_MARKET}, content="\n".join(map(str, type_ids[i:i + CHUNK])))
            except httpx.HTTPError:
                janice_usage.note(None)
                raise
            janice_usage.note(r.status_code, getattr(r, "headers", None))
            r.raise_for_status()
            out.update(parse_janice(r.json()))
    return out


JANICE_LINK = re.compile(r"janice\.e-351\.com/a/([A-Za-z0-9]+)")


def janice_appraisal(code: str, key: str | None = None) -> str:
    """A Janice appraisal (from its link) as inventory lines, "Name<TAB>quantity", ready for the
    usual item reader. Needs the Janice API key (Setup). Raises on a bad code or no key."""
    key = key or janice_key()
    if not key:
        raise ValueError("Janice links need the Janice API key (Services › Command Center › Setup › Discord)")
    from app.services import janice_usage
    try:
        r = httpx.get(f"https://janice.e-351.com/api/rest/v2/appraisal/{code}", timeout=20,
                      headers={"User-Agent": "conserve-mass-ops", "X-ApiKey": key, "Accept": "application/json"})
    except httpx.HTTPError:
        janice_usage.note(None, kind="appraisals")
        raise
    janice_usage.note(r.status_code, getattr(r, "headers", None), kind="appraisals")
    r.raise_for_status()
    lines = []
    for it in (r.json() or {}).get("items") or []:
        name, n = ((it.get("itemType") or {}).get("name") or "").strip(), it.get("amount") or 0
        if name and n:
            lines.append(f"{name}\t{int(n)}")
    if not lines:
        raise ValueError("That Janice appraisal has no items")
    return "\n".join(lines)


async def _esi_average() -> dict[int, tuple]:
    rows = await esi.get("/markets/prices")
    return {r["type_id"]: (_num(r.get("average_price")), None) for r in rows or []}


async def ensure(type_ids: set[int], force: bool = False) -> None:
    """Refresh prices that are missing or older than an hour (all of them with force).
    Network first, then one short write (no transaction held across the awaits)."""
    with session_scope() as db:
        fresh = set() if force else set(db.scalars(select(MarketPrice.type_id).where(
            MarketPrice.type_id.in_(type_ids), MarketPrice.updated_at >= utcnow() - MAX_AGE)))
    need = sorted(set(type_ids) - fresh)
    if not need:
        return
    source, got = "fuzzwork", {}
    key = janice_key()
    if key:
        try:
            got = await _janice(need, key)
            source = "janice"
        except Exception as e:  # noqa: BLE001 — Fuzzwork next
            log.info("Janice prices unavailable (%s); using Fuzzwork", e)
            got = {}
    try:
        if not got:
            source, got = "fuzzwork", await _fuzzwork(need)
    except Exception as e:  # noqa: BLE001 — fall back to CCP's averages
        log.info("Jita prices unavailable from Fuzzwork (%s); using ESI averages", e)
        source, got = "esi", {}
        try:
            allp = await _esi_average()
            got = {t: allp[t] for t in need if t in allp}
        except Exception as e2:  # noqa: BLE001
            log.warning("No prices available: %s", e2)
            return
    now = utcnow()
    with session_scope() as db:
        for tid in need:
            buy, sell = got.get(tid, (None, None))
            db.merge(MarketPrice(type_id=tid, jita_buy=buy, jita_sell=sell, source=source,
                                 updated_at=now))
        db.commit()


def jita_buy(db: Session, type_ids: set[int]) -> dict[int, float]:
    return {p.type_id: p.jita_buy for p in db.scalars(
        select(MarketPrice).where(MarketPrice.type_id.in_(type_ids))) if p.jita_buy}


_refreshing: set = set()          # background refreshes, kept by reference until they finish


async def ensure_quick(type_ids: set[int], wait: float = 12.0) -> None:
    """For pages: wait for a refresh only when an item has never been priced. When every item
    has a price (just older than an hour), the page uses it and the refresh runs in the
    background for the next visit, instead of holding the page for up to `wait` seconds."""
    import asyncio
    ids = set(type_ids)
    with session_scope() as db:
        known = set(db.scalars(select(MarketPrice.type_id).where(MarketPrice.type_id.in_(ids))))
    if ids <= known:
        if not _refreshing:                    # one refresh at a time is plenty
            task = asyncio.create_task(ensure(ids))
            _refreshing.add(task)
            task.add_done_callback(_refreshing.discard)
        return
    await asyncio.wait_for(ensure(ids), timeout=wait)


def jita_sell(db: Session, type_ids: set[int]) -> dict[int, float]:
    return {p.type_id: p.jita_sell for p in db.scalars(
        select(MarketPrice).where(MarketPrice.type_id.in_(type_ids))) if p.jita_sell}


def source_of(db: Session, type_ids: set[int]) -> str:
    """'fuzzwork', 'esi' (estimate) or '' when nothing is priced."""
    srcs = set(db.scalars(select(MarketPrice.source).where(MarketPrice.type_id.in_(type_ids))))
    return "esi" if "esi" in srcs else ("janice" if srcs == {"janice"} else ("fuzzwork" if srcs else ""))
