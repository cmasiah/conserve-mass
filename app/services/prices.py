"""Jita 4-4 prices for valuing cargo (bulk jobs, collateral) and fuel.

Source: Fuzzwork's market aggregates (one request covers hundreds of item types, no key).
Janice is not asked for these: its key is kept for appraisal links (janice_appraisal).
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
RETRY = timedelta(minutes=10)      # how soon Jita is asked again after CCP's average stood in
CHUNK = 200
# Items whose real Jita price could not be read again (Fuzzwork down): {type id: not asked
# again before}. Kept here, not written into the price row: a row's updated_at stays the
# moment its Jita price was really read, so an old price shows as old.
_wait: dict[int, object] = {}


def forget_waits() -> None:
    """Ask Jita again at the next refresh, whatever failed before."""
    _wait.clear()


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


async def _fuzzwork(type_ids: list[int], station: int = JITA_STATION) -> dict[int, tuple]:
    out = {}
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "conserve-mass-ops"}) as c:
        for i in range(0, len(type_ids), CHUNK):
            chunk = type_ids[i:i + CHUNK]
            r = await c.get(FUZZWORK_URL, params={"station": station,
                                                  "types": ",".join(map(str, chunk))})
            r.raise_for_status()
            out.update(parse_fuzzwork(r.json()))
    return out


# The other trade hubs (their main stations). Never read on a page load: asked for by hand,
# for the items of one buy list, and kept in memory for an hour.
OTHER_HUBS = {"Amarr": 60008494, "Dodixie": 60011866, "Rens": 60004588, "Hek": 60005686}
_HUB_SELL: dict[tuple[int, int], tuple[float | None, object]] = {}


async def ensure_hubs(type_ids: set[int], force: bool = False) -> None:
    """Fetch the sell price of these items at each other hub, unless it is under an hour old.
    A hub that fails keeps what it had: the others still answer."""
    now = utcnow()
    for name, station in OTHER_HUBS.items():
        want = sorted(t for t in type_ids
                      if force or (station, t) not in _HUB_SELL or now - _HUB_SELL[(station, t)][1] > MAX_AGE)
        if not want:
            continue
        try:
            got = await _fuzzwork(want, station)
        except Exception as e:                                   # noqa: BLE001 (one hub down is not an error)
            log.warning("prices at %s failed: %s", name, e)
            continue
        for t in want:
            _HUB_SELL[(station, t)] = ((got.get(t) or (None, None))[1], now)


def hub_sells(type_ids: set[int]) -> tuple[dict[int, dict[str, float]], object]:
    """What is kept: ({type_id: {hub: sell price}}, when the oldest of it was read; None when
    nothing has been asked for yet). Prices over an hour old are left out."""
    now, out, oldest = utcnow(), {}, None
    for name, station in OTHER_HUBS.items():
        for t in type_ids:
            hit = _HUB_SELL.get((station, t))
            if hit is None or now - hit[1] > MAX_AGE:
                continue
            oldest = hit[1] if oldest is None or hit[1] < oldest else oldest
            if hit[0]:
                out.setdefault(t, {})[name] = hit[0]
    return out, oldest


JANICE_KEY = "prices:janice_key"     # settings row; JANICE_API_KEY in .env works too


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


def janice_create(text: str, key: str | None = None) -> str:
    """Have Janice appraise a "Name quantity" list (Jita, at buy) and keep it: the link to it.
    Needs the Janice API key (Setup). Raises ValueError with what to do when it can't."""
    key = key or janice_key()
    if not key:
        raise ValueError("Add the Janice API key in Setup first")
    from app.services import janice_usage
    try:
        r = httpx.post("https://janice.e-351.com/api/rest/v2/appraisal", timeout=30, content=text.encode(),
                       params={"market": 2, "designation": "appraisal", "pricing": "buy", "pricingVariant": "immediate",
                               "persist": "true", "compactize": "true", "pricePercentage": 1},
                       headers={"User-Agent": "conserve-mass-ops", "X-ApiKey": key, "Accept": "application/json", "Content-Type": "text/plain"})
    except httpx.HTTPError as e:
        janice_usage.note(None, kind="appraisals")
        raise ValueError("Janice did not answer, try again") from e
    janice_usage.note(r.status_code, getattr(r, "headers", None), kind="appraisals")
    if r.status_code in (401, 403):
        raise ValueError("Janice refused the API key")
    if r.status_code >= 400:
        raise ValueError(f"Janice answered with an error ({r.status_code})")
    try:
        code = str((r.json() or {}).get("code") or "")
    except ValueError:
        code = ""
    if not re.fullmatch(r"[A-Za-z0-9]+", code):
        raise ValueError("Janice gave no link back")
    return f"https://janice.e-351.com/a/{code}"


async def _esi_average() -> dict[int, tuple]:
    rows = await esi.get("/markets/prices")
    return {r["type_id"]: (_num(r.get("average_price")), None) for r in rows or []}


async def ensure(type_ids: set[int], force: bool = False) -> None:
    """Refresh Jita prices that are missing or older than an hour (all of them with force).
    Network first, then one short write (no transaction held across the awaits)."""
    with session_scope() as db:
        fresh = set() if force else set(db.scalars(select(MarketPrice.type_id).where(
            MarketPrice.type_id.in_(type_ids), MarketPrice.updated_at >= utcnow() - MAX_AGE)))
    if not force:
        start = utcnow()
        fresh |= {t for t in type_ids if t in _wait and _wait[t] > start}      # asked a few minutes ago, in vain
    need = sorted(set(type_ids) - fresh)
    if not need:
        return
    # Fuzzwork (free, no key), else CCP's averages. Janice is kept for appraisal links: these
    # checks run about hourly and would spend the key's allowance on routine prices.
    try:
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
        if source == "esi":
            # CCP's average is not a Jita price. It never replaces one (the last real price,
            # however old, is the better figure), and where it stands in for an item with no
            # price at all it is marked "esi" and counts as stale, so Jita is asked again soon.
            real = set(db.scalars(select(MarketPrice.type_id).where(
                MarketPrice.type_id.in_(need), MarketPrice.source != "esi",
                (MarketPrice.jita_buy.is_not(None)) | (MarketPrice.jita_sell.is_not(None)))))
            again = now - MAX_AGE + RETRY
            for tid in real:
                _wait[tid] = now + RETRY       # keep it, with its own age; do not ask again for a while
            for tid in set(need) - real:
                buy, sell = got.get(tid, (None, None))
                db.merge(MarketPrice(type_id=tid, jita_buy=buy, jita_sell=sell, source=source, updated_at=again))
        else:
            for tid in need:
                buy, sell = got.get(tid, (None, None))
                db.merge(MarketPrice(type_id=tid, jita_buy=buy, jita_sell=sell, source=source,
                                     updated_at=now))
                _wait.pop(tid, None)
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
