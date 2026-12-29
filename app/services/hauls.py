"""Hauls: bulk job intake and the item ledger (phase 1 of the redesign).

- Intake: 0-ISK item exchanges to the corp from an allowed requester are grouped into a
  job when each arrives within GAP of the previous one from the same requester (their
  corp when issued on its behalf). Paid or odd item exchanges wait in the inbox until
  you take them in. Every grouping can be changed by hand: move, split, merge, not a haul.
- Ledger: what a job holds is counted per item type, never per contract.
- Pickups: one row per pickup structure; you tick it cleared, corp assets confirm it.

- Returns: a contract the corp issues back to the requester is linked to a job only by
  the job code in its description (like 7QK3-WX4P, or CM-XXXX on older jobs, anywhere in the text) or by you. Contracts
  to the requester without a code are suggested, never linked on their own.
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import (Asset, BulkJob, BulkPickup, BulkReturn, BulkReturnItem, BulkReturnShare, Contract,
                        EntityName, MapSystem)
from app.models.couriers import FINISHED_EX, is_withdrawn

GAP = timedelta(minutes=20)
OPEN = ("new", "accepted", "hauling")
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"     # no 0/O, 1/I/L
INBOX_DAYS = 30
# Accepted in game: dealt with there. With no "take in" it counts as a purchase, so it leaves the inbox.
ACCEPTED = {"finished", "finished_issuer", "finished_contractor"}


# ------------------------------------------------------------------ intake

def requester_key(c: Contract) -> tuple[str, int]:
    """Who a bulk contract is from: their corp when issued on the corp's behalf (one
    corp's members contracting together are one job), else the character."""
    if c.for_corporation and c.issuer_corp_id:
        return ("corp", c.issuer_corp_id)
    return ("char", c.issuer_id)


def job_key(job: BulkJob) -> tuple[str, int] | None:
    return requester_key(job.contracts[0]) if job.contracts else None


def wanted(c: Contract, corp_id: int | None, allowed: set[str]) -> bool:
    """Is this contract part of bulk work? Your marks win; otherwise the automatic rule
    (0-ISK item exchange to the corp from an allowed requester)."""
    from app.services.bulk import is_haul
    if c.haul_mark in ("not_haul", "loan"):
        return False
    if c.haul_mark == "haul":
        return c.type == "item_exchange"
    return is_haul(c, corp_id, allowed)


def _half() -> str:
    """Four characters with at least one digit, so a code never reads like a word."""
    while True:
        h = "".join(secrets.choice(CODE_ALPHABET) for _ in range(4))
        if any(ch.isdigit() for ch in h):
            return h


def new_code(db: Session) -> str:
    while True:
        code = "-".join(_half() for _ in range(2))      # e.g. 7QK3-WX4P
        if code.startswith("CM"):                       # never mistaken for an old CM-XXXX code
            continue
        if db.scalar(select(BulkJob.id).where(BulkJob.code == code)) is None:
            return code


def _new_job(db: Session, c: Contract) -> BulkJob:
    job = BulkJob(issuer_id=c.issuer_id, corporation_id=c.corporation_id,
                  first_issued_at=c.date_issued, last_issued_at=c.date_issued,
                  status="new", created_at=utcnow(), code=new_code(db))
    db.add(job)
    db.flush()
    return job


def _span(job: BulkJob) -> None:
    dates = [c.date_issued for c in job.contracts]
    if dates:
        job.first_issued_at, job.last_issued_at = min(dates), max(dates)


def group_new(db: Session, contracts: list[Contract]) -> list[tuple[BulkJob, bool]]:
    """Put each wanted contract that has no job into one: an open job from the same
    requester with a contract within GAP of it (sliding), else a new job.
    Returns [(job, is_new)] for every job that got contracts."""
    touched: dict[int, tuple[BulkJob, bool]] = {}
    for c in sorted(contracts, key=lambda c: c.date_issued):
        if c.job_id:
            continue
        key = requester_key(c)
        candidates = db.scalars(select(BulkJob).where(
            BulkJob.corporation_id == c.corporation_id, BulkJob.status.in_(OPEN),
            BulkJob.first_issued_at <= c.date_issued + GAP,
            BulkJob.last_issued_at >= c.date_issued - GAP)).all()
        job = next((j for j in candidates if job_key(j) == key
                    and any(abs(x.date_issued - c.date_issued) <= GAP for x in j.contracts)), None)
        new = job is None
        if new:
            job = _new_job(db, c)
        c.job_id = job.id
        db.flush()
        db.refresh(job)
        _span(job)
        prev = touched.get(job.id)
        touched[job.id] = (job, new or (prev[1] if prev else False))
    return list(touched.values())


def ensure_codes(db: Session) -> None:
    for job in db.scalars(select(BulkJob).where(BulkJob.code.is_(None))):
        job.code = new_code(db)


def _tidy(db: Session, job_ids: set[int]) -> None:
    """After contracts moved: refresh spans and statuses, delete jobs left empty."""
    from app.services.bulk import update_status
    db.flush()
    for jid in job_ids:
        job = db.get(BulkJob, jid)
        if job is None:
            continue
        db.refresh(job)
        if not job.contracts:
            db.delete(job)
            continue
        _span(job)
        update_status(job)
    db.flush()


def move_contract(db: Session, c: Contract, job: BulkJob | None) -> BulkJob:
    """Move a contract into `job`, or into a new job of its own (split it off)."""
    old = c.job_id
    if job is None:
        c.job_id = None
        db.flush()
        job = _new_job(db, c)
    c.job_id = job.id
    _tidy(db, {old, job.id} - {None})
    read_titles(db, job)
    return job


def read_titles(db: Session, job: BulkJob, *, split: bool = False) -> None:
    """Where the job goes and where each pickup's goods go, read from the contract titles
    ("Bulk to C-N", "Bulk to R3W"). Contracts you set by hand are left alone. With `split`
    (a sync, the job opening: never halfway through moving contracts in), freighter work
    is split from jump work."""
    from app.services import bulk
    db.flush()
    db.refresh(job)
    bulk.choose_destination(db, job)
    bulk.read_drops(db, job)
    if split:
        split_job(db, job)                # freighter work out; a two-way job into its two directions


def split_local(db: Session, job: BulkJob) -> BulkJob | None:
    """A job that mixes freighter work (a pickup in its own drop-off's system) with jump work
    is two jobs: they're flown differently and priced differently. Contracts grouped by time
    can't know that (their drop-offs are read later, from the titles), so the in-system ones
    move to a job of their own, with their pickup ticks; the jump part keeps the job and its
    code. Returns the new job, if one was made."""
    if not job.dest_system_id or job.status not in OPEN:
        return None
    local, jump = [], []
    for c in job.live:
        here = c.start_location.system_id if c.start_location else None
        (local if here and here == (c.drop_system_id or job.dest_system_id) else jump).append(c)
    if not local or not jump:
        return None
    return _move_out(db, job, local, job.dest_system_id, fixed=False)


def _move_out(db: Session, job: BulkJob, cs: list[Contract], dest_system_id: int, *, fixed: bool) -> BulkJob:
    """These contracts of `job` into a new job (with their pickup ticks), going to `dest_system_id`."""
    new = _new_job(db, min(cs, key=lambda c: c.date_issued))
    new.dest_system_id, new.dest_override, new.discount = dest_system_id, fixed, job.discount or 0.0
    sites = {c.start_location_id for c in cs}
    for c in cs:
        c.job_id = new.id
    for p in list(job.pickups_done):
        if p.location_id in sites and not any(c.start_location_id == p.location_id for c in job.live if c not in cs):
            db.add(BulkPickup(job_id=new.id, location_id=p.location_id, cleared_at=p.cleared_at))
            job.pickups_done.remove(p)
    db.flush()
    for j in (job, new):
        db.refresh(j)
        _span(j)
    from app.services.bulk import update_status
    update_status(job)
    update_status(new)
    db.flush()
    return new


def split_two_way(db: Session, job: BulkJob) -> BulkJob | None:
    """Goods running both ways between two systems (C-N4OD → AC2E-3 and AC2E-3 → C-N4OD) are
    two jobs, one per direction: each has its own return contract where it lands, and ticked
    together on the Board they get the pair quote (a discount on the smaller direction, one
    link for the customer). The bigger direction keeps the job and its code. Returns the new
    job, if one was made."""
    if not job.dest_system_id or job.status not in OPEN:
        return None
    by_drop: dict[int, list[Contract]] = {}
    for c in job.live:
        by_drop.setdefault(c.drop_system_id or job.dest_system_id, []).append(c)
    if len(by_drop) != 2:
        return None
    (a, to_a), (b, to_b) = by_drop.items()
    picks = lambda cs: {c.start_location.system_id if c.start_location else None for c in cs}   # noqa: E731
    if picks(to_a) != {b} or picks(to_b) != {a}:
        return None
    m3 = lambda cs: sum(c.volume_m3 or 0.0 for c in cs)                                       # noqa: E731
    (big, big_cs), (small, small_cs) = sorted(((a, to_a), (b, to_b)), key=lambda kv: -m3(kv[1]))
    job.dest_system_id, job.dest_override = big, True
    return _move_out(db, job, small_cs, small, fixed=True)


def split_job(db: Session, job: BulkJob) -> int:
    """Freighter work out of a jump job, then a two-way job into its two directions."""
    return (split_local(db, job) is not None) + (split_two_way(db, job) is not None)


def partner(db: Session, job: BulkJob) -> BulkJob | None:
    """The open job from the same requester running the other way (picked up where this one
    lands, landing where this one is picked up): the two to plan, and quote, as a pair."""
    if not job.dest_system_id or job.status not in OPEN:
        return None
    mine = {c.start_location.system_id for c in job.live if c.start_location}
    key = job_key(job)
    for other in db.scalars(select(BulkJob).where(BulkJob.status.in_(OPEN), BulkJob.id != job.id,
                                                  BulkJob.dest_system_id.in_(mine))):
        theirs = {c.start_location.system_id for c in other.live if c.start_location}
        if theirs == {job.dest_system_id} and job_key(other) == key:
            return other
    return None


def merge_jobs(db: Session, src: BulkJob, dest: BulkJob) -> None:
    for c in list(src.contracts):
        c.job_id = dest.id
    if src.notes:
        dest.notes = "\n".join(x for x in (dest.notes, src.notes) if x)
    db.flush()
    _tidy(db, {src.id, dest.id})


def mark_not_haul(db: Session, c: Contract) -> None:
    old = c.job_id
    c.haul_mark, c.job_id = "not_haul", None
    _tidy(db, {old} - {None})


def take_in(db: Session, c: Contract, job: BulkJob | None) -> BulkJob:
    """From the inbox: this item exchange is bulk work. Into `job`, or a new job."""
    c.haul_mark = "haul"
    return move_contract(db, c, job)


def regroup(db: Session, corp_id: int | None, allowed: set[str]) -> int:
    """Rebuild the open, unpaid jobs from their contracts with the current rules (keeps
    job codes where a rebuilt job starts from the same first contract). Returns the
    number of jobs afterwards."""
    jobs = db.scalars(select(BulkJob).where(BulkJob.status.in_(OPEN),
                                            BulkJob.paid_at.is_(None))).all()
    keep_code = {}
    loose: list[Contract] = []
    for job in jobs:
        cs = sorted(job.contracts, key=lambda c: c.date_issued)
        if cs:
            keep_code[cs[0].contract_id] = (job.code, job.dest_system_id, job.dest_override,
                                            job.price_type, job.agreed_reward_isk, job.discount, job.notes, job.route)
        for c in cs:
            c.job_id = None
            loose.append(c)
        db.flush()
        db.delete(job)
    db.flush()
    loose = [c for c in loose if wanted(c, corp_id, allowed)]
    rebuilt = group_new(db, loose)
    for job, _new in rebuilt:
        first = min(job.contracts, key=lambda c: c.date_issued)
        old = keep_code.get(first.contract_id)
        if old:
            (job.code, job.dest_system_id, job.dest_override, job.price_type,
             job.agreed_reward_isk, job.discount, job.notes, job.route) = old
    from app.services.bulk import read_drops, update_status
    split = 0
    for job, _new in rebuilt:
        update_status(job)
        read_drops(db, job)
        split += split_job(db, job)                   # freighter work out; two ways into two jobs
    db.flush()
    return len(rebuilt) + split


def inbox(db: Session, corp_id: int | None, allowed: set[str]) -> list[Contract]:
    """Item exchanges to the corp that aren't in a job and weren't dismissed: paid ones,
    and ones from requesters not on the allowed list. Last INBOX_DAYS days. A contract that
    has been accepted in game is not waiting for anything: it drops out (a purchase)."""
    since = utcnow() - timedelta(days=INBOX_DAYS)
    rows = db.scalars(select(Contract).where(
        Contract.type == "item_exchange", Contract.job_id.is_(None),
        Contract.haul_mark.is_(None), Contract.date_issued >= since,
        Contract.status.not_in(ACCEPTED),
    ).order_by(Contract.date_issued.desc())).unique().all()
    return [c for c in rows if not (corp_id and c.issuer_corp_id == corp_id)
            and not is_withdrawn(c) and not wanted(c, corp_id, allowed)]


# ------------------------------------------------------------------ ledger & pickups

def _names(db: Session, ids: set[int]) -> dict[int, str]:
    from app.services.assets import type_names
    got = type_names(db, ids) if ids else {}
    missing = [t for t in ids if not got.get(t) or got[t].startswith("Type ")]
    if missing:                                      # never contracted yet (a reprocessing job's minerals)
        from app.models.manufacturing import SdeType
        got.update(dict(db.execute(select(SdeType.type_id, SdeType.name).where(SdeType.type_id.in_(missing))).all()))
    return got


# ------------------------------------------------------------------ a route set by hand
#
# Any job can be given its route by hand: a hub and the stops, with the m³ for each, in place
# of what its contracts say (they came in wrong, or the customer couldn't work the quote out).
# It is priced and planned as those stops coming in to the hub.
#
# When the hub is where all the job's contracts are, the goods go OUT from it to the stops: a
# customer with everything at one place, for delivery to many stations, can only contract it
# where it is. That prices the same, is flown the other way round (the same jumps and loads),
# and a return made at any stop is in the right place.

def _route(job: BulkJob) -> dict:
    import json
    try:
        got = json.loads(job.route or "{}")
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def route_stops(job: BulkJob) -> list[dict]:
    """[{"s": system id, "m3", "done"}] as you set them; [] for a job read from its contracts."""
    return [{"s": int(r["s"]), "m3": float(r["m3"]), "done": bool(r.get("done"))} for r in _route(job).get("stops") or []
            if isinstance(r, dict) and r.get("s") and (r.get("m3") or 0) > 0]


def contract_systems(job: BulkJob) -> set[int]:
    return {c.start_location.system_id for c in job.live if c.start_location and c.start_location.system_id}


def route_hub(job: BulkJob) -> int | None:
    """The hub a new route starts with: where the job's contracts are when that is one system
    (the goods go out from it), else the job's drop-off."""
    systems = contract_systems(job)
    return next(iter(systems)) if len(systems) == 1 else job.dest_system_id


def job_route(job: BulkJob) -> tuple[int, list[dict], bool] | None:
    """(hub system id, stops, the goods go out from the hub) when a route is set, else None."""
    stops = route_stops(job)
    hub = _route(job).get("hub") if stops else None
    return (int(hub), stops, contract_systems(job) == {int(hub)}) if hub else None


def set_route(job: BulkJob, hub: int | None, stops: list[tuple[int, float]]) -> None:
    """Save the route (a system named twice is one stop). Stops already ticked stay ticked.
    No stops: read from its contracts again."""
    import json
    was = {r["s"]: r["done"] for r in route_stops(job)}
    m3: dict[int, float] = {}
    for sid, amount in stops:
        m3[sid] = m3.get(sid, 0.0) + amount
    job.route = json.dumps({"hub": hub, "stops": [{"s": sid, "m3": v, "done": was.get(sid, False)}
                                                  for sid, v in m3.items()]}) if m3 and hub else None


def tick_route(job: BulkJob, system_id: int | None, on: bool) -> None:
    """Tick a stop as done or not; system_id None: every stop."""
    import json
    got, rows = _route(job), route_stops(job)
    if not rows:
        return
    for r in rows:
        if system_id is None or r["s"] == system_id:
            r["done"] = on
    job.route = json.dumps({"hub": got.get("hub"), "stops": rows})
    if on and job.status in ("new", "accepted"):
        job.status = "hauling"


def route_view(db: Session, job: BulkJob) -> dict:
    """The job page's Route panel: the hub and stops you set and how they add up to the job.
    Not set: the hub it would start with and the job's own pickups, ready to edit."""
    by_hand = job_route(job)
    hub = by_hand[0] if by_hand else route_hub(job)
    stops = by_hand[1] if by_hand else []
    own: dict[int, float] = {}                 # as the contracts have it
    for c in job.live:
        if c.start_location and c.start_location.system_id:
            own[c.start_location.system_id] = own.get(c.start_location.system_id, 0.0) + (c.volume_m3 or 0.0)
    names = dict(db.execute(select(MapSystem.system_id, MapSystem.name)
                            .where(MapSystem.system_id.in_({hub or 0} | {r["s"] for r in stops} | set(own)))).all())
    rows = [{"id": r["s"], "name": names.get(r["s"], str(r["s"])), "m3": r["m3"], "done": r["done"]} for r in stops]
    total = sum(r["m3"] for r in rows)
    lines = rows or [{"name": names.get(sid, str(sid)), "m3": m3} for sid, m3 in own.items() if sid != hub and m3 > 0]
    return {"hub": names.get(hub, "") if hub else "", "out": bool(by_hand and by_hand[2]), "stops": rows, "m3": total,
            "gap": (job.m3 or 0.0) - total if rows else 0.0,
            "text": "\n".join(f"{r['name']} {r['m3']:,.0f}" for r in lines)}


def cleared(job: BulkJob) -> set[int]:
    return {p.location_id for p in job.pickups_done}


def legs(db: Session, job: BulkJob) -> list[dict]:
    """Per delivery: what was asked to go from the pickup station(s) to a drop-off system
    (items and quantities, from the accepted contracts), what has reached it, and what is
    contracted back there. One entry per drop-off system.
      at_dest   = items in a return contract made in that system, plus customer goods there:
                  in a corp division named Hauling or the corp's deliveries (they count at
                  once, since nothing but customer goods lives there), never at one of the
                  job's pickup stations (not moved yet, even in the drop-off's own system).
                  With no Hauling division: any corp hangar, only for goods whose pickup
                  you've ticked loaded, so stock that was already there doesn't pass.
                  What your own couriers delivered there counts too (own_couriers), wherever it
                  was unpacked.
      returned  = items in a return contract made in that system
    Quantities are capped at what was asked and matched by item type."""
    from app.services import own_couriers
    done, flown = cleared(job), own_couriers.delivered(db, job)
    ask: dict[int, dict[int, dict]] = {}
    where: dict[int, dict] = {}
    for c in job.live:
        drop = c.drop_system_id or job.dest_system_id
        if not drop:
            continue
        info = where.setdefault(drop, {"froms": [], "pickups": set(), "done": set()})
        loc = c.start_location
        name = (loc.system_name if loc else None) or "?"
        if name not in info["froms"]:
            info["froms"].append(name)
        info["pickups"].add(c.start_location_id)
        if c.start_location_id in done:
            info["done"].add(c.start_location_id)
        for it in c.items:
            if not it.is_included:
                continue
            row = ask.setdefault(drop, {}).setdefault(it.type_id, {
                "type_id": it.type_id, "received": 0, "awaiting": 0, "loaded": 0, "flown": 0,
                "unit_m3": it.unit_m3 or 0})
            row["unit_m3"] = row["unit_m3"] or (it.unit_m3 or 0)
            if c.status in FINISHED_EX:
                row["received"] += it.quantity
                row["flown"] += round(it.quantity * flown.get(c.contract_id, 0))
                if c.start_location_id in done:
                    row["loaded"] += it.quantity
            else:
                row["awaiting"] += it.quantity
    if not ask:
        return []
    ret_at: dict[tuple[int, int], int] = {}
    for ret in job.returns:
        if ret.status in RETURN_FAILED or not ret.system_id:
            continue
        for it in ret.items:
            k = (ret.system_id, it.type_id)
            ret_at[k] = ret_at.get(k, 0) + it.quantity
    types = {t for rows in ask.values() for t in rows}
    pickup_sites = {c.start_location_id for c in job.live if c.start_location_id}
    # Customer goods live in a Hauling division or the corp's deliveries, never at a pickup
    # station (not moved yet) and, once a Hauling division exists, never your own hangars.
    div_at = hauling_division_stock(db, set(ask), types, not_at=pickup_sites)
    asset_at: dict[tuple[int, int], int] = {}
    from app.models import Location
    if not hauling_divisions(db):                    # no Hauling division: any corp hangar, as before
        for sysid, tid, qty in db.execute(
                select(Location.system_id, Asset.type_id, func.sum(Asset.quantity))
                .join(Location, Location.location_id == Asset.site_id)
                .where(Asset.owner_type == "corporation", Asset.owner_id == job.corporation_id,
                       Location.system_id.in_(set(ask)), Asset.type_id.in_(types),
                       Asset.site_id.not_in(pickup_sites or {0}))
                .group_by(Location.system_id, Asset.type_id)):
            asset_at[(sysid, tid)] = int(qty or 0)
    from app.models import MapSystem
    names = _names(db, types)
    sysnames = dict(db.execute(select(MapSystem.system_id, MapSystem.name)
                               .where(MapSystem.system_id.in_(set(ask)))).all())
    from app.services.bulk_plan import VOLUMES_KEY
    from app.services.jump import _get_json
    vols = {int(k): v for k, v in (_get_json(db, VOLUMES_KEY, {}) or {}).items()}
    sde = _sde_volumes(db, {r["type_id"] for rows in ask.values() for r in rows.values()
                            if not (r["unit_m3"] or vols.get(r["type_id"]))})
    out = []
    for drop, rows in ask.items():
        for r in rows.values():
            r["name"] = names.get(r["type_id"], f"Type {r['type_id']}")
            r["unit_m3"] = r["unit_m3"] or vols.get(r["type_id"]) or sde.get(r["type_id"], 0)
            back = ret_at.get((drop, r["type_id"]), 0)
            r["returned"] = min(back, r["received"])
            r["in_division"] = div_at.get((drop, r["type_id"]), 0)
            r["at_dest"] = min(max(back + max(r["in_division"], min(r["loaded"], asset_at.get((drop, r["type_id"]), 0))),
                                   r["flown"]), r["received"])
            r["short"] = r["received"] - r["at_dest"]
        lst = sorted((r for r in rows.values() if r["received"] or r["awaiting"]),
                     key=lambda r: (r["short"] <= 0, -(r["received"] * r["unit_m3"]), r["name"]))
        info = where[drop]
        have = [r for r in lst if r["received"]]
        out.append({"drop_id": drop, "drop": sysnames.get(drop, str(drop)), "froms": info["froms"],
                    "loaded": bool(info["pickups"]) and info["pickups"] <= info["done"],
                    "rows": lst, "types": len(lst),
                    "at_dest_pct": _returned_share(have, "at_dest"),
                    "returned_pct": _returned_share(have, "returned"),
                    "m3": sum(r["received"] * r["unit_m3"] for r in have)})
    return sorted(out, key=lambda x: (x["drop"]))


def _sde_volumes(db: Session, type_ids: set[int]) -> dict[int, float]:
    """Packaged m³ per unit from CCP's static data, for types ESI hasn't given a volume for
    (yet): one failed lookup used to leave a type at 0 m³ for good."""
    if not type_ids:
        return {}
    from app.models.manufacturing import SdeType
    return {t: float(p or v) for t, p, v in db.execute(
        select(SdeType.type_id, SdeType.packaged_volume, SdeType.volume).where(SdeType.type_id.in_(type_ids)))
        if (p or v)}


def ledger(db: Session, job: BulkJob) -> list[dict]:
    """One line per item type: accepted (in your hands), awaiting acceptance, hauled
    (from cleared pickups), m3 and value. Biggest first."""
    done = cleared(job)
    lines: dict[int, dict] = {}
    for c in job.live:
        accepted = c.status in FINISHED_EX
        for it in c.items:
            if not it.is_included:
                continue
            ln = lines.setdefault(it.type_id, {"type_id": it.type_id, "received": 0, "awaiting": 0,
                                               "hauled": 0, "returned": 0,
                                               "unit_m3": it.unit_m3 or 0, "unit_value": it.unit_value or 0})
            if accepted:
                ln["received"] += it.quantity
                if c.start_location_id in done:
                    ln["hauled"] += it.quantity
            else:
                ln["awaiting"] += it.quantity
            ln["unit_m3"] = ln["unit_m3"] or (it.unit_m3 or 0)
            ln["unit_value"] = ln["unit_value"] or (it.unit_value or 0)
    sent, back = returned_items(job)
    at_dest: dict[int, int] = {}                 # reached its own drop-off (returns there + assets there)
    for leg in legs(db, job):
        for r in leg["rows"]:
            at_dest[r["type_id"]] = at_dest.get(r["type_id"], 0) + r["at_dest"]
    for tid in set(sent) | set(back):
        ln = lines.get(tid)
        if ln is None:          # returned but never received in this job: flagged as extra
            ln = lines[tid] = {"type_id": tid, "received": 0, "awaiting": 0, "hauled": 0,
                               "returned": 0, "unit_m3": 0, "unit_value": 0}
        ln["returned"] = sent.get(tid, 0)
        ln["back"] = back.get(tid, 0)
    for tid, ln in lines.items():
        ln["at_dest"] = at_dest.get(tid, 0)
    names = _names(db, set(lines))
    from app.services.bulk_plan import VOLUMES_KEY
    from app.services.jump import _get_json
    vols = {int(k): v for k, v in (_get_json(db, VOLUMES_KEY, {}) or {}).items()}
    sde = _sde_volumes(db, {t for t, ln in lines.items() if not (ln["unit_m3"] or vols.get(t))})
    for ln in lines.values():
        ln["name"] = names.get(ln["type_id"], f"Type {ln['type_id']}")
        ln["unit_m3"] = ln["unit_m3"] or vols.get(ln["type_id"]) or sde.get(ln["type_id"], 0)
        qty = ln["received"] + ln["awaiting"]
        ln["m3"] = qty * ln["unit_m3"]
        ln["value"] = qty * ln["unit_value"]
        ln.setdefault("back", 0)
        ln.setdefault("at_dest", 0)
        # Contracted back at the destination = hauled there, ticked or not. (Returned at
        # a pickup = handed back without hauling: not counted.)
        ln["hauled"] = max(ln["hauled"], min(ln["at_dest"], ln["received"]))
        ln["hauled_pct"] = ln["hauled"] / ln["received"] if ln["received"] else 0
        ln["returned_pct"] = min(ln["returned"] / ln["received"], 1) if ln["received"] else 0
        ln["extra"] = max(ln["returned"] - ln["received"] - ln["awaiting"], 0)
    return sorted(lines.values(), key=lambda ln: (-ln["m3"], ln["name"]))


HAULING_DIVISION = "hauling"


def hauling_divisions(db: Session) -> list[tuple[int, str]]:
    """(corporation, CorpSAG flag) of every corp hangar division named Hauling: the place
    customer goods are kept, so whatever of a job is in one at its drop-off has arrived."""
    from app.models import Setting
    out = []
    for row in db.scalars(select(Setting).where(Setting.key.like("division:%"))):
        parts = row.key.split(":")
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit() \
                and (row.value or "").strip().casefold() == HAULING_DIVISION:
            out.append((int(parts[1]), f"CorpSAG{parts[2]}"))
    return out


def hauling_division_stock(db: Session, systems: set[int], types: set[int],
                           not_at: set[int] | frozenset = frozenset()) -> dict[tuple[int, int], int]:
    """(system, type) -> units in a Hauling division or the corp's deliveries in those systems:
    the only places customer goods are kept (never your own hangars). Not counting `not_at`
    (the job's pickup stations: goods still there haven't moved, even when the pickup is in
    the drop-off's own system)."""
    pairs = hauling_divisions(db)
    if not pairs or not systems or not types:
        return {}
    from sqlalchemy import and_, or_

    from app.models import Location
    corps = {corp for corp, _flag in pairs}
    where = [Asset.owner_type == "corporation", Location.system_id.in_(systems), Asset.type_id.in_(types),
             or_(*(and_(Asset.owner_id == corp, Asset.division == flag) for corp, flag in pairs),
                 and_(Asset.owner_id.in_(corps), Asset.location_flag == "CorpDeliveries"))]
    if not_at:
        where.append(Asset.site_id.not_in(set(not_at)))
    got: dict[tuple[int, int], int] = {}
    for sysid, tid, qty in db.execute(
            select(Location.system_id, Asset.type_id, func.sum(Asset.quantity))
            .join(Location, Location.location_id == Asset.site_id)
            .where(*where)
            .group_by(Location.system_id, Asset.type_id)):
        got[(sysid, tid)] = int(qty or 0)
    return got


def division_arrivals(db: Session, job: BulkJob) -> int:
    """Goods of this job showing in a Hauling division at its drop-off, or delivered there by your
    own couriers: it's being hauled, so
    the job moves to hauling (the customer's tracker to In transit) without waiting for you.
    Its pickups stay unticked: part of a load arriving isn't all of it, and how much is there
    is counted from the division itself. Returns 1 when it moved the job."""
    if job.status not in ("new", "accepted"):
        return 0
    # Only goods you've accepted can have arrived: the same item type there belongs to another job.
    if not any((r["in_division"] or r["flown"]) and r["received"] for leg in legs(db, job) for r in leg["rows"]):
        return 0
    job.status = "hauling"
    db.flush()
    return 1


def _structure_types(db: Session, ids: set[int]) -> dict[int, str]:
    if not ids:
        return {}
    return dict(db.execute(select(EntityName.entity_id, EntityName.name).where(
        EntityName.entity_id.in_(ids))).all())


def pickups(db: Session, job: BulkJob) -> list[dict]:
    """One row per pickup structure: where, what kind of structure, contracts (accepted
    of total), m3 and value, your cleared tick, and what corp assets still show there."""
    from app.services.hauling_v2 import board
    done, there = cleared(job), board.arrived(db, job)
    rows: dict[int | None, dict] = {}
    for c in job.live:
        loc = c.start_location
        key = c.start_location_id
        r = rows.get(key)
        if r is None:
            ms = db.get(MapSystem, loc.system_id) if loc and loc.system_id else None
            r = rows[key] = {
                "location_id": key, "place": (loc.name if loc else None) or "Unknown structure",
                "system": ms.name if ms else (loc.system_name if loc else None) or "?",
                "system_id": ms.system_id if ms else None,
                "sec": ms.security if ms else (loc.security if loc else None),
                "type_id": loc.type_id if loc else None, "contracts": [], "accepted": 0,
                "incursion": bool(ms and ms.system_id in _inc(db)),
                "m3": 0.0, "value": 0.0, "m3_accepted": 0.0, "m3_there": 0.0, "cleared": key in done,
                "types": set(), "drops": set()}
        r["contracts"].append(c)
        r["drops"].add(c.drop_system_id or job.dest_system_id)
        r["m3"] += c.volume_m3 or 0
        r["value"] += c.value_isk or 0
        if c.status in FINISHED_EX:
            r["accepted"] += 1
            r["m3_accepted"] += c.volume_m3 or 0
            r["m3_there"] += (c.volume_m3 or 0) * there.get(c.contract_id, 0)
            r["types"] |= {it.type_id for it in c.items if it.is_included}
    kinds = _structure_types(db, {r["type_id"] for r in rows.values() if r["type_id"]})
    drop_names = {m.system_id: m.name for m in db.scalars(select(MapSystem).where(
        MapSystem.system_id.in_({d for r in rows.values() for d in r["drops"] if d})))}
    for r in rows.values():
        r["there_pct"] = r["m3_there"] / r["m3"] if r["m3"] else 0.0
        r["drop"] = " + ".join(sorted(drop_names[d] for d in r["drops"] if d in drop_names)) or None
        r["structure"] = kinds.get(r["type_id"]) if r["type_id"] else None
        r["left"] = _left_at(db, job.corporation_id, r["location_id"], r["types"]) \
            if r["location_id"] and r["types"] else None
    return sorted(rows.values(), key=lambda r: (r["cleared"], -r["m3"]))


def assets_as_of(db: Session, corp_id: int) -> datetime | None:
    """The moment the corp's asset list shows, or None when it was never read. ESI makes a new
    list an hour before it runs out."""
    from app.models import SyncState
    st = db.get(SyncState, f"assetsync:corp:{corp_id}")
    if st is None or st.last_success_at is None:
        return None
    return min(st.expires_at - timedelta(hours=1), st.last_success_at) if st.expires_at else st.last_success_at


def still_at_pickups(db: Session, job: BulkJob) -> dict[int, dict[int, int]]:
    """{contract id: {type: units of it still at its station}}, whoever of yours holds them (the
    corp, or a pilot who wrapped them). Only for contracts accepted before the asset list was made."""
    as_of = assets_as_of(db, job.corporation_id)
    mine = [c for c in job.live if c.status in FINISHED_EX and c.start_location_id and as_of
            and (c.date_completed or c.date_accepted or c.date_issued) < as_of]
    if not mine:
        return {}
    types = {it.type_id for c in mine for it in c.items if it.is_included}
    got: dict[tuple[int, int], int] = {(site, tid): int(n or 0) for site, tid, n in db.execute(
        select(Asset.site_id, Asset.type_id, func.sum(Asset.quantity)).where(
            Asset.site_id.in_({c.start_location_id for c in mine}), Asset.type_id.in_(types))
        .group_by(Asset.site_id, Asset.type_id))}
    return {c.contract_id: {t: got.get((c.start_location_id, t), 0) for t in types} for c in mine}


SETTLED_KEY = "hauls:settled"           # contracts of open jobs seen hauled in full


def settled(db: Session) -> set[int]:
    from app.services.jump import _get_json
    return set(_get_json(db, SETTLED_KEY, []) or [])


def settle(db: Session) -> int:
    """Remember the contracts whose goods have all arrived, with proof they came from there (your
    couriers delivered them, or the station is empty). Later, when another station with the same
    item is emptied too and its load is still in the air, these keep what is theirs."""
    from app.services import own_couriers
    from app.services.hauling_v2 import board
    from app.services.jump import _set_json
    was, now = settled(db), set()
    for job in db.scalars(select(BulkJob).where(BulkJob.status.in_(OPEN))):
        ids = {c.contract_id for c in job.live if c.status in FINISHED_EX}
        if not ids:
            continue
        there, flown, here = board.arrived(db, job), own_couriers.delivered(db, job), still_at_pickups(db, job)
        now |= {i for i in was & ids if there[i] >= 0.999}       # the amounts can show it was another leg after all
        now |= {c.contract_id for c in job.live if c.contract_id in ids and there[c.contract_id] >= 0.999
                and (flown.get(c.contract_id, 0) >= 0.999 or board._emptied(c, here) >= 0.999)}
    if now != was:
        _set_json(db, SETTLED_KEY, sorted(now))
    return len(now - was)


def _left_at(db: Session, corp_id: int, location_id: int, types: set[int]) -> int | None:
    """Units of the job's item types the corp still has at that structure (corp assets,
    refreshed hourly). None when corp assets aren't synced at all."""
    any_assets = db.scalar(select(Asset.item_id).where(Asset.owner_type == "corporation",
                                                       Asset.owner_id == corp_id).limit(1))
    if any_assets is None:
        return None
    return int(db.scalar(select(func.coalesce(func.sum(Asset.quantity), 0)).where(
        Asset.owner_type == "corporation", Asset.owner_id == corp_id,
        Asset.site_id == location_id, Asset.type_id.in_(types))) or 0)


def _inc(db: Session) -> dict[int, str]:
    from app.services.jump import incursions
    return incursions(db)


def set_cleared(db: Session, job: BulkJob, location_id: int, on: bool) -> None:
    row = db.get(BulkPickup, (job.id, location_id))
    if on and row is None:
        db.add(BulkPickup(job_id=job.id, location_id=location_id, cleared_at=utcnow()))
    elif not on and row is not None:
        db.delete(row)
    db.flush()
    db.refresh(job)
    if on and job.status in ("new", "accepted"):
        job.status = "hauling"


def auto_clear(db: Session, job: BulkJob) -> int:
    """Tick the pickups of a finished job: once it's delivered, or everything is contracted
    back, every place its goods came from was obviously emptied. Returns how many it ticked."""
    if job.status == "closed" or job.pickups_auto:
        return 0                       # only once: after that, your ticks and undos stand
    if job.status != "delivered" and summary(db, job)["stage"] != "contracted":
        return 0
    job.pickups_auto = True
    done = cleared(job)
    todo = {c.start_location_id for c in job.live
            if c.status in FINISHED_EX and c.start_location_id and c.start_location_id not in done}
    for loc in todo:
        db.add(BulkPickup(job_id=job.id, location_id=loc, cleared_at=utcnow()))
    if todo:
        db.flush()
        db.refresh(job)
    return len(todo)


def summary(db: Session, job: BulkJob) -> dict:
    """Totals for the Hauls list and the job header."""
    live = job.live
    done = cleared(job)
    acc = [c for c in live if c.status in FINISHED_EX]
    hauled = [c for c in acc if c.start_location_id in done]
    m3 = sum(c.volume_m3 or 0 for c in live)
    m3_hauled = sum(c.volume_m3 or 0 for c in hauled)
    places = {c.start_location_id for c in live}
    systems = {c.start_location.system_id for c in live if c.start_location}
    dest = db.get(MapSystem, job.dest_system_id) if job.dest_system_id else None
    led = ledger(db, job) if acc else []     # what reached the drop-off counts as hauled, returns or not
    returned_pct = _returned_share(led)
    if job.reprocess and job.returns:    # share of the expected minerals in returns
        lines = verify(db, job, led)["lines"]
        want = sum(ln["received"] for ln in lines)
        returned_pct = (sum(min(ln["received"], ln["at_drop"] + ln["elsewhere"] + ln["unplaced"]) for ln in lines)
                        / want) if want else 0.0
    # Goods contracted back at the destination were hauled, ticked or not.
    m3_acc = sum(c.volume_m3 or 0 for c in acc)
    m3_hauled = max(m3_hauled, _returned_share(led, "at_dest") * m3_acc)
    route = job_route(job)
    if route is not None:                # a route set by hand: its ticked stops are hauled
        systems = {r["s"] for r in route[1]}
        all_m3 = sum(r["m3"] for r in route[1])
        m3_hauled = max(m3_hauled, sum(r["m3"] for r in route[1] if r["done"]) / all_m3 * m3_acc if all_m3 else 0.0)
    active = [r for r in job.returns if r.status not in RETURN_FAILED]
    if job.status in ("delivered", "closed"):
        stage = "closed"
    elif not acc:
        stage = "waiting"
    elif len(acc) < len(live):
        stage = "collecting"            # contracts still to accept: moving the accepted ones isn't the job done
    elif active and returned_pct >= 0.999:
        stage = "contracted"            # everything contracted back: waiting for them
    elif (places and places <= done) or (m3_acc and m3_hauled >= m3_acc - 1):
        stage = "hauled"                # all hauled: contract it back
    else:
        stage = "collecting"
    from app.services.jump import incursions
    inc = incursions(db)
    inc_pickups = sorted({c.start_location.system_name or "?" for c in live
                          if c.start_location and c.start_location.system_id in inc
                          and c.start_location_id not in done})
    return {"incursion": inc_pickups, "dest_incursion": bool(job.dest_system_id in inc),
            "contracts": len(live), "accepted": len(acc), "awaiting": len(live) - len(acc),
            "m3": m3, "m3_hauled": m3_hauled, "m3_left": m3 - m3_hauled, "m3_accepted": m3_acc,
            "value": sum(c.value_isk or 0 for c in live), "places": len(places),
            "places_done": len(places & done), "systems": len(systems),
            "dest": dest.name if dest else None, "stage": stage,
            "pct": m3_hauled / m3 if m3 else 0, "returned_pct": returned_pct,
            "returns": len(active),
            "check": (verify(db, job, led)["issues"] if job.returns else []),
            "returns_open": sum(1 for r in active if r.status not in FINISHED_EX)}


STAGES = {"waiting": "Waiting to accept", "collecting": "Collecting",
          "hauled": "Hauled · contract it back", "contracted": "Contracted back · awaiting acceptance",
          "closed": "Closed"}
COURIER_STAGES = {"outstanding": "Awaiting", "in_progress": "Ongoing", "finished": "Completed"}


def courier_stage(c: Contract) -> tuple[str, str]:
    if c.status in COURIER_STAGES:
        key = {"outstanding": "awaiting", "in_progress": "ongoing", "finished": "completed"}[c.status]
        return key, COURIER_STAGES[c.status]
    return "failed", c.status.replace("_", " ").capitalize()


# ------------------------------------------------------------------ returns (phase 2)

# New codes look like 7QK3-WX4P (a digit in each half); older jobs keep their CM-XXXX.
CODE_RE = re.compile(r"(?<![A-Za-z0-9])(CM-[A-Z2-9]{4}|(?=[A-Z2-9]{0,3}[2-9])[A-Z2-9]{4}-(?=[A-Z2-9]{0,3}[2-9])[A-Z2-9]{4})(?![A-Za-z0-9])",
                     re.IGNORECASE)
RETURN_FAILED = ("rejected", "expired", "deleted", "failed", "reversed", "cancelled")
DISMISSED_KEY = "hauls:dismissed"       # {job id: [contract ids]}: "not this job"
MULTI_KEY = "hauls:multi_code"          # contracts carrying more than one job code


def codes_in(text: str | None) -> list[str]:
    """Job codes anywhere in a contract description, in order, upper-cased, once each."""
    out: list[str] = []
    for m in CODE_RE.finditer(text or ""):
        code = m.group(1).upper()
        if code not in out:
            out.append(code)
    return out


def _dt(v) -> datetime | None:
    from app.services.bulk import _dt as parse
    return parse(v)


def _dismissed(db: Session) -> dict[int, set[int]]:
    from app.services.jump import _get_json
    return {int(k): set(v) for k, v in (_get_json(db, DISMISSED_KEY, {}) or {}).items()}


def _save_dismissed(db: Session, d: dict[int, set[int]]) -> None:
    from app.services.jump import _set_json
    _set_json(db, DISMISSED_KEY, {str(k): sorted(v) for k, v in d.items() if v})


def _fill(ret: BulkReturn, r: dict) -> None:
    ret.type = r.get("type")
    ret.status = r.get("status")
    ret.title = (r.get("title") or None)
    ret.assignee_id = r.get("assignee_id")
    ret.price_isk = r.get("price") if r.get("type") == "item_exchange" else None
    ret.date_issued = _dt(r.get("date_issued"))
    ret.date_completed = _dt(r.get("date_completed"))
    if r.get("start_location_id"):
        ret.location_id = r["start_location_id"]


def sync_returns(db: Session, issued: list[dict]) -> list[int]:
    """Link the corp's issued contracts that carry exactly one job code to that job, and
    refresh every linked return's status. Returns the contract ids whose items to load."""
    from app.services.jump import _set_json
    jobs = {j.code: j for j in db.scalars(select(BulkJob).where(BulkJob.code.is_not(None)))}
    dismissed = _dismissed(db)
    multi = []
    for r in issued:
        codes = codes_in(r.get("title"))
        if len(codes) > 1:                            # one contract for several jobs: each gets its part of the price
            multi.append({"contract_id": r["contract_id"], "codes": codes})
            for job in (jobs[c] for c in codes if c in jobs):
                if r["contract_id"] not in dismissed.get(job.id, ()):
                    _share(db, job, r["contract_id"], "code")
            continue
        how = "code"
        job = jobs.get(codes[0]) if codes else None
        if job is None and not codes:
            job, how = _match_job(db, r), "match"     # no code: the requester's one open job
        if job is None or r["contract_id"] in dismissed.get(job.id, ()):
            continue
        if db.get(BulkReturn, r["contract_id"]) is None:
            db.add(BulkReturn(contract_id=r["contract_id"], job_id=job.id, how=how,
                              linked_at=utcnow()))
            db.flush()
    _set_json(db, MULTI_KEY, multi)
    db.flush()
    rows = {r["contract_id"]: r for r in issued}
    for ret in db.scalars(select(BulkReturn)):
        if ret.contract_id in rows:
            _fill(ret, rows[ret.contract_id])
    db.flush()
    split_shared(db, rows)
    return list(db.scalars(select(BulkReturn.contract_id).where(BulkReturn.items_loaded.is_(False))))


def _share(db: Session, job: BulkJob, contract_id: int, how: str) -> BulkReturnShare:
    row = db.scalar(select(BulkReturnShare).where(BulkReturnShare.contract_id == contract_id, BulkReturnShare.job_id == job.id))
    if row is None:
        row = BulkReturnShare(contract_id=contract_id, job_id=job.id, how=how)
        db.add(row)
        db.flush()
    return row


def split_shared(db: Session, issued: dict[int, dict] | None = None) -> None:
    """Every contract that pays for more than one job: split its price between them by their
    agreed rewards (evenly when one of them has none). The job the contract is linked to as a
    return keeps what is left after the others' parts. `issued`: the corp's issued contracts by
    id, for a contract that is no job's return (one that carries several codes)."""
    by_contract: dict[int, list[BulkReturnShare]] = {}
    for sh in db.scalars(select(BulkReturnShare)):
        by_contract.setdefault(sh.contract_id, []).append(sh)
    for cid, shares in by_contract.items():
        ret = db.get(BulkReturn, cid)
        row = (issued or {}).get(cid)
        if ret is not None:
            price, status = ret.price_isk, ret.status
        elif row is not None:
            price, status = (row.get("price") if row.get("type") == "item_exchange" else None), row.get("status")
        else:
            continue                                   # not seen this sync: keep what was worked out
        jobs = {sh.job_id: db.get(BulkJob, sh.job_id) for sh in shares}
        owner = db.get(BulkJob, ret.job_id) if ret is not None and ret.job_id not in jobs else None
        everyone = [j for j in list(jobs.values()) + [owner] if j is not None]
        weights = {j.id: float(j.agreed_reward_isk or 0.0) for j in everyone}
        if not everyone or min(weights.values()) <= 0:
            weights = {j.id: 1.0 for j in everyone}
        total = sum(weights.values()) or 1.0
        for sh in shares:
            sh.status = status
            sh.price_isk = round(float(price or 0.0) * weights.get(sh.job_id, 0.0) / total, 2) if price else None
    db.flush()


def share_return(db: Session, job: BulkJob, contract_id: int) -> BulkReturnShare | None:
    """This contract, a return of another job, pays for this job too. None when it is no
    other job's return (link it as this job's own instead)."""
    ret = db.get(BulkReturn, contract_id)
    if ret is None or ret.job_id == job.id:
        return None
    sh = _share(db, job, contract_id, "manual")
    split_shared(db)
    db.refresh(job)
    return sh


def shares_of(db: Session, job: BulkJob) -> list[dict]:
    """Contracts that pay for this job together with another: [{contract_id, status, part,
    price, with: [job titles], mine}] (mine: it is this job's own return)."""
    own = {r.contract_id: r for r in job.returns}
    rows = list(db.scalars(select(BulkReturnShare).where(
        (BulkReturnShare.job_id == job.id) | BulkReturnShare.contract_id.in_(set(own) or {0}))))
    out: dict[int, dict] = {}
    for sh in rows:
        o = out.setdefault(sh.contract_id, {"contract_id": sh.contract_id, "status": sh.status, "part": 0.0, "with": [],
                                            "mine": sh.contract_id in own,
                                            "price": own[sh.contract_id].price_isk if sh.contract_id in own else None})
        if sh.job_id == job.id:
            o["part"] = sh.price_isk or 0.0
        else:
            other = db.get(BulkJob, sh.job_id)
            o["with"].append((other.code or f"#{other.id}") if other else f"#{sh.job_id}")
            o["given"] = o.get("given", 0.0) + (sh.price_isk or 0.0)
    for o in out.values():
        if o["mine"]:
            o["part"] = (o["price"] or 0.0) - o.get("given", 0.0)
    return sorted(out.values(), key=lambda o: o["contract_id"])


def _who(job: BulkJob) -> set[int]:
    return {job.issuer_id, getattr(job.customer, "corporation_id", None)} - {None}


def _match_job(db: Session, r: dict) -> BulkJob | None:
    """A return without a job code: an item exchange you made to a requester (them, or
    someone in their corp) after their job came in, while exactly one of their jobs is open
    with goods in your hands. Ambiguous (two open jobs) stays a suggestion."""
    from app.services.bulk import AFFILIATION_KEY
    from app.services.jump import _get_json
    if r.get("type") != "item_exchange" or r.get("status") in RETURN_FAILED:
        return None
    issued_at = _dt(r.get("date_issued"))
    if issued_at is None:
        return None
    corp_of = {int(k): v for k, v in (_get_json(db, AFFILIATION_KEY, {}) or {}).items()}
    to = {r.get("assignee_id"), corp_of.get(r.get("assignee_id"))} - {None}
    if not to:
        return None
    fits = [j for j in db.scalars(select(BulkJob).where(BulkJob.status.in_(OPEN)))
            if _who(j) & to and j.first_issued_at <= issued_at
            and any(c.status in FINISHED_EX for c in j.live)]
    return fits[0] if len(fits) == 1 else None


def prune_matches(db: Session) -> int:
    """A return linked by matching (no code) whose items share nothing with the job was
    something else you sold them: unlink it, and don't match it to that job again."""
    n = 0
    for ret in list(db.scalars(select(BulkReturn).where(BulkReturn.how == "match",
                                                         BulkReturn.items_loaded.is_(True)))):
        job = db.get(BulkJob, ret.job_id)
        if job is None:
            continue
        types = {it.type_id for c in job.live for it in c.items if it.is_included}
        if not types & {it.type_id for it in ret.items}:
            d = _dismissed(db)
            d.setdefault(job.id, set()).add(ret.contract_id)
            _save_dismissed(db, d)
            db.delete(ret)
            n += 1
    if n:
        db.flush()
    return n


def store_return_items(db: Session, contract_id: int, rows: list[dict] | None) -> None:
    """Items of a linked return (None = ESI has no item list: stop asking)."""
    ret = db.get(BulkReturn, contract_id)
    if ret is None:
        return
    ret.items = [BulkReturnItem(contract_id=contract_id, type_id=r["type_id"],
                                quantity=max(r.get("quantity", 1), 1))
                 for r in (rows or []) if r.get("is_included", True)]
    ret.items_loaded = True


def drop_systems(job: BulkJob) -> set[int]:
    """Where this job's goods are meant to end up: the job's destination and each
    contract's own drop-off (a job can deliver to several systems), and where a route set
    by hand takes them."""
    ids = {c.drop_system_id for c in job.live if c.drop_system_id}
    by_hand = job_route(job)
    if by_hand is not None:                   # out from the hub: any stop; in to it: the hub
        ids |= {r["s"] for r in by_hand[1]} if by_hand[2] else {by_hand[0]}
    if job.dest_system_id:
        ids.add(job.dest_system_id)
    return ids


def at_destination(job: BulkJob, ret: BulkReturn) -> bool:
    """Contracted at one of the job's drop-off systems: the goods were hauled there."""
    return bool(ret.system_id and ret.system_id in drop_systems(job))


def returned_items(job: BulkJob) -> tuple[dict[int, int], dict[int, int]]:
    """({type: qty} in live returns, {type: qty} in returns they accepted)."""
    sent: dict[int, int] = {}
    back: dict[int, int] = {}
    for ret in job.returns:
        if ret.status in RETURN_FAILED:
            continue
        for it in ret.items:
            sent[it.type_id] = sent.get(it.type_id, 0) + it.quantity
            if ret.status in FINISHED_EX:
                back[it.type_id] = back.get(it.type_id, 0) + it.quantity
    return sent, back


def verify(db: Session, job: BulkJob, led: list[dict] | None = None) -> dict:
    """The return check: every unit contracted to you goes back, at the drop-off system the
    job asked for, nothing less and nothing more.

    Per type: received (accepted from them), at_drop (in live returns made at a drop-off
    system), elsewhere (in live returns made anywhere else), short and extra. `issues` lists
    what is wrong: "extra" (returned goods that were never part of the job, or more of them
    than came in), "place" (a return made away from the drop-off), "short" (not all of it
    back yet), "loading" (a return whose items aren't read yet). `ok` is the exact match."""
    active = [r for r in job.returns if r.status not in RETURN_FAILED]
    led = led if led is not None else ledger(db, job)
    names = {ln["type_id"]: ln["name"] for ln in led}
    got = {ln["type_id"]: ln["received"] + ln["awaiting"] for ln in led}
    slack: dict[int, int] = {}
    if job.reprocess:                    # a reprocessing job gives back what its loot became
        from app.services.hauling_v2 import reprocess
        got = dict(reprocess.plan(db, job)["expected"])
        slack = reprocess.slack(db, job)  # EVE rounds each stack down: a unit or so per stack
        names = _names(db, set(got) | {it.type_id for r in active for it in r.items})
    at_drop: dict[int, int] = {}
    away: dict[int, int] = {}
    unplaced: dict[int, int] = {}        # in a return whose place isn't read yet
    places = []
    for ret in active:
        ok = at_destination(job, ret)
        units = 0
        for it in ret.items:
            bucket = unplaced if ret.system_id is None else at_drop if ok else away
            bucket[it.type_id] = bucket.get(it.type_id, 0) + it.quantity
            units += it.quantity
        places.append({"contract_id": ret.contract_id, "ok": ok, "system_id": ret.system_id,
                       "located": ret.system_id is not None, "units": units,
                       "loaded": bool(ret.items_loaded), "status": ret.status, "how": ret.how})
    lines = []
    for tid in sorted(set(got) | set(at_drop) | set(away) | set(unplaced), key=lambda t: names.get(t, "")):
        want, here, there, maybe = got.get(tid, 0), at_drop.get(tid, 0), away.get(tid, 0), unplaced.get(tid, 0)
        back = here + there + maybe
        short = max(want - back, 0)
        rounding = short if back and short <= slack.get(tid, 0) else 0
        lines.append({"type_id": tid, "name": names.get(tid, f"Type {tid}"), "received": want,
                      "at_drop": here, "elsewhere": there, "unplaced": maybe,
                      "short": short - rounding, "rounding": rounding, "extra": max(back - want, 0),
                      "foreign": want == 0})
    issues = []
    if any(not p["loaded"] or (p["units"] and not p["located"]) for p in places):
        issues.append("loading")
    if any(ln["extra"] for ln in lines):
        issues.append("extra")
    if any(p["located"] and not p["ok"] and p["units"] for p in places):
        issues.append("place")
    if active and any(ln["short"] for ln in lines):
        issues.append("short")
    return {"active": bool(active), "lines": lines, "places": places, "issues": issues,
            "ok": bool(active) and not issues,
            "extra": [ln for ln in lines if ln["extra"]],
            "short": [ln for ln in lines if ln["short"]],
            "away": [ln for ln in lines if ln["elsewhere"]]}


VERDICTS = {"extra": "Extra items returned", "place": "Returned in the wrong place",
            "short": "Not all returned", "loading": "Reading the return"}


def _returned_share(led: list[dict], key: str = "returned") -> float:
    """Share of received goods contracted back (key="at_dest": back at the destination),
    by m3 (units when volumes are unknown)."""
    have = [ln for ln in led if ln["received"]]
    if not have:
        return 0.0
    if all(ln["unit_m3"] for ln in have):
        tot = sum(ln["received"] * ln["unit_m3"] for ln in have)
        got = sum(min(ln.get(key, 0), ln["received"]) * ln["unit_m3"] for ln in have)
    else:
        tot = sum(ln["received"] for ln in have)
        got = sum(min(ln.get(key, 0), ln["received"]) for ln in have)
    return got / tot if tot else 0.0


def close_out(db: Session, job: BulkJob) -> bool:
    """Every received item is back with the requester (their returns accepted), nothing
    left to accept: the job is delivered, and item-exchange prices are what you earned."""
    from app.services.bulk import _notify_done
    if job.status in ("delivered", "closed"):
        return False
    active = [r for r in job.returns if r.status not in RETURN_FAILED]
    if not active or any(r.status not in FINISHED_EX for r in active):
        return False
    led = ledger(db, job)
    if job.reprocess:                    # the minerals back, not the loot
        v = verify(db, job, led)
        if not led or any(ln["awaiting"] for ln in led) or any(ln["short"] for ln in v["lines"]):
            return False
    elif not led or any(ln["awaiting"] for ln in led) or any(ln["back"] < ln["received"] for ln in led):
        return False
    done_at = max((r.date_completed for r in active if r.date_completed), default=utcnow())
    job.status, job.delivered_at = "delivered", done_at
    paid = sum(r.price_isk or 0 for r in active if r.type == "item_exchange")
    if paid and job.price_mode != "upfront":
        job.agreed_reward_isk, job.paid_at = paid, done_at
    _notify_done(db, job, paid or None)
    return True


def tell_contracted_back(db: Session, job: BulkJob) -> int:
    """Every received item is in a return contract at the drop-off, waiting for the customer
    to accept: tell them their goods are ready to collect (once a job). Not while a return's
    items or place are still being read, while anything is short, or when a return was made
    away from the drop-off (the owner is warned about that instead)."""
    from app.models import HaulCustomerDM
    from app.services.hauling_v2 import customer_alerts
    active = [r for r in job.returns if r.status not in RETURN_FAILED]
    if job.status not in OPEN + ("delivered",) or not active or all(r.status in FINISHED_EX for r in active):
        return 0                                     # nothing waiting for them (or already collected)
    if db.scalar(select(HaulCustomerDM.id).where(HaulCustomerDM.ref.like(f"bulk:{job.id}:%")).limit(1)):
        return 0                                     # already told
    v = verify(db, job)
    if not v["active"] or {"loading", "short", "place"} & set(v["issues"]):
        return 0
    return customer_alerts.bulk_delivered(db, job)


def suggestions(db: Session, job: BulkJob) -> list[dict]:
    """The corp's contracts to this job's requester (them, their corp or someone in it)
    since the job came in, not linked anywhere, without a job code, not dismissed."""
    from app.services.bulk import AFFILIATION_KEY, all_issued
    from app.services.jump import _get_json
    issued = all_issued(db)
    corp_of = {int(k): v for k, v in (_get_json(db, AFFILIATION_KEY, {}) or {}).items()}
    linked = set(db.scalars(select(BulkReturn.contract_id)))
    gone = _dismissed(db).get(job.id, set())
    who = _who(job)
    out = []
    for r in issued:
        cid = r["contract_id"]
        if cid in linked or cid in gone or codes_in(r.get("title")):
            continue
        issued_at = _dt(r.get("date_issued"))
        if not issued_at or issued_at < job.first_issued_at:
            continue
        if {r.get("assignee_id"), corp_of.get(r.get("assignee_id"))} & who:
            out.append({**r, "issued_at": issued_at})
    return sorted(out, key=lambda r: r["issued_at"], reverse=True)


def link_return(db: Session, job: BulkJob, contract_id: int) -> BulkReturn:
    """Link a contract to the job by hand (moving it if it was on another job)."""
    from app.services.bulk import all_issued
    ret = db.get(BulkReturn, contract_id)
    if ret is None:
        ret = BulkReturn(contract_id=contract_id, job_id=job.id, how="manual", linked_at=utcnow())
        db.add(ret)
    else:
        ret.job_id, ret.how = job.id, "manual"
    row = next((r for r in all_issued(db) if r["contract_id"] == contract_id), None)
    if row:
        _fill(ret, row)
        db.flush()
        locate_returns(db)
    d = _dismissed(db)
    d.get(job.id, set()).discard(contract_id)
    _save_dismissed(db, d)
    db.flush()
    db.refresh(job)
    return ret


def unlink_return(db: Session, job: BulkJob, contract_id: int) -> None:
    """Take a return off the job; it is not linked to this job again, even by its code."""
    ret = db.get(BulkReturn, contract_id)
    if ret is not None and ret.job_id == job.id:
        db.delete(ret)
        for sh in db.scalars(select(BulkReturnShare).where(BulkReturnShare.contract_id == contract_id)):
            db.delete(sh)                              # nobody's return any more: nothing to share
    for sh in db.scalars(select(BulkReturnShare).where(BulkReturnShare.contract_id == contract_id,
                                                       BulkReturnShare.job_id == job.id)):
        db.delete(sh)
    db.flush()
    split_shared(db)
    dismiss(db, job, contract_id)


def dismiss(db: Session, job: BulkJob, contract_id: int) -> None:
    d = _dismissed(db)
    d.setdefault(job.id, set()).add(contract_id)
    _save_dismissed(db, d)
    db.flush()
    db.refresh(job)


def multi_code(db: Session, job: BulkJob) -> list[dict]:
    from app.services.jump import _get_json
    return [m for m in (_get_json(db, MULTI_KEY, []) or []) if job.code in m["codes"]]


def locate_returns(db: Session) -> list[int]:
    """Fill each return's system from its location (known stations/structures). Returns
    the location ids still unknown (to resolve from ESI)."""
    from app.models import Location
    unknown = []
    for ret in db.scalars(select(BulkReturn).where(BulkReturn.location_id.is_not(None),
                                                   BulkReturn.system_id.is_(None))):
        loc = db.get(Location, ret.location_id)
        sysrow = db.get(MapSystem, ret.location_id)      # a system id itself (rare)
        if loc is not None and loc.system_id:
            ret.system_id = loc.system_id
        elif sysrow is not None:
            ret.system_id = sysrow.system_id
        else:
            unknown.append(ret.location_id)
    return unknown


def waiting_count(db: Session) -> int:
    """The number on the Contracts item in the sidebar: things waiting on you.
    Each unaccepted courier counts one; a bulk job counts one however many contracts it
    holds (14 linked hauls = 1) while nothing in it has been accepted; and each outstanding
    contract sitting in the Inbox (buy orders and other one-offs) counts one."""
    from sqlalchemy import func, or_
    from app.services import bulk
    from app.services.corps import home_corp
    now = utcnow()
    live = or_(Contract.date_expired.is_(None), Contract.date_expired > now)
    couriers = int(db.scalar(select(func.count(Contract.contract_id)).where(
        Contract.type == "courier", Contract.status == "outstanding", live)) or 0)
    jobs = int(db.scalar(select(func.count(BulkJob.id)).where(BulkJob.status == "new")) or 0)
    corp = home_corp(db)
    box = sum(1 for c in inbox(db, corp.corporation_id if corp else None, bulk._allowed(db))
              if c.status == "outstanding" and (c.date_expired is None or c.date_expired > now))
    return couriers + jobs + box
