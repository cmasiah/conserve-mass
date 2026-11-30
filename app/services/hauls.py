"""Hauls: bulk job intake and the item ledger (phase 1 of the redesign).

- Intake: 0-ISK item exchanges to the corp from an allowed requester are grouped into a
  job when each arrives within GAP of the previous one from the same requester (their
  corp when issued on its behalf). Paid or odd item exchanges wait in the inbox until
  you take them in. Every grouping can be changed by hand: move, split, merge, not a haul.
- Ledger: what a job holds is counted per item type, never per contract.
- Pickups: one row per pickup structure; you tick it cleared, corp assets confirm it.

Returns are NOT linked automatically any more (phase 2 links them by job code).
"""
from __future__ import annotations

import secrets
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import Asset, BulkJob, BulkPickup, Contract, EntityName, MapSystem
from app.models.couriers import FINISHED_EX, is_withdrawn

GAP = timedelta(minutes=20)
OPEN = ("new", "accepted", "hauling")
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"     # no 0/O, 1/I/L
INBOX_DAYS = 30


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
    if c.haul_mark == "not_haul":
        return False
    if c.haul_mark == "haul":
        return c.type == "item_exchange"
    return is_haul(c, corp_id, allowed)


def new_code(db: Session) -> str:
    while True:
        code = "CM-" + "".join(secrets.choice(CODE_ALPHABET) for _ in range(4))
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
    return job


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
                                            job.price_type, job.agreed_reward_isk, job.notes)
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
             job.agreed_reward_isk, job.notes) = old
    from app.services.bulk import update_status
    for job, _new in rebuilt:
        update_status(job)
    db.flush()
    return len(rebuilt)


def inbox(db: Session, corp_id: int | None, allowed: set[str]) -> list[Contract]:
    """Item exchanges to the corp that aren't in a job and weren't dismissed: paid ones,
    and ones from requesters not on the allowed list. Last INBOX_DAYS days."""
    since = utcnow() - timedelta(days=INBOX_DAYS)
    rows = db.scalars(select(Contract).where(
        Contract.type == "item_exchange", Contract.job_id.is_(None),
        Contract.haul_mark.is_(None), Contract.date_issued >= since,
    ).order_by(Contract.date_issued.desc())).unique().all()
    return [c for c in rows if not (corp_id and c.issuer_corp_id == corp_id)
            and not is_withdrawn(c) and not wanted(c, corp_id, allowed)]


# ------------------------------------------------------------------ ledger & pickups

def _names(db: Session, ids: set[int]) -> dict[int, str]:
    from app.services.assets import type_names
    return type_names(db, ids) if ids else {}


def cleared(job: BulkJob) -> set[int]:
    return {p.location_id for p in job.pickups_done}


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
    names = _names(db, set(lines))
    from app.services.bulk_plan import VOLUMES_KEY
    from app.services.jump import _get_json
    vols = {int(k): v for k, v in (_get_json(db, VOLUMES_KEY, {}) or {}).items()}
    for ln in lines.values():
        ln["name"] = names.get(ln["type_id"], f"Type {ln['type_id']}")
        ln["unit_m3"] = ln["unit_m3"] or vols.get(ln["type_id"], 0)
        qty = ln["received"] + ln["awaiting"]
        ln["m3"] = qty * ln["unit_m3"]
        ln["value"] = qty * ln["unit_value"]
        ln["hauled_pct"] = ln["hauled"] / ln["received"] if ln["received"] else 0
    return sorted(lines.values(), key=lambda ln: -ln["m3"])


def _structure_types(db: Session, ids: set[int]) -> dict[int, str]:
    if not ids:
        return {}
    return dict(db.execute(select(EntityName.entity_id, EntityName.name).where(
        EntityName.entity_id.in_(ids))).all())


def pickups(db: Session, job: BulkJob) -> list[dict]:
    """One row per pickup structure: where, what kind of structure, contracts (accepted
    of total), m3 and value, your cleared tick, and what corp assets still show there."""
    done = cleared(job)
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
                "m3": 0.0, "value": 0.0, "m3_accepted": 0.0, "cleared": key in done,
                "types": set()}
        r["contracts"].append(c)
        r["m3"] += c.volume_m3 or 0
        r["value"] += c.value_isk or 0
        if c.status in FINISHED_EX:
            r["accepted"] += 1
            r["m3_accepted"] += c.volume_m3 or 0
            r["types"] |= {it.type_id for it in c.items if it.is_included}
    kinds = _structure_types(db, {r["type_id"] for r in rows.values() if r["type_id"]})
    for r in rows.values():
        r["structure"] = kinds.get(r["type_id"]) if r["type_id"] else None
        r["left"] = _left_at(db, job.corporation_id, r["location_id"], r["types"]) \
            if r["location_id"] and r["types"] else None
    return sorted(rows.values(), key=lambda r: (r["cleared"], -r["m3"]))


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
    if job.status in ("delivered", "closed"):
        stage = "closed"
    elif not acc:
        stage = "waiting"
    elif places and places <= done:
        stage = "returning"
    else:
        stage = "collecting"
    return {"contracts": len(live), "accepted": len(acc), "awaiting": len(live) - len(acc),
            "m3": m3, "m3_hauled": m3_hauled, "m3_left": m3 - m3_hauled,
            "value": sum(c.value_isk or 0 for c in live), "places": len(places),
            "places_done": len(places & done), "systems": len(systems),
            "dest": dest.name if dest else None, "stage": stage,
            "pct": m3_hauled / m3 if m3 else 0}


STAGES = {"waiting": "Waiting to accept", "collecting": "Collecting", "returning": "Returning",
          "closed": "Closed"}
COURIER_STAGES = {"outstanding": "Awaiting", "in_progress": "Ongoing", "finished": "Completed"}


def courier_stage(c: Contract) -> tuple[str, str]:
    if c.status in COURIER_STAGES:
        key = {"outstanding": "awaiting", "in_progress": "ongoing", "finished": "completed"}[c.status]
        return key, COURIER_STAGES[c.status]
    return "failed", c.status.replace("_", " ").capitalize()
