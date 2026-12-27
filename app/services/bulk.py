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
import re
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope, utcnow
from app.esi import client as esi
from app.esi import resolver
from app.models import (
    BulkJob, BulkReturn, Contract, ContractItem, Customer, Location, MapSystem, Setting,
)
from app.models.couriers import FINISHED_EX
from app.services import prices
from app.services.notifier import enqueue
from app.utils import fmt_delta, fmt_isk, fmt_m3

log = logging.getLogger(__name__)

GROUP_WINDOW = timedelta(hours=2)


REQUESTERS_KEY = "bulk:requesters"
ISSUED_KEY = "bulk:issued"            # contracts the corp issued to others (return candidates)
PERSONAL_KEY = "bulk:issued_personal"  # ...and the ones your characters issued themselves ("by")
WARNED_KEY = "bulk:return_warned"      # returns already warned about (extra / wrong place)
AFFILIATION_KEY = "bulk:affiliation"      # character id -> corporation id (public, cached)
NO_ITEMS_KEY = "bulk:no_items"          # contracts ESI has no item list for: don't ask again


def requesters(db: Session) -> list[str]:
    """Authorized bulk requesters: character or corporation names, as you typed them.
    Only their item exchanges become bulk jobs."""
    from app.services import memo
    raw = (memo.setting(db, REQUESTERS_KEY) or "").replace(",", "\n")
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


def migrate_requesters(db: Session) -> int:
    """The old bulk requester list, moved onto customer records: each name found as a
    corporation or character you've had contracts from (or a resolved name) gets its record
    marked Trusted (a record is made when there's none) and leaves the list. A name that
    can't be found yet stays on the list, and still counts, until it can. Returns how many moved."""
    from app.models import Customer, EntityName
    from app.services.hauling_v2 import customers
    names = requesters(db)
    if not names:
        return 0
    keep, moved = [], 0
    for n in names:
        low = n.casefold()
        corp = db.scalar(select(Customer.corporation_id).where(func.lower(Customer.corporation_name) == low,
                                                              Customer.corporation_id.is_not(None)).limit(1))
        char = None if corp else db.scalar(select(Customer.character_id).where(func.lower(Customer.name) == low).limit(1))
        if not corp and not char:
            row = db.scalar(select(EntityName).where(func.lower(EntityName.name) == low,
                                                     EntityName.category.in_(("corporation", "character"))).limit(1))
            if row is not None:
                corp, char = (row.entity_id, None) if row.category == "corporation" else (None, row.entity_id)
        if not corp and not char:
            keep.append(n)
            continue
        kind, eid = ("corporation", corp) if corp else ("character", char)
        group = customers.group_of(db, kind, eid)
        if group is None:
            group = customers.create_group(db)
            customers.link(db, group, kind, eid, n, head=True)
        group.trusted = True
        moved += 1
    if moved:
        save_requesters(db, "\n".join(keep))
        db.flush()
    return moved


class Allowed(set):
    """Who may send bulk work that comes in by itself: the names on the bulk requester list,
    plus every character and corporation on a customer record marked Trusted (by id, so
    trusting a record in the customer hub is enough). `chars` / `corps`: id -> trusted, for
    every character and corporation on any record (a character's own record wins over its
    corporation's, as customers.group_of decides)."""

    def __init__(self, names=(), chars=None, corps=None):
        super().__init__(names)
        self.chars: dict[int, bool] = chars or {}
        self.corps: dict[int, bool] = corps or {}

    def __bool__(self) -> bool:
        return bool(len(self) or any(self.chars.values()) or any(self.corps.values()))


def _allowed(db: Session) -> Allowed:
    from app.models import HaulCustomerGroup, HaulGroupMember
    chars: dict[int, bool] = {}
    corps: dict[int, bool] = {}
    for m, trusted in db.execute(select(HaulGroupMember, HaulCustomerGroup.trusted)
                                 .join(HaulCustomerGroup, HaulCustomerGroup.id == HaulGroupMember.group_id)):
        if m.kind == "character":
            chars[m.entity_id] = bool(trusted)
        elif m.kind == "corporation":
            corps[m.entity_id] = bool(trusted)
    return Allowed({n.casefold() for n in requesters(db)}, chars, corps)


def is_authorized(c: Contract, allowed: set[str]) -> bool:
    cust = c.customer
    names = {getattr(cust, "name", None), getattr(cust, "corporation_name", None)}
    if any(n and n.casefold() in allowed for n in names):
        return True
    if isinstance(allowed, Allowed):                 # a trusted customer record
        if c.for_corporation and c.issuer_corp_id:
            return allowed.corps.get(c.issuer_corp_id, False)
        if c.issuer_id in allowed.chars:
            return allowed.chars[c.issuer_id]
        corp = c.issuer_corp_id or getattr(cust, "corporation_id", None)
        return allowed.corps.get(corp, False) if corp else False
    return False


def nothing_to_haul(c: Contract) -> bool:
    """A contract with nothing a freighter could carry: blueprint copies only (a hand-out,
    like copies from the Cherry library), or no volume at all."""
    got = [i for i in c.items if i.is_included]
    if got and all(i.is_bpc for i in got):
        return True
    return c.volume_m3 is not None and c.volume_m3 < 1


def is_haul(c: Contract, home_corp_id: int | None, allowed: set[str] | None = None) -> bool:
    """A haul request: a 0-ISK item exchange assigned to the corp by an authorized bulk
    requester (by character or corp name). Everything else (market sales, your own
    haulers' hand-offs, donations) is ignored. Paid hauls carry a reward, not a price."""
    if c.type != "item_exchange" or (c.price_isk or 0) > 0:
        return False
    if home_corp_id and c.issuer_corp_id == home_corp_id:
        return False
    if nothing_to_haul(c):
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


def _aliases(name: str) -> list[str]:
    """How a hub gets written in a contract note: 'C-N4OD' as 'C-N', 'AC2E-3' as 'AC2'."""
    n = name.lower()
    out = {n}
    head, _, tail = n.partition("-")
    if tail:
        if len(head) >= 3:
            out.add(head)
            if head[-1].isalpha():
                out.add(head[:-1])
        else:
            lead = re.match(r"[a-z]+", tail)
            if lead:
                out.add(f"{head}-{lead.group(0)}")
    return sorted(out, key=len, reverse=True)


_URL = re.compile(r"https?://\S+|www\.\S+", re.I)


def _plain(text: str | None) -> str:
    """The note without links (a Janice link's random letters must not read as a system)."""
    return _URL.sub(" ", text or "")


def hub_in_text(text: str, hubs_: list[MapSystem]) -> MapSystem | None:
    """The one hub a note names ('C-N please'), or None if it names none or several."""
    low = _plain(text).lower()
    found = {h.system_id: h for h in hubs_
             if any(re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", low) for a in _aliases(h.name))}
    return next(iter(found.values())) if len(found) == 1 else None


def systems_named(text: str, systems: list[MapSystem]) -> list[MapSystem]:
    """The systems a note names ('R3W', 'to C-N'), by their short forms. When it names
    several, the one after "to" is the drop-off ("AC2 to R3W")."""
    low = _plain(text).lower()
    found = [m for m in systems
             if any(re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", low) for a in _aliases(m.name))]
    if len(found) > 1:
        after_to = [m for m in found
                    if any(re.search(rf"\bto\s+{re.escape(a)}(?![a-z0-9])", low) for a in _aliases(m.name))]
        if len(after_to) == 1:
            return after_to
    return found


def known_systems(db: Session) -> list[MapSystem]:
    """Systems a contract title can name: everything in your hubs' regions plus every system
    you've dealt with in a contract (pickups and drop-offs), so "Bulk to R3W" works even
    when R3W isn't one of your two hubs."""
    hubs_ = hub_systems(db)
    ids = {h.system_id for h in hubs_}
    seen = select(Contract.start_location_id).union(select(Contract.end_location_id))
    ids |= {i for i in db.scalars(select(Location.system_id).where(Location.location_id.in_(seen))) if i}
    regions = {h.region_id for h in hubs_ if h.region_id}
    q = select(MapSystem).where(MapSystem.system_id.in_(ids) | MapSystem.region_id.in_(regions)) \
        if regions else select(MapSystem).where(MapSystem.system_id.in_(ids))
    return list(db.scalars(q)) if (ids or regions) else []


def read_drops(db: Session, job: BulkJob) -> int:
    """Give each contract its own drop-off when its title names one ("R3W", "AC2 to R3W"):
    among the systems in play (your hubs, the job's destination, where its goods are) the
    one it names, not counting the system the goods are in. Contracts you set by hand are
    left alone. Returns how many it set."""
    systems = known_systems(db)
    have = {m.system_id for m in systems}
    extra = {job.dest_system_id} | {c.start_location.system_id for c in job.live
                                    if c.start_location and c.start_location.system_id}
    extra = {i for i in extra if i and i not in have}
    if extra:
        systems += list(db.scalars(select(MapSystem).where(MapSystem.system_id.in_(extra))))
    n = 0
    for c in job.live:
        if c.drop_manual:
            continue
        here = c.start_location.system_id if c.start_location else None
        named = [m for m in systems_named(c.title or "", systems) if m.system_id != here]
        new = named[0].system_id if len(named) == 1 else None
        if new != c.drop_system_id:
            c.drop_system_id = new
            n += 1
    return n


QUOTE_DAYS = 7          # how long before its contracts a sender's quote still says where they want it

# Where a job's destination came from, for the job page.
DEST_YOU, DEST_TITLE, DEST_QUOTE, DEST_NEAREST = "set by you", "named in title", "from their quote", "nearest hub"


def quoted_destination(db: Session, job: BulkJob) -> MapSystem | None:
    """Where the sender asked a price to, for a job whose contracts don't say: the destination of
    their bulk quotes (site or Discord) for these pickups, asked in the week before the contracts
    and since their last job. Theirs: asked by the sender, or by anyone in the same customer
    record (a main quotes on the site, an alt in their approved alt corp sends the contract). An item exchange has no destination in game, so the quote is the
    only place they said it. None when they asked for none, or for several places."""
    from app.models import HaulDiscordUser, HaulPriceSnapshot, HaulWebCustomer
    from app.services.hauling_v2 import customers
    here = {(c.start_location.system_name or "").lower() for c in job.live if c.start_location}
    here.discard("")
    if not here or not job.issuer_id:
        return None
    since = job.first_issued_at - timedelta(days=QUOTE_DAYS)
    before = db.scalar(select(func.max(BulkJob.first_issued_at)).where(
        BulkJob.issuer_id == job.issuer_id, BulkJob.id != job.id, BulkJob.first_issued_at < job.first_issued_at))
    if before is not None and before > since:
        since = before                               # a quote before their last job was for that job
    # The sender's customer record: their own, or the one their corporation is in (an approved
    # alt corp covers every character in it; nobody has to be added to the record for this).
    sent = min(job.live, key=lambda c: c.date_issued)
    kind, entity_id, _name = customers.sender_of(sent)
    mine = customers.group_of(db, kind, entity_id,
                              sent.issuer_corp_id or (sent.customer.corporation_id if sent.customer else None))
    same: dict[int, bool] = {job.issuer_id: True}

    def theirs(character_id: int) -> bool:
        """Asked by the sender, or by someone in the same customer record (a main for its alt)."""
        if character_id not in same:
            corp = (db.scalar(select(HaulWebCustomer.corporation_id).where(HaulWebCustomer.character_id == character_id))
                    or db.scalar(select(HaulDiscordUser.corporation_id).where(HaulDiscordUser.character_id == character_id)))
            group = customers.group_of(db, "character", character_id, corp) if mine is not None else None
            same[character_id] = group is not None and group.id == mine.id
        return same[character_id]
    asked: set[str] = set()
    for q in db.scalars(select(HaulPriceSnapshot).where(
            HaulPriceSnapshot.source == "quote", HaulPriceSnapshot.kind == "bulk", HaulPriceSnapshot.character_id.is_not(None),
            HaulPriceSnapshot.dest.is_not(None), HaulPriceSnapshot.created_at >= since,
            HaulPriceSnapshot.created_at <= job.last_issued_at)):
        pickups = {p.strip().lower() for p in (q.pickup or "").split("+")}
        if here <= pickups and theirs(q.character_id):
            asked.add(q.dest.strip().lower())
    if len(asked) != 1:
        return None
    return db.scalar(select(MapSystem).where(func.lower(MapSystem.name) == asked.pop()))


def destination(db: Session, job: BulkJob) -> tuple[MapSystem | None, str]:
    """(where an untouched job goes, why): the system its notes name, else where the sender
    asked a quote to, else the nearest hub."""
    text = " ".join(filter(None, [job.title or "", job.notes or ""] + [c.title or "" for c in job.live]))
    # A system the notes name that isn't where the goods already are ("Bulk to R3W" for goods
    # in C-N), even if it isn't one of your hubs.
    here = {c.start_location.system_id for c in job.live if c.start_location and c.start_location.system_id}
    away = [m for m in systems_named(text, known_systems(db)) if m.system_id not in here]
    if len(away) == 1:
        return away[0], DEST_TITLE
    named = hub_in_text(text, hub_systems(db))
    if named:
        return named, DEST_TITLE
    quoted = quoted_destination(db, job)
    if quoted is not None and quoted.system_id not in here:
        return quoted, DEST_QUOTE
    return nearest_hub(db, job), DEST_NEAREST


def choose_destination(db: Session, job: BulkJob) -> None:
    if job.dest_override:
        return
    system, _why = destination(db, job)
    if system is not None:
        job.dest_system_id = system.system_id


def destination_why(db: Session, job: BulkJob) -> str:
    """How this job's destination was chosen."""
    if job.dest_override:
        return DEST_YOU
    system, why = destination(db, job)
    return why if system is not None and system.system_id == job.dest_system_id else ""


# ------------------------------------------------------------------ items and value

def _value_contract(db: Session, c: Contract, price: dict[int, float]) -> None:
    """Fix the goods' value once (Jita sell at the time). Blueprint copies have no market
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
                            is_bpc=r.get("raw_quantity") == -2 or bool(r.get("is_blueprint_copy")),
                            is_singleton=r.get("is_singleton")))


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


LIVE_DAYS = 30           # older item exchanges outside an open job can't change any more


def _live_exchanges(db: Session, corp_id: int) -> list[Contract]:
    """The corp's item exchanges that the bulk step can still change: those in an open job,
    those still outstanding or in progress, and anything from the last month (the inbox's
    window). Their items come in the same read. Everything older is settled: rereading the
    whole history every minute grew without end (and a requester removed later no longer
    takes finished jobs apart)."""
    from datetime import timedelta
    from sqlalchemy import or_
    from sqlalchemy.orm import selectinload
    open_jobs = select(BulkJob.id).where(BulkJob.status.in_(OPEN_JOB))
    return list(db.scalars(select(Contract).options(selectinload(Contract.items)).where(
        Contract.corporation_id == corp_id, Contract.type == "item_exchange",
        or_(Contract.job_id.in_(open_jobs), Contract.status.in_(("outstanding", "in_progress")),
            Contract.date_issued >= utcnow() - timedelta(days=LIVE_DAYS)))))


async def _top_up_volumes() -> None:
    """Item types in open jobs that have no volume yet (ESI didn't answer when their contract
    was read): asked for again, so their m³ count in the ledger. A few at a time."""
    from app.models import ContractItem
    from app.services.bulk_plan import VOLUMES_KEY, fill_unit_volumes
    from app.services.jump import _get_json
    with session_scope() as db:
        have = {int(k) for k, v in (_get_json(db, VOLUMES_KEY, {}) or {}).items() if v}
        ids = set(db.scalars(select(ContractItem.type_id).join(Contract, Contract.contract_id == ContractItem.contract_id)
                             .join(BulkJob, BulkJob.id == Contract.job_id)
                             .where(BulkJob.status.in_(("new", "accepted", "hauling", "delivered"))).distinct()))
    missing = ids - have
    if missing:
        try:
            await fill_unit_volumes(set(sorted(missing)[:50]))
        except Exception as e:  # noqa: BLE001 — volumes are a nicety; never stop the sync
            log.info("Volume top-up skipped: %s", e)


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
    await _top_up_volumes()

    with session_scope() as db:
        # Corp names for contracts issued on a corp's behalf (shown as "from <corp>").
        corp_ids = {c.issuer_corp_id for c in db.scalars(select(Contract).where(
            Contract.corporation_id == corp_id, Contract.issuer_corp_id.is_not(None)))
            if c.for_corporation}
        try:
            await resolver.resolve_names(db, corp_ids)
            db.commit()
        except Exception as e:  # noqa: BLE001 — names are cosmetic; never stop the sync
            db.rollback()
            log.info("Corp names unavailable: %s", e)
    with session_scope() as db:
        if unavailable:
            from app.services.jump import _set_json
            _set_json(db, NO_ITEMS_KEY, sorted(_no_items(db) | unavailable))
        for cid, rows in fetched.items():
            store_items(db, cid, rows)
        db.flush()
        from app.services import hauls
        migrate_requesters(db)                      # the old name list, onto customer records
        allowed = _allowed(db)
        every = _live_exchanges(db, corp_id)
        await _loan_categories(db, every)
        mark_loans(db, every)                       # a lent ship is not cargo
        reread = _loan_rereads(db, every)
        if not reread:
            _settle_taken(db, every)
        db.commit()
    if reread:
        await _reread_items(corp_id, token, reread)
    with session_scope() as db:
        from app.services import hauls
        allowed = _allowed(db)
        every = _live_exchanges(db, corp_id)
        if reread:
            await _loan_categories(db, every)
            mark_loans(db, every)
            _settle_taken(db, every)
        bulk = [c for c in every if hauls.wanted(c, corp_id, allowed)]
        _drop_non_hauls(db, [c for c in every if not hauls.wanted(c, corp_id, allowed)])
        price = prices.jita_sell(db, {it.type_id for c in bulk for it in c.items})
        for c in bulk:
            _value_contract(db, c, price)
        touched = hauls.group_new(db, bulk)
        hauls.ensure_codes(db)
        for job, _new in touched:
            if job.priced_at is None and all(c.value_isk is not None for c in job.contracts):
                job.priced_at = utcnow()
            choose_destination(db, job)
            read_drops(db, job)
            hauls.split_job(db, job)                 # freighter work out; two ways into two jobs
        for job in db.scalars(select(BulkJob).where(BulkJob.status.in_(OPEN_JOB))):
            update_status(job)
        for job, is_new in touched:
            _notify_job(db, job, is_new)
        queue_expiry_alerts(db)
        db.commit()

    await process_returns(corp_id, token)
    from app.services import own_couriers
    with session_scope() as db:                    # where your own couriers go, to match them to a job's legs
        for loc in own_couriers.unplaced_ends(db):
            try:
                await resolver.resolve_location(db, loc, token, source="own courier")
            except Exception as e:  # noqa: BLE001 — unknown place: not counted yet
                log.info("Courier drop-off %s unavailable: %s", loc, e)
            db.commit()
    check_arrivals()                               # goods arrived at a drop-off: those jobs are being hauled
    try:
        from app.services.jump import ISOTOPES
        await prices.ensure(set(ISOTOPES))         # fuel is priced at Jita buy
    except Exception as e:  # noqa: BLE001
        log.info("Isotope prices unavailable: %s", e)
    with session_scope() as db:                    # Hauling v2 Ledger: freeze what just finished
        try:
            from app.services.hauling_v2 import ledger
            if ledger.freeze(db):
                db.commit()
        except Exception as e:  # noqa: BLE001 — the Ledger must never stop the sync
            db.rollback()
            log.info("Ledger freeze skipped: %s", e)


def all_issued(db: Session) -> list[dict]:
    """Every contract you made to someone else that could be a return: the corp's (made on
    its behalf) and your characters' own (row["by"] = the character, whose login reads it)."""
    from app.services.jump import _get_json
    rows = list(_get_json(db, ISSUED_KEY, []) or [])
    seen = {r["contract_id"] for r in rows}
    rows += [r for r in _get_json(db, PERSONAL_KEY, []) or [] if r["contract_id"] not in seen]
    return rows


def remember_personal(db: Session, rows: list[dict]) -> None:
    """Your characters' own contracts to someone (not on the corp's behalf): a return made
    from a personal hangar counts like one made for the corp."""
    from app.services.jump import _set_json
    keep = ("contract_id", "type", "status", "assignee_id", "price", "title", "start_location_id",
            "date_issued", "date_completed", "date_expired", "acceptor_id", "issuer_id")
    _set_json(db, PERSONAL_KEY, [dict({k: r.get(k) for k in keep}, by=r["issuer_id"]) for r in rows
                                 if r.get("type") == "item_exchange" and r.get("assignee_id")
                                 and r.get("issuer_id") and not r.get("for_corporation")])


async def _return_items(db_rows: dict[int, dict], todo: list[int], corp_id: int | None,
                        token: str | None) -> dict[int, list[dict] | None]:
    """Items of each return: the corp's through the corp login, a character's through theirs."""
    got: dict[int, list[dict] | None] = {}
    tokens: dict[int, str | None] = {}
    for cid in todo[:ITEM_FETCH_PER_SYNC]:
        by = (db_rows.get(cid) or {}).get("by")
        try:
            if by:
                if by not in tokens:
                    with session_scope() as db:
                        try:
                            tokens[by] = await esi.access_token(db, by)
                            db.commit()
                        except (esi.EsiError, esi.NoValidToken):
                            tokens[by] = None
                if not tokens[by]:
                    continue
                got[cid] = await esi.get(f"/characters/{by}/contracts/{cid}/items/",
                                         token=tokens[by]) or []
            elif corp_id and token:
                got[cid] = await esi.get(f"/corporations/{corp_id}/contracts/{cid}/items",
                                         token=token) or []
        except esi.EsiError as e:
            log.info("Items for return contract %s unavailable: %s", cid, e)
            if getattr(e, "status", None) in (403, 404):
                got[cid] = None
    return got


def check_arrivals() -> int:
    """Open jobs whose goods show in a Hauling division at the drop-off, or were delivered there by
    your own couriers, move to hauling (see hauls.division_arrivals). Run after each contract sync."""
    from app.services import hauls
    ticked = 0
    with session_scope() as db:
        divisions = bool(hauls.hauling_divisions(db))
        for job in db.scalars(select(BulkJob).where(BulkJob.status == "hauling")) if divisions else ():
            # Marked hauling by another job's goods before anything in it was accepted: still new.
            if job.live and not job.pickups_done and not job.returns \
                    and not any(c.status in FINISHED_EX for c in job.live):
                job.status = "new"
        db.flush()
        for job in db.scalars(select(BulkJob).where(BulkJob.status.in_(("new", "accepted")))):
            ticked += hauls.division_arrivals(db, job)
        db.flush()
        hauls.settle(db)
        db.commit()
    return ticked


async def process_returns(corp_id: int | None, token: str | None) -> None:
    """Returns: contracts you made back to a requester. Linked to a job by its code in the
    description, by you, or (no code) to the requester's one open job; then checked item
    by item against what came in, and warned about at once when something is off."""
    from app.services import hauls
    with session_scope() as db:
        issued = all_issued(db)
    if not issued:
        return
    try:
        await _affiliations({r["assignee_id"] for r in issued})   # matching by requester's corp
    except Exception as e:  # noqa: BLE001 — affiliations only widen the match
        log.info("Affiliations unavailable: %s", e)
    with session_scope() as db:
        todo = hauls.sync_returns(db, issued)
        db.commit()
    got = await _return_items({r["contract_id"]: r for r in issued}, todo, corp_id, token)
    if got:
        type_ids = {r["type_id"] for rows in got.values() if rows for r in rows}
        if type_ids:
            try:
                await prices.ensure(type_ids)
                with session_scope() as db:
                    await resolver.resolve_names(db, type_ids)
                    db.commit()
            except Exception as e:  # noqa: BLE001 — unnamed items still show by number
                log.info("Return item names unavailable: %s", e)
    with session_scope() as db:
        for cid, rows in got.items():
            hauls.store_return_items(db, cid, rows)
        db.flush()
        hauls.prune_matches(db)
        for loc_id in set(hauls.locate_returns(db)):          # where each return was made
            if not token:
                break
            try:
                await resolver.resolve_location(db, loc_id, token, source="bulk-return")
            except Exception as e:  # noqa: BLE001 — unknown place: shown as such
                log.info("Return location %s unavailable: %s", loc_id, e)
        db.flush()
        hauls.locate_returns(db)
        for job in db.scalars(select(BulkJob).where(BulkJob.status.in_(OPEN_JOB + ("delivered",)))):
            if job.returns:
                warn_returns(db, job)
                hauls.tell_contracted_back(db, job)  # the customer: ready to accept
                hauls.close_out(db, job)
                hauls.auto_clear(db, job)          # delivered or contracted back: pickups ticked
        db.commit()


def warn_returns(db: Session, job: BulkJob) -> int:
    """DM at once when a return holds goods that were never part of the job (or more than
    came in), or was made away from the drop-off. Once per return contract."""
    from app.services import hauls
    from app.services.jump import _get_json, _set_json
    v = hauls.verify(db, job)
    if not ({"extra", "place"} & set(v["issues"])):
        return 0
    warned = set(_get_json(db, WARNED_KEY, []) or [])
    new = [p for p in v["places"] if p["loaded"] and p["contract_id"] not in warned
           and p["status"] not in hauls.RETURN_FAILED]
    if not new:
        return 0
    lines = [f"**Job:** {job.code} · {job.title or job.requester}"]
    if v["extra"]:
        lines.append("**Not in the job:** " + " · ".join(
            f"{ln['extra']:,}× {ln['name']}" for ln in v["extra"][:6])
            + (f" · +{len(v['extra']) - 6} more" if len(v["extra"]) > 6 else ""))
    if "place" in v["issues"]:
        from app.models import MapSystem
        bad = {p["system_id"] for p in v["places"] if p["located"] and not p["ok"] and p["units"]}
        names = [s.name for s in (db.get(MapSystem, i) for i in bad) if s]
        want = [s.name for s in (db.get(MapSystem, i) for i in hauls.drop_systems(job)) if s]
        lines.append(f"**Made in:** {', '.join(names) or '?'} · asked for {', '.join(want) or '?'}")
    if any(p["status"] == "outstanding" for p in new):
        lines.append("Cancel the return and contract it again before they accept it.")
    sent = enqueue(db, ref=f"bulkwarn:{job.id}:{max(p['contract_id'] for p in new)}",
                   kind="return_mismatch", title="⚠️ Return doesn't match the job",
                   body="\n".join(lines), url=f"{get_settings().base_url}/contracts/bulk/{job.id}",
                   subject_id=job.issuer_id,
                   type_id=v["extra"][0]["type_id"] if v["extra"] else None)
    _set_json(db, WARNED_KEY, sorted(warned | {p["contract_id"] for p in new})[-2000:])
    return int(sent)


# ------------------------------------------------------------------ ships lent to you

SHIP_CATEGORY = 6
ITEMS_IN_DM = 4                  # a bulk DM lists the items when there are this many kinds or fewer


FIT_CATEGORIES = {7, 8, 18, 32, 87}   # modules, charges, drones, subsystems, fighters


def _category(db: Session, type_id: int) -> int | None:
    from app.models import TypeInfo
    from app.models.manufacturing import SdeType
    return db.scalar(select(SdeType.category_id).where(SdeType.type_id == type_id)) \
        or db.scalar(select(TypeInfo.category_id).where(TypeInfo.type_id == type_id))


JUDGED_KEY = "bulk:loan_judged"       # taken-in contracts the loan check has looked at (once each)


def _judged(db: Session) -> set[int]:
    from app.services.jump import _get_json
    return set(_get_json(db, JUDGED_KEY, []) or [])


def _loan_open(c: Contract, judged: set[int]) -> bool:
    """May the loan check still look at this contract? Unmarked ones, always. One you took in
    (Take in, or Trust on its sender) was marked before its items had ever been read, so it is
    looked at once when they arrive; after that your mark stands."""
    return c.haul_mark is None or (c.haul_mark == "haul" and c.contract_id not in judged)


def _settle_taken(db: Session, contracts: list[Contract]) -> None:
    """Remember the taken-in contracts whose items the loan check has now seen."""
    from app.services.jump import _set_json
    judged = _judged(db)
    seen = {c.contract_id for c in contracts if c.haul_mark == "haul" and c.items} - judged
    if seen:
        _set_json(db, JUDGED_KEY, sorted(judged | seen)[-4000:])


async def _loan_categories(db: Session, contracts: list[Contract]) -> None:
    """Categories for the items of free item exchanges holding something assembled (maybe a
    lent ship and its fitting), when CCP's static data here doesn't know them."""
    judged = _judged(db)
    ids = {i.type_id for c in contracts if _loan_open(c, judged) and (c.price_isk or 0) <= 0
           and any(i.is_singleton for i in c.items) for i in c.items}
    unknown = {t for t in ids if _category(db, t) is None}
    if not unknown:
        return
    try:
        from app.services import type_info
        await type_info.resolve_types(db, unknown)
    except Exception as e:  # noqa: BLE001 — unknown stays cargo
        log.info("Item categories unavailable: %s", e)


REREAD_KEY = "bulk:items_reread"      # contracts whose items were read again (once is enough)


def _loan_rereads(db: Session, contracts: list[Contract]) -> list[int]:
    """Free item exchanges holding a ship whose items were read before 'assembled' was kept:
    without it a lent ship can't be told from cargo, so they're read once more."""
    from app.services.jump import _get_json
    done = set(_get_json(db, REREAD_KEY, []) or [])
    judged = _judged(db)
    out = []
    for c in contracts:
        if not _loan_open(c, judged) or (c.price_isk or 0) > 0 or c.contract_id in done:
            continue
        if any(i.is_singleton is None and _category(db, i.type_id) == SHIP_CATEGORY for i in c.items):
            out.append(c.contract_id)
    return out[:ITEM_FETCH_PER_SYNC]


async def _reread_items(corp_id: int, token: str, ids: list[int]) -> None:
    from app.services.jump import _get_json, _set_json
    got: dict[int, list[dict]] = {}
    for cid in ids:
        try:
            got[cid] = await esi.get(f"/corporations/{corp_id}/contracts/{cid}/items", token=token) or []
        except esi.EsiError as e:
            log.info("Items for contract %s unavailable again: %s", cid, e)
            got[cid] = []
    with session_scope() as db:
        for cid, rows in got.items():
            for r in rows:
                it = db.get(ContractItem, r["record_id"])
                if it is not None and it.is_singleton is None and r.get("is_singleton") is not None:
                    it.is_singleton = bool(r["is_singleton"])
        _set_json(db, REREAD_KEY, sorted(set(_get_json(db, REREAD_KEY, []) or []) | set(got))[-2000:])
        db.commit()


def _packaged_m3(db: Session, type_id: int, cache: dict[int, float]) -> float | None:
    """Packaged m³ of one unit: what ESI told us for the item ledger, else CCP's static data."""
    from app.models.manufacturing import SdeType
    v = cache.get(type_id)
    if not v:
        v = db.scalar(select(SdeType.packaged_volume).where(SdeType.type_id == type_id))
    return float(v) if v else None


def _assembled_by_volume(db: Session, c: Contract, got: list) -> bool:
    """ESI's "assembled" flag on a contract's items can't be trusted: it says no for a fitted,
    flown freighter. The contract's volume can. An assembled hull counts at its full size (an
    Obelisk is 17,550,000 m³ against 1,300,000 packaged) and its fitted modules add nothing,
    so a contract far bigger than its items packaged holds an assembled ship."""
    from app.services.bulk_plan import VOLUMES_KEY
    from app.services.jump import _get_json
    if not c.volume_m3 or not got:
        return False
    cache = {int(k): v for k, v in (_get_json(db, VOLUMES_KEY, {}) or {}).items()}
    packed = 0.0
    for i in got:
        v = _packaged_m3(db, i.type_id, cache)
        if v is None:
            return False                        # can't tell: stays cargo
        packed += v * i.quantity
    return packed > 0 and c.volume_m3 > packed * 1.5


def is_ship_loan(db: Session, c: Contract) -> bool:
    """A 0-ISK item exchange of assembled ships, fitted or not: someone lending you a hull (a
    freighter for a job, say, with its cargo expanders). Not cargo to haul: an assembled ship
    can't ride in a hold. ESI lists a fitted ship's modules (and its charges and drones) as
    items of their own, so those may come along; anything else makes it cargo."""
    if c.type != "item_exchange" or (c.price_isk or 0) > 0:
        return False
    got = [i for i in c.items if i.is_included]
    cat = {i.type_id: _category(db, i.type_id) for i in got}
    fit = [i for i in got if cat[i.type_id] in FIT_CATEGORIES]
    hulls = [i for i in got if cat[i.type_id] == SHIP_CATEGORY]
    if not hulls or not all(i in hulls or i in fit for i in got):
        return False
    # Assembled by ESI's flag, or (read before that was kept) a single hull with its fitting
    # alongside, or by the contract's volume.
    if all(i.is_singleton or (i.is_singleton is None and i.quantity == 1 and fit) for i in hulls):
        return True
    return _assembled_by_volume(db, c, got)


def item_lines(db: Session, contracts: list[Contract], limit: int = ITEMS_IN_DM) -> list[str]:
    """'2 × Charon' lines for a DM, or [] when there are more kinds than `limit`."""
    from app.services.assets import type_names
    qty: dict[int, int] = {}
    for c in contracts:
        for i in c.items:
            if i.is_included:
                qty[i.type_id] = qty.get(i.type_id, 0) + i.quantity
    if not qty or len(qty) > limit:
        return []
    names = type_names(db, set(qty))
    return [f"{q:,} × {names.get(t, f'Type {t}')}" for t, q in sorted(qty.items(), key=lambda kv: -kv[1])]


def main_type_of(db: Session, contracts: list[Contract]) -> int | None:
    """The item a job's DM picture shows (a ship if any, else the most valuable line)."""
    from app.services import dm_art
    return dm_art.main_type(db, [i for c in contracts for i in c.items])


def mark_loans(db: Session, contracts: list[Contract]) -> list[Contract]:
    """Take ship loans out of the bulk flow: no job, no inbox, no DM, no hauled value or m³.
    Returns the contracts newly marked."""
    from app.services.hauls import _tidy
    marked, jobs, flipped = [], set(), set()
    judged = _judged(db)
    for c in contracts:
        if not _loan_open(c, judged) or not c.items or not is_ship_loan(db, c):
            continue
        if c.haul_mark == "haul":
            flipped.add(c.contract_id)
        c.haul_mark = "loan"
        if c.job_id:
            jobs.add(c.job_id)
            c.job_id = None
        marked.append(c)
    if flipped:                                 # looked at once: take it in again and your mark stands
        from app.services.jump import _set_json
        _set_json(db, JUDGED_KEY, sorted(judged | flipped)[-4000:])
    if jobs:
        _tidy(db, jobs)
    return marked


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
            "assignee_id", "price", "title", "start_location_id", "date_issued", "date_completed",
            "date_expired", "acceptor_id", "issuer_id")
    ours = [{k: r.get(k) for k in keep} for r in rows
            if r.get("type") in ("item_exchange", "courier")
            and r.get("issuer_corporation_id") == corp_id and r.get("for_corporation")
            and r.get("assignee_id")]
    _set_json(db, ISSUED_KEY, ours)
    from app.models import Character
    from app.services import own_couriers
    own_couriers.remember(db, rows, corp_id, set(db.scalars(select(Character.character_id))))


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


def _notify_done(db: Session, job: BulkJob, price: float | None) -> None:
    cust = db.get(Customer, job.issuer_id)
    if cust and cust.silenced:
        return
    who = cust.name if cust and cust.name else str(job.issuer_id)
    enqueue(db, ref=f"bulkdone:{job.id}", kind="status_accepted",
            title="💰 Paid: return contract accepted",
            body=(f"# +{fmt_isk(price)} ISK\n" if price else "") + f"**{who}** accepted the return contract.",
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
    units = sum(i.quantity for c in job.live for i in c.items if i.is_included)
    stuff = f", {units:,} items" if units else ""
    return (f"{who}: {n} contract{'s' if n != 1 else ''}{stuff}, {fmt_m3(job.m3)}, "
            f"{len(ps)} pickup system{'s' if len(ps) != 1 else ''}{value} · {pay}")


def _notify_job(db: Session, job: BulkJob, is_new: bool) -> None:
    """New bulk job: one short DM (m³ and the price, or that it's to be quoted). No pickup
    list: that's for the Command Center."""
    cust = db.get(Customer, job.issuer_id)
    if cust and cust.silenced:
        return
    # Only live work: a job with contracts still to accept, issued in the last day (never
    # a flood of old jobs when the app first reads the corp's history).
    if not is_new or not job.waiting or job.last_issued_at < utcnow() - timedelta(days=1):
        return
    who = cust.name if cust and cust.name else str(job.issuer_id)
    n = len(job.live)
    price = job.agreed_reward_isk or (job.upfront_isk if job.price_mode == "upfront" else None)
    lines = [f"**From:** {who}", f"**Volume:** {fmt_m3(job.m3)} in {n} contract{'s' if n != 1 else ''}"]
    lines.append(f"**Price:** {fmt_isk(price)} ISK" if price else "**Price:** to be quoted")
    if job.value_isk:
        lines.append(f"**Goods worth:** {fmt_isk(job.value_isk)} ISK")
    items = item_lines(db, job.live)                 # a few kinds: say what they are
    if items:
        lines.append("**Items:** " + " · ".join(items))
    soon = min((c.date_expired for c in job.waiting if c.date_expired), default=None)
    if soon:
        lines.append(f"**First expiry:** {fmt_delta(soon)}")
    enqueue(db, ref=f"bulkjob:{job.id}", kind="new_contract", title="📦 New bulk job",
            body="\n".join(lines), url=f"{get_settings().base_url}/hauling-v2",
            line=f"{who}: bulk, {fmt_m3(job.m3)}" + (f", {fmt_isk(price)} ISK" if price else ""),
            subject_id=job.issuer_id, type_id=main_type_of(db, job.live))


def queue_expiry_alerts(db: Session) -> None:
    """Unaccepted bulk contracts to the corp, and your return contracts the requester hasn't
    accepted, expiring within the warning window: one heads-up each (kind "expiring")."""
    from app.services.jump import _get_json
    from app.services.prefs import expiry_hours
    horizon = utcnow() + timedelta(hours=expiry_hours(db))
    now = utcnow()
    for job in db.scalars(select(BulkJob).where(BulkJob.status.in_(("new", "accepted")))):
        cust = db.get(Customer, job.issuer_id)
        if cust and cust.silenced:
            continue
        soon = [c for c in job.waiting if c.date_expired and now < c.date_expired <= horizon]
        if not soon:
            continue
        first = min(c.date_expired for c in soon)
        enqueue(db, ref=f"bulkexp:{job.id}:{first:%Y%m%d}", kind="expiring",
                title="⏳ Bulk contracts expiring unaccepted",
                body=f"{job_line(db, job)}\n**{len(soon)}** not accepted yet; the first expires {fmt_delta(first)}.",
                url=f"{get_settings().base_url}/hauling-v2", line=f"bulk job · {len(soon)} expiring",
                subject_id=job.issuer_id)
    issued = {r["contract_id"]: r for r in _get_json(db, ISSUED_KEY, []) or []}
    for ret in db.scalars(select(BulkReturn).where(BulkReturn.status == "outstanding")):
        r = issued.get(ret.contract_id)
        exp = _dt(r.get("date_expired")) if r else None
        if not exp or not (now < exp <= horizon):
            continue
        job = db.get(BulkJob, ret.job_id)
        who = job.requester if job else str(ret.assignee_id)
        enqueue(db, ref=f"retexp:{ret.contract_id}", kind="expiring",
                title="⏳ Your return contract expires unaccepted",
                body=f"**To:** {who}\n**Expires:** {fmt_delta(exp)}" + (f"\n**Price:** {fmt_isk(ret.price_isk)} ISK" if ret.price_isk else ""),
                url=f"{get_settings().base_url}/hauling-v2", line=f"return to {who} · expires {fmt_delta(exp)}")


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
