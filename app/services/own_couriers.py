"""Your own courier contracts, as proof of what has been hauled.

A bulk job's goods are often wrapped into couriers at the pickup and flown by your pilots. While
wrapped they are in no corp hangar, and once delivered they are unpacked wherever you like, so
counting goods at the drop-off misses them. The courier says it exactly: from this station, to
that system, this many m³, delivered. That also tells legs apart that carry the same item.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import BulkJob, Contract, Location
from app.models.couriers import FINISHED_EX

KEY = "bulk:own_couriers"
READ_KEY = "bulk:own_couriers_read"     # the corp's list has been read once since these are kept
KEEP_DAYS = 90                         # ESI lists a finished contract for 30 days; a job can stay open longer
EARLY = timedelta(minutes=10)          # a courier made just before ESI's accept time still counts
FULL = 0.999                           # a stack split over loads rounds a little
FIELDS = ("contract_id", "status", "start_location_id", "end_location_id", "volume", "date_issued")


def _dt(v) -> datetime | None:
    if isinstance(v, datetime) or v is None:
        return v
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


def remember(db: Session, rows: list[dict], corp_id: int | None, characters: set[int]) -> None:
    """Keep the couriers made by the corp's members or your characters from an ESI contract
    list. A customer's own courier is not one of these. Written only when something changed."""
    from app.services.jump import _get_json, _set_json
    have = {int(r["contract_id"]): r for r in _get_json(db, KEY, []) or []}
    new = dict(have)
    for r in rows:
        if r.get("type") == "courier" and r.get("start_location_id") and r.get("end_location_id") \
                and (r.get("issuer_id") in characters or (corp_id and r.get("issuer_corporation_id") == corp_id)):
            new[int(r["contract_id"])] = {k: r.get(k) for k in FIELDS}
    since = utcnow() - timedelta(days=KEEP_DAYS)
    new = {i: r for i, r in new.items() if (_dt(r["date_issued"]) or since) >= since}
    if new != have:
        _set_json(db, KEY, [new[i] for i in sorted(new)])


def unplaced_ends(db: Session) -> set[int]:
    """Where couriers from an open job's pickups go, when that station's system isn't known yet."""
    from app.services.hauls import OPEN
    from app.services.jump import _get_json
    rows = _get_json(db, KEY, []) or []
    if not rows:
        return set()
    starts = set(db.scalars(select(Contract.start_location_id).join(BulkJob, BulkJob.id == Contract.job_id)
                            .where(BulkJob.status.in_(OPEN)).distinct()))
    ends = {r["end_location_id"] for r in rows if r["start_location_id"] in starts}
    return ends - set(db.scalars(select(Location.location_id).where(Location.location_id.in_(ends),
                                                                    Location.system_id.is_not(None))))


def delivered(db: Session, job: BulkJob) -> dict[int, float]:
    """{contract id: share of its m³ your couriers have delivered at its drop-off}, for the job's
    accepted contracts with any. Couriers fill the contracts of the same leg (pickup station to
    drop-off system) oldest first, other jobs' too, so no load counts twice."""
    from app.services.jump import _get_json
    def leg(c, dest):
        return c.start_location_id, c.drop_system_id or dest
    mine = [c for c in job.live if c.status in FINISHED_EX and c.start_location_id and c.volume_m3]
    legs = {leg(c, job.dest_system_id) for c in mine} - {(c.start_location_id, None) for c in mine}
    if not legs:
        return {}
    starts = {s for s, _d in legs}
    rows = [r for r in _get_json(db, KEY, []) or [] if r["status"] in FINISHED_EX and r["start_location_id"] in starts]
    if not rows:
        return {}
    ends = dict(db.execute(select(Location.location_id, Location.system_id)
                           .where(Location.location_id.in_({r["end_location_id"] for r in rows}))).all())
    loads: dict[tuple, list[dict]] = {}
    for r in sorted(rows, key=lambda r: (str(r["date_issued"]), r["contract_id"])):
        if r["start_location_id"] != r["end_location_id"]:
            loads.setdefault((r["start_location_id"], ends.get(r["end_location_id"])), []).append(
                {"at": _dt(r["date_issued"]), "m3": float(r["volume"] or 0)})
    out: dict[int, float] = {}
    queue = db.execute(select(Contract, BulkJob).join(BulkJob, BulkJob.id == Contract.job_id).where(
        Contract.start_location_id.in_(starts), Contract.status.in_(FINISHED_EX), Contract.volume_m3 > 0)).unique().all()

    def taken_at(c):
        return c.date_completed or c.date_accepted or c.date_issued
    for c, owner in sorted(queue, key=lambda x: (taken_at(x[0]), x[0].contract_id)):
        need = c.volume_m3
        for load in loads.get(leg(c, owner.dest_system_id), ()):
            if need <= 0:
                break
            if load["m3"] <= 0 or load["at"] < taken_at(c) - EARLY or (owner.delivered_at and load["at"] > owner.delivered_at):
                continue
            part = min(need, load["m3"])
            need, load["m3"] = need - part, load["m3"] - part
        share = 1 - need / c.volume_m3
        if owner.id == job.id and share > 0:
            out[c.contract_id] = 1.0 if share >= FULL else share
    return out
