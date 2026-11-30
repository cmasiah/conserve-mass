"""Bulk hauling jobs: item-exchange contracts assigned to the corp ("haul all this for me").

A requester posts many contracts at once, often 0 ISK, from several pickup systems. They're
grouped into one job (same issuer, issued within GROUP_WINDOW of each other), their items
are stored (so nothing is lost after the contracts close), the goods are valued at Jita
buy, and a destination hub is chosen: the nearest of the configured hubs, overridable.

Notes on EVE's side: accepting an item exchange completes it at once, so ESI shows the
contract "finished" as soon as the corp accepts. Here that means "the goods are in our
hands"; delivery is tracked on the job.
"""
import logging
import math
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope, utcnow
from app.esi import client as esi
from app.esi import resolver
from app.models import (
    BulkJob, Contract, ContractItem, Customer, MapSystem, Setting,
)
from app.models.couriers import FINISHED_EX
from app.services import prices
from app.services.notifier import enqueue
from app.utils import fmt_isk, fmt_m3

log = logging.getLogger(__name__)

GROUP_WINDOW = timedelta(hours=2)
AUTO_RETURNS = False      # old similarity-based return matching (replaced by job codes)


REQUESTERS_KEY = "bulk:requesters"
ISSUED_KEY = "bulk:issued"            # contracts the corp issued to others (return candidates)
AFFILIATION_KEY = "bulk:affiliation"      # character id -> corporation id (public, cached)
RETURN_ITEMS_KEY = "bulk:return_items"    # our issued contracts -> item type ids
NO_ITEMS_KEY = "bulk:no_items"          # contracts ESI has no item list for: don't ask again


def requesters(db: Session) -> list[str]:
    """Authorized bulk requesters: character or corporation names, as you typed them.
    Only their item exchanges become bulk jobs."""
    row = db.get(Setting, REQUESTERS_KEY)
    raw = (row.value if row else "").replace(",", "\n")
    return [n.strip() for n in raw.splitlines() if n.strip()]


def save_requesters(db: Session, text: str) -> None:
    names = []
    for n in (text or "").replace(",", "\n").splitlines():
        n = " ".join(n.split())
        if n and n.casefold() not in {x.casefold() for x in names}:
            names.append(n[:64])
    row = db.get(Setting, REQUESTERS_KEY) or Setting(key=REQUESTERS_KEY, value="")
    row.value = "\n".join(names)
    db.merge(row)


def _allowed(db: Session) -> set[str]:
    return {n.casefold() for n in requesters(db)}


def is_authorized(c: Contract, allowed: set[str]) -> bool:
    cust = c.customer
    names = {getattr(cust, "name", None), getattr(cust, "corporation_name", None)}
    return any(n and n.casefold() in allowed for n in names)


def is_haul(c: Contract, home_corp_id: int | None, allowed: set[str] | None = None) -> bool:
    """A haul request: a 0-ISK item exchange assigned to the corp by an authorized bulk
    requester (by character or corp name). Everything else (market sales, your own
    haulers' hand-offs, donations) is ignored. Paid hauls carry a reward, not a price."""
    if c.type != "item_exchange" or (c.price_isk or 0) > 0:
        return False
    if home_corp_id and c.issuer_corp_id == home_corp_id:
        return False
    return bool(allowed) and is_authorized(c, allowed)
HUBS_KEY = "bulk:hubs"
DEFAULT_HUBS = ("AC2E-3", "C-N4OD")          # first = where the JFs are based
OPEN_JOB = ("new", "accepted", "hauling")
ITEM_FETCH_PER_SYNC = 60                     # one ESI call per contract's items


# ------------------------------------------------------------------ settings

def hubs(db: Session) -> list[str]:
    row = db.get(Setting, HUBS_KEY)
    names = [n.strip() for n in (row.value if row else "").split(",") if n.strip()]
    return names or list(DEFAULT_HUBS)


def hub_systems(db: Session) -> list[MapSystem]:
    out = []
    for name in hubs(db):
        s = db.scalar(select(MapSystem).where(MapSystem.name == name))
        if s:
            out.append(s)
    return out


# ------------------------------------------------------------------ grouping

def assign_jobs(db: Session, contracts: list[Contract]) -> list[tuple[BulkJob, bool]]:
    """Put each bulk contract without a job into one: an open job from the same issuer
    whose contracts were issued within GROUP_WINDOW, else a new job.
    Returns [(job, is_new_job)] for jobs that got contracts."""
    touched: dict[int, tuple[BulkJob, bool]] = {}
    for c in sorted(contracts, key=lambda c: c.date_issued):
        if c.job_id or not c.is_bulk:
            continue
        job = db.scalar(select(BulkJob).where(
            BulkJob.issuer_id == c.issuer_id, BulkJob.corporation_id == c.corporation_id,
            BulkJob.status.in_(OPEN_JOB),
            BulkJob.first_issued_at <= c.date_issued + GROUP_WINDOW,
            BulkJob.last_issued_at >= c.date_issued - GROUP_WINDOW,
        ).order_by(BulkJob.last_issued_at.desc()))
        new = job is None
        if new:
            from app.services.hauls import new_code
            job = BulkJob(issuer_id=c.issuer_id, corporation_id=c.corporation_id,
                          first_issued_at=c.date_issued, last_issued_at=c.date_issued,
                          status="new", created_at=utcnow(), code=new_code(db))
            db.add(job)
            db.flush()
        job.first_issued_at = min(job.first_issued_at, c.date_issued)
        job.last_issued_at = max(job.last_issued_at, c.date_issued)
        c.job_id = job.id
        prev = touched.get(job.id)
        touched[job.id] = (job, new or (prev[1] if prev else False))
    db.flush()
    for job, _new in touched.values():
        db.refresh(job)
        update_status(job)
    return list(touched.values())


def update_status(job: BulkJob) -> None:
    """new: nothing accepted yet · accepted: some or all goods in our hands · closed: every
    contract was withdrawn or expired before we took anything. Delivered is set by you
    (Batch B watches the return contract)."""
    if job.status in ("delivered", "closed", "hauling"):
        return
    if any(c.status in FINISHED_EX for c in job.live):
        job.status = "accepted"
    elif not job.live:
        job.status = "closed"
        job.notes = job.notes or "Closed automatically: every contract was deleted, " \
                                 "cancelled or expired before it was accepted."


# ------------------------------------------------------------------ destination

@dataclass
class Pickup:
    system: MapSystem | None
    location_ids: set[int] = field(default_factory=set)
    contracts: list[Contract] = field(default_factory=list)
    m3: float = 0.0
    value: float = 0.0
    hub_ly: dict[str, float] = field(default_factory=dict)   # hub name -> straight LY
    nearest: str | None = None

    @property
    def name(self) -> str:
        return self.system.name if self.system else "Unknown system"


def _ly(a: MapSystem, b: MapSystem) -> float:
    from app.services.jump import LY_M
    return math.dist((a.x, a.y, a.z), (b.x, b.y, b.z)) / LY_M


def pickups(db: Session, job: BulkJob) -> list[Pickup]:
    """The job's contracts by pickup system, with the straight-line distance to each hub."""
    hs = hub_systems(db)
    by_sys: dict[int | None, Pickup] = {}
    for c in job.live:
        loc = c.start_location
        sid = loc.system_id if loc else None
        p = by_sys.get(sid)
        if p is None:
            p = by_sys[sid] = Pickup(db.get(MapSystem, sid) if sid else None)
        p.contracts.append(c)
        if c.start_location_id:
            p.location_ids.add(c.start_location_id)
        p.m3 += c.volume_m3 or 0
        p.value += c.value_isk or 0
    for p in by_sys.values():
        if p.system:
            p.hub_ly = {h.name: _ly(p.system, h) for h in hs}
            if p.hub_ly:
                p.nearest = min(p.hub_ly, key=p.hub_ly.get)
    return sorted(by_sys.values(), key=lambda p: (-p.m3, p.name))


def nearest_hub(db: Session, job: BulkJob) -> MapSystem | None:
    """The hub closest to the job's cargo: straight-line LY weighted by each pickup's m3
    (fewer, shorter jumps for most of the goods)."""
    ps = [p for p in pickups(db, job) if p.hub_ly]
    if not ps:
        return None
    total = {h: sum(p.hub_ly[h] * max(p.m3, 1) for p in ps) for h in ps[0].hub_ly}
    best = min(total, key=total.get)
    return db.scalar(select(MapSystem).where(MapSystem.name == best))


def choose_destination(db: Session, job: BulkJob) -> None:
    if job.dest_override:
        return
    hub = nearest_hub(db, job)
    if hub:
        job.dest_system_id = hub.system_id


# ------------------------------------------------------------------ items and value

def _value_contract(db: Session, c: Contract, price: dict[int, float]) -> None:
    """Fix the goods' value once (Jita buy at the time). Blueprint copies have no market
    price, so they count as 0."""
    if c.value_isk is not None or not c.items:
        return
    total = 0.0
    for it in c.items:
        if not it.is_included:
            continue
        unit = 0.0 if it.is_bpc else price.get(it.type_id, 0.0)
        it.unit_value = unit
        total += unit * it.quantity
    c.value_isk = total


def store_items(db: Session, contract_id: int, rows: list[dict]) -> None:
    for r in rows:
        if db.get(ContractItem, r["record_id"]):
            continue
        qty = r.get("quantity", 1)
        # raw_quantity: -1 = blueprint original, -2 = blueprint copy (one item each).
        db.add(ContractItem(record_id=r["record_id"], contract_id=contract_id,
                            type_id=r["type_id"], quantity=qty if qty > 0 else 1,
                            is_included=r.get("is_included", True),
                            is_bpc=r.get("raw_quantity") == -2))


# ------------------------------------------------------------------ after each sync

def _no_items(db: Session) -> set[int]:
    from app.services.jump import _get_json
    return set(_get_json(db, NO_ITEMS_KEY, []))


def _wanted(c, corp_id, allowed) -> bool:
    from app.services.hauls import wanted
    return wanted(c, corp_id, allowed)


def _needs_items(db: Session, corp_id: int) -> list[int]:
    """Bulk contracts from authorized requesters whose items haven't been read yet (and
    that ESI hasn't already said it has no item list for)."""
    allowed = _allowed(db)
    if not allowed:
        return []
    have = select(ContractItem.contract_id).distinct()
    skip = _no_items(db)
    cands = db.scalars(select(Contract).where(
        Contract.corporation_id == corp_id, Contract.type == "item_exchange",
        Contract.contract_id.not_in(have))).all()
    return [c.contract_id for c in cands
            if c.contract_id not in skip and _wanted(c, corp_id, allowed)][:ITEM_FETCH_PER_SYNC]


async def after_sync(corp_id: int, token: str) -> None:
    """Fetch items for new bulk contracts, price them, group into jobs, pick the hub, and
    queue notifications. Network calls happen before the short write at the end."""
    with session_scope() as db:
        todo = _needs_items(db, corp_id)
    fetched: dict[int, list[dict]] = {}
    unavailable: set[int] = set()
    for cid in todo:
        try:
            fetched[cid] = await esi.get(f"/corporations/{corp_id}/contracts/{cid}/items",
                                         token=token) or []
        except esi.EsiError as e:
            log.info("Items for contract %s unavailable: %s", cid, e)
            if getattr(e, "status", None) in (403, 404):
                unavailable.add(cid)   # gone or not visible: remember, don't ask again
    type_ids = {r["type_id"] for rows in fetched.values() for r in rows}
    if type_ids:
        from app.services.bulk_plan import fill_unit_volumes
        await fill_unit_volumes(type_ids)          # packaged m3 per unit, for the item ledger
        await prices.ensure(type_ids)
        with session_scope() as db:
            await resolver.resolve_names(db, type_ids)
            db.commit()

    with session_scope() as db:
        if unavailable:
            from app.services.jump import _set_json
            _set_json(db, NO_ITEMS_KEY, sorted(_no_items(db) | unavailable))
        for cid, rows in fetched.items():
            store_items(db, cid, rows)
        db.flush()
        from app.services import hauls
        allowed = _allowed(db)
        every = list(db.scalars(select(Contract).where(
            Contract.corporation_id == corp_id, Contract.type == "item_exchange")))
        bulk = [c for c in every if hauls.wanted(c, corp_id, allowed)]
        _drop_non_hauls(db, [c for c in every if not hauls.wanted(c, corp_id, allowed)])
        price = prices.jita_buy(db, {it.type_id for c in bulk for it in c.items})
        for c in bulk:
            _value_contract(db, c, price)
        touched = hauls.group_new(db, bulk)
        hauls.ensure_codes(db)
        for job, _new in touched:
            if job.priced_at is None and all(c.value_isk is not None for c in job.contracts):
                job.priced_at = utcnow()
            choose_destination(db, job)
        for job in db.scalars(select(BulkJob).where(BulkJob.status.in_(OPEN_JOB))):
            update_status(job)
        for job, is_new in touched:
            _notify_job(db, job, is_new)
        queue_expiry_alerts(db)
        db.commit()

    # Return contracts: the corp's own contracts to others, kept from the last full read.
    # Automatic linking by item similarity is off (it linked unrelated contracts); the
    # hauls redesign links returns by job code or by your confirmation instead.
    if not AUTO_RETURNS:
        return
    from app.services.jump import _get_json
    with session_scope() as db:
        issued = _get_json(db, ISSUED_KEY, [])
    if issued:
        corp_of = await _affiliations({r["assignee_id"] for r in issued})
        with session_scope() as db:
            known = _get_json(db, RETURN_ITEMS_KEY, {})
            todo = return_items_needed(db, corp_id, issued, corp_of, known)
        for cid in todo[:ITEM_FETCH_PER_SYNC]:
            try:
                rows = await esi.get(f"/corporations/{corp_id}/contracts/{cid}/items",
                                     token=token) or []
                known[str(cid)] = sorted({r["type_id"] for r in rows if r.get("is_included", True)})
            except esi.EsiError as e:
                log.info("Items for our contract %s unavailable: %s", cid, e)
                if getattr(e, "status", None) in (403, 404):
                    known[str(cid)] = None
        keep = {str(r["contract_id"]) for r in issued}
        known = {k: v for k, v in known.items() if k in keep}
        with session_scope() as db:
            from app.services.jump import _set_json
            _set_json(db, RETURN_ITEMS_KEY, known)
            match_returns(db, corp_id, issued, corp_of, known)
            db.commit()


def _drop_non_hauls(db: Session, contracts: list[Contract]) -> None:
    """Take contracts that aren't haul requests out of their jobs; delete jobs left empty
    (with their plans, earnings and collateral), e.g. after removing a requester."""
    emptied = {c.job_id for c in contracts if c.job_id}
    for c in contracts:
        c.job_id = None
    db.flush()
    for jid in emptied:
        job = db.get(BulkJob, jid)
        if job is not None:
            db.refresh(job)
            if not job.contracts:
                db.delete(job)


# ------------------------------------------------------------------ return contracts

def _dt(v):
    from datetime import datetime
    return datetime.fromisoformat(v.replace("Z", "+00:00")) if v else None


def remember_issued(db: Session, corp_id: int, rows: list[dict]) -> None:
    """Keep the contracts the corp issued to someone else (item exchanges and couriers),
    trimmed to what matching needs. Kept between syncs, since ESI only sends the list
    when it changed."""
    from app.services.jump import _set_json
    keep = ("contract_id", "type", "status", "issuer_corporation_id", "for_corporation",
            "assignee_id", "price", "date_issued", "date_completed")
    ours = [{k: r.get(k) for k in keep} for r in rows
            if r.get("type") in ("item_exchange", "courier")
            and r.get("issuer_corporation_id") == corp_id and r.get("for_corporation")
            and r.get("assignee_id")]
    _set_json(db, ISSUED_KEY, ours)


def is_character_id(i: int) -> bool:
    """Player character ids: 90,000,000-97,999,999 (older) or 2,100,000,000+ (newer).
    Corporations (98M), alliances (99M) and NPCs are not."""
    return 90_000_000 <= i < 98_000_000 or 2_100_000_000 <= i < 2_200_000_000


async def _affiliations(ids: set[int]) -> dict[int, int]:
    """Which corporation each character is in (ESI's public affiliation lookup, cached).
    Only character ids are asked about: ESI rejects the whole request if any id isn't a
    character. An id ESI still rejects is remembered (as 0) and not asked about again."""
    from app.services.jump import _get_json, _set_json
    with session_scope() as db:
        cache = {int(k): v for k, v in _get_json(db, AFFILIATION_KEY, {}).items()}
        known_corps = set(db.scalars(select(Customer.corporation_id)))
    todo = sorted(i for i in ids if i not in cache and i not in known_corps
                  and is_character_id(i))

    async def ask(batch: list[int]) -> None:
        try:
            rows = await esi.post("/characters/affiliation", batch)
        except esi.EsiError as e:
            if getattr(e, "status", None) == 400:
                if len(batch) == 1:
                    cache[batch[0]] = 0              # not a character: don't ask again
                    return
                mid = len(batch) // 2                # find the bad id(s)
                await ask(batch[:mid])
                await ask(batch[mid:])
                return
            log.info("Affiliation lookup failed: %s", e)
            return
        for r in rows or []:
            cache[int(r["character_id"])] = int(r["corporation_id"])

    for start in range(0, len(todo), 1000):
        await ask(todo[start:start + 1000])
    if todo:
        with session_scope() as db:
            _set_json(db, AFFILIATION_KEY, {str(k): v for k, v in cache.items()})
            db.commit()
    return cache


def _ours(corp_id: int, rows: list[dict]) -> list[dict]:
    return [r for r in rows if r.get("type") in ("item_exchange", "courier")
            and r.get("issuer_corporation_id") == corp_id and r.get("for_corporation")
            and r.get("assignee_id")]


def _returnable(db: Session) -> list[BulkJob]:
    """Only jobs whose goods are in our hands can be "returned"."""
    return [j for j in db.scalars(select(BulkJob).where(BulkJob.status != "closed"))
            if j.return_contract_id or j.status in ("accepted", "hauling")]


def _candidates(jobs: list[BulkJob], r: dict, corp_of: dict[int, int] | None) -> list[BulkJob]:
    """Jobs this contract could be the return of: assigned to the requester, their
    corporation or anyone in it, and issued after we took the goods."""
    issued = _dt(r.get("date_issued"))
    to = {r["assignee_id"], (corp_of or {}).get(r["assignee_id"])}
    return [j for j in jobs if j.return_contract_id is None and j.paid_at is None
            and to & {j.issuer_id, getattr(j.customer, "corporation_id", None)} - {None}
            and issued and _held_since(j) and issued >= _held_since(j)]


def job_types(job: BulkJob) -> set[int]:
    return {it.type_id for c in job.live for it in c.items}


GOODS_SHARE = 0.5     # a return must be mostly the job's own goods


def goods_match(job: BulkJob, ret_types) -> bool:
    """A return carries the job's goods back. A sale to the same people (other items) is a
    sale. Jobs ESI gave us no item list for can't be checked, so they match on recipient."""
    want = job_types(job)
    if not want:
        return True
    if not ret_types:
        return False                       # couldn't read the contract's items
    ret = set(ret_types)
    return len(ret & want) / len(ret) >= GOODS_SHARE


def return_items_needed(db: Session, corp_id: int, rows: list[dict],
                        corp_of: dict[int, int] | None, known: dict) -> list[int]:
    """Corp-issued contracts that might be a job's return and whose items we haven't read."""
    jobs = [j for j in _returnable(db) if job_types(j)]
    linked = {j.return_contract_id for j in jobs}
    return [r["contract_id"] for r in _ours(corp_id, rows)
            if str(r["contract_id"]) not in known and r["contract_id"] not in linked
            and _candidates(jobs, r, corp_of)]


def match_returns(db: Session, corp_id: int, rows: list[dict],
                  corp_of: dict[int, int] | None = None,
                  items_of: dict[str, list[int] | None] | None = None) -> int:
    """Spot contracts the corp issued back to a bulk job's requester (an item exchange at
    your price, or a courier) carrying the job's goods. When they complete: the job is
    delivered and, for an item exchange, its price is what you earned. Synchronous: runs
    inside a short write. items_of (contract id -> type ids) checks the goods; without it
    only the recipient and timing are checked."""
    ours = _ours(corp_id, rows)
    if not ours:
        return 0
    jobs = _returnable(db)
    by_contract = {j.return_contract_id: j for j in jobs if j.return_contract_id}
    matched = 0
    for r in sorted(ours, key=lambda r: r.get("date_issued") or ""):
        job = by_contract.get(r["contract_id"])
        if job is None:
            cands = _candidates(jobs, r, corp_of)
            if items_of is not None:
                cands = [j for j in cands if goods_match(j, items_of.get(str(r["contract_id"])))]
            if not cands:
                continue
            job = max(cands, key=lambda j: j.first_issued_at)
            job.return_contract_id = r["contract_id"]
            by_contract[r["contract_id"]] = job
        matched += 1
        job.return_type = r["type"]
        job.return_status = r.get("status")
        price = r.get("price") if r["type"] == "item_exchange" else None
        job.return_price_isk = price or None
        if r.get("status") in FINISHED_EX and job.paid_at is None:
            done_at = _dt(r.get("date_completed")) or utcnow()
            job.status = "delivered"
            job.delivered_at = job.delivered_at or done_at
            if price:
                job.agreed_reward_isk = price
                job.paid_at = done_at
            _notify_done(db, job, price)
    return matched


# ------------------------------------------------------------------ stages
# What happened to a job's goods, as shown on Bulk Haul and the job page:
#   open        contracts issued to us, none accepted yet
#   outstanding accepted (EVE says "finished") but not contracted back yet  (orange)
#   contracted  the corp contracted the goods back; waiting for them to accept (blue)
#   completed   they accepted the return (paid, for an item exchange)        (green)
RETURN_FAILED = ("rejected", "expired", "deleted", "failed", "reversed")
STAGE_LABELS = {"open": "open", "outstanding": "accepted · outstanding",
                "contracted": "contracted back", "completed": "completed"}


def job_stage(job: BulkJob) -> str:
    if job.paid_at or job.status == "delivered" or job.return_status in FINISHED_EX:
        return "completed"
    if job.return_contract_id and job.return_status not in RETURN_FAILED:
        return "contracted"
    if any(c.status in FINISHED_EX for c in job.live):
        return "outstanding"
    return "open"


def contract_stage(c, job: BulkJob) -> str:
    """A contract not accepted yet is open whatever the job's stage."""
    return job_stage(job) if c.status in FINISHED_EX else "open"


def tracker(db: Session, days: int = 14) -> list[dict]:
    """Bulk jobs to follow on Bulk Haul: every open one, plus those completed lately."""
    since = utcnow() - timedelta(days=days)
    rows = []
    for job in db.scalars(select(BulkJob).where(BulkJob.status != "closed")
                          .order_by(BulkJob.last_issued_at.desc())):
        stage = job_stage(job)
        if stage == "completed" and (job.paid_at or job.delivered_at or job.last_issued_at) < since:
            continue
        taken = [c for c in job.live if c.status in FINISHED_EX]
        dest = db.get(MapSystem, job.dest_system_id) if job.dest_system_id else None
        rows.append({"job": job, "stage": stage, "label": STAGE_LABELS[stage],
                     "taken": len(taken), "total": len(job.live),
                     "m3": sum(c.volume_m3 or 0 for c in job.live),
                     "dest": dest.name if dest else None,
                     "isk": job.agreed_reward_isk if stage == "completed" else job.return_price_isk,
                     "failed": job.return_status if job.return_status in RETURN_FAILED else None})
    order = {"outstanding": 0, "contracted": 1, "open": 2, "completed": 3}
    return sorted(rows, key=lambda r: order[r["stage"]])


def _notify_done(db: Session, job: BulkJob, price: float | None) -> None:
    cust = db.get(Customer, job.issuer_id)
    if cust and cust.silenced:
        return
    who = cust.name if cust and cust.name else str(job.issuer_id)
    enqueue(db, ref=f"bulkdone:{job.id}", kind="bulk_job",
            title="💰 Bulk job paid" if price else "✅ Bulk job delivered",
            body=f"{who} accepted the return contract." + (
                f"\n**Earned:** {fmt_isk(price)} ISK" if price else ""),
            url=f"{get_settings().base_url}/contracts/bulk/{job.id}", subject_id=job.issuer_id)


# ------------------------------------------------------------------ notifications

def job_line(db: Session, job: BulkJob) -> str:
    who = job.requester
    n = len(job.live)
    ps = {c.start_location.system_name for c in job.live
          if c.start_location and c.start_location.system_name}
    pay = (f"💰 {fmt_isk(job.upfront_isk)} ISK upfront" if job.price_mode == "upfront"
           else "🧾 price after")
    value = f" · {fmt_isk(job.value_isk)} ISK of goods" if job.value_isk else ""
    return (f"{who}: {n} contract{'s' if n != 1 else ''}, {fmt_m3(job.m3)}, "
            f"{len(ps)} pickup system{'s' if len(ps) != 1 else ''}{value} · {pay}")


def _held_since(job: BulkJob):
    times = [c.date_completed or c.date_accepted for c in job.live
             if c.status in FINISHED_EX and (c.date_completed or c.date_accepted)]
    return min(times) if times else None


def _notify_job(db: Session, job: BulkJob, is_new: bool) -> None:
    cust = db.get(Customer, job.issuer_id)
    if cust and cust.silenced:
        return
    # Only live work: a job with contracts still to accept, issued in the last day (never
    # a flood of old jobs when the app first reads the corp's history).
    if not job.waiting or job.last_issued_at < utcnow() - timedelta(days=1):
        return
    dest = db.get(MapSystem, job.dest_system_id) if job.dest_system_id else None
    body = job_line(db, job) + (f"\n**Nearest hub:** {dest.name}" if dest else "")
    url = f"{get_settings().base_url}/contracts/bulk/{job.id}"
    # One message per job; contracts that join later (same issuer, within 2h) update the
    # count via a second ref so a growing job is noticed once more, not per contract.
    ref = f"bulkjob:{job.id}" if is_new else f"bulkjob:{job.id}:{len(job.contracts)}"
    enqueue(db, ref=ref, kind="bulk_job",
            title=("📦 Bulk job assigned to the corp" if is_new
                   else "📦 Bulk job grew"),
            body=body, url=url, line=job_line(db, job), subject_id=job.issuer_id)


def queue_expiry_alerts(db: Session) -> None:
    """One heads-up per job when unaccepted contracts expire within the warning window."""
    from app.services.prefs import expiry_hours
    horizon = utcnow() + timedelta(hours=expiry_hours(db))
    now = utcnow()
    for job in db.scalars(select(BulkJob).where(BulkJob.status.in_(("new", "accepted")))):
        waiting = [c for c in job.waiting if c.date_expired]
        soon = [c for c in waiting if now < c.date_expired <= horizon]
        if not soon:
            continue
        first = min(c.date_expired for c in soon)
        enqueue(db, ref=f"bulkexp:{job.id}:{first:%Y%m%d}", kind="bulk_expiring",
                title="⏳ Bulk job contracts expiring soon",
                body=f"{job_line(db, job)}\n**{len(soon)}** not accepted yet; the first "
                     f"expires {first:%Y-%m-%d %H:%M} EVE.",
                url=f"{get_settings().base_url}/contracts/bulk/{job.id}",
                subject_id=job.issuer_id)


# ------------------------------------------------------------------ stockpile exclusion

def reserved_quantities(db: Session) -> dict[int, int]:
    """Goods from open bulk jobs that are in our hands: someone else's, so Materials and
    Stockpile must not count them. type_id -> quantity."""
    out: dict[int, int] = {}
    rows = db.execute(select(ContractItem.type_id, ContractItem.quantity).join(
        Contract, Contract.contract_id == ContractItem.contract_id).join(
        BulkJob, BulkJob.id == Contract.job_id).where(
        BulkJob.status.in_(OPEN_JOB), Contract.status.in_(FINISHED_EX),
        ContractItem.is_included.is_(True)))
    for tid, qty in rows:
        out[tid] = out.get(tid, 0) + int(qty or 0)
    return out
