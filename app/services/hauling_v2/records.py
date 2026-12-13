"""Hauling v2 customer records: what each character (and their corp) has had hauled.

Built from what is already stored: courier contracts, bulk jobs, the frozen price snapshots
(fuel and profit as they stood when a job finished), quotes asked on Discord and the
private credit ledger. Nothing here is recalculated from today's prices.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import BulkJob, Contract, Customer, HaulCreditEntry, HaulDiscordUser, HaulGroupMember, HaulPriceSnapshot
from app.models.couriers import OPEN_STATUSES
from app.services.customers import FINISHED
from app.services.hauling_v2 import customers

OPEN_JOB = ("new", "collecting", "hauling", "partial")
BLANK = {"jobs": 0, "couriers": 0, "bulk": 0, "open": 0, "m3": 0.0, "earned": 0.0, "collateral": 0.0, "in_hand": 0.0,
         "fuel": 0.0, "profit": 0.0, "priced": 0, "quotes": 0, "failed": 0, "last": None}


def _later(a, b):
    return b if a is None or (b is not None and b > a) else a


def _issuers(db: Session) -> tuple[dict[int, int], dict[int, int]]:
    """({contract id: issuer}, {job id: issuer}) for every snapshot that points at one."""
    c = dict(db.execute(select(Contract.contract_id, Contract.issuer_id)).all())
    j = dict(db.execute(select(BulkJob.id, BulkJob.issuer_id)).all())
    return c, j


def _tally(db: Session) -> dict[int, dict]:
    """{character id: figures}. A job counts once it is delivered; open work is 'in hand'."""
    out: dict[int, dict] = {}
    row = lambda cid: out.setdefault(cid, dict(BLANK))  # noqa: E731
    for c in db.scalars(select(Contract).where(Contract.type == "courier")).unique():
        r = row(c.issuer_id)
        r["last"] = _later(r["last"], c.date_completed or c.date_issued)
        if c.status in FINISHED:
            r["jobs"] += 1
            r["couriers"] += 1
            r["m3"] += c.volume_m3 or 0.0
            r["earned"] += c.reward_isk or 0.0
            r["collateral"] += c.collateral_isk or 0.0
        elif c.status in OPEN_STATUSES:
            r["open"] += 1
            if c.status == "in_progress":
                r["in_hand"] += c.collateral_isk or 0.0
        elif c.status == "failed":
            r["failed"] += 1
    for j in db.scalars(select(BulkJob)):
        r = row(j.issuer_id)
        r["last"] = _later(r["last"], j.last_issued_at)
        if j.status in ("delivered", "closed"):
            r["jobs"] += 1
            r["bulk"] += 1
            r["m3"] += j.m3
            r["earned"] += j.earned_isk
            r["collateral"] += sum(c.value_isk or 0.0 for c in j.live)
        else:
            r["open"] += 1
            r["in_hand"] += j.exposure_isk
    by_contract, by_job = _issuers(db)
    linked = {u.character_id: u.discord_name for u in db.scalars(select(HaulDiscordUser)) if u.character_id}
    for s in db.scalars(select(HaulPriceSnapshot)):
        if s.source == "job":
            cid = by_contract.get(s.contract_id) if s.contract_id else by_job.get(s.job_id)
            if cid is None:
                continue
            r = row(cid)
            r["fuel"] += s.fuel
            r["profit"] += s.price - s.fuel
            r["priced"] += 1
        elif s.source == "quote":
            for cid, name in linked.items():
                if name and s.label.endswith(f"Discord {name}"):
                    row(cid)["quotes"] += 1
    return out


def rows(db: Session) -> list[dict]:
    """One row per customer with anything on record, most earned first."""
    tally = _tally(db)
    if not tally:
        return []
    people = {c.character_id: c for c in db.scalars(select(Customer).where(Customer.character_id.in_(list(tally))))}
    out = []
    for cid, r in tally.items():
        cust = people.get(cid)
        if cust is None or not (r["jobs"] or r["open"] or r["quotes"]):
            continue
        group = customers.group_of(db, "character", cid, cust.corporation_id)
        out.append({**r, "id": cid, "name": cust.name or str(cid), "corp": cust.corporation_name or "",
                    "corp_id": cust.corporation_id, "group": group, "customer": cust,
                    "margin": r["profit"] / (r["profit"] + r["fuel"]) if r["priced"] and (r["profit"] + r["fuel"]) else None})
    out = _roll_alt_corps(db, out)
    out.sort(key=lambda r: (-r["earned"], -r["jobs"], r["name"]))
    return out


SUMMED = ("jobs", "couriers", "bulk", "open", "m3", "earned", "collateral", "in_hand", "fuel", "profit", "priced", "quotes", "failed")


def _margin(r: dict) -> float | None:
    return r["profit"] / (r["profit"] + r["fuel"]) if r["priced"] and (r["profit"] + r["fuel"]) else None


def alt_corps(db: Session) -> dict[int, HaulGroupMember]:
    """{corp id: its link}: the alt corps you approved and put under someone's main."""
    return {m.entity_id: m for m in db.scalars(select(HaulGroupMember).where(HaulGroupMember.kind == "corporation"))}


def _main_of(group) -> str:
    chars = [m for m in group.members if m.kind == "character"]
    head = next((m for m in chars if m.is_head), chars[0] if chars else None)
    return (head.name or "") if head else ""


def _roll_alt_corps(db: Session, found: list[dict]) -> list[dict]:
    """The pilots of an approved alt corp are one row, under the corp's name. Everyone else
    (a main in their own corp, say) stays a row of their own."""
    links = alt_corps(db)
    out, rolled = [], {}
    for r in found:
        link = links.get(r["corp_id"]) if r["corp_id"] else None
        if link is None:
            out.append(r)
            continue
        c = rolled.get(link.entity_id)
        if c is None:
            name = link.name or r["corp"] or f"Corp {link.entity_id}"
            c = rolled[link.entity_id] = {**BLANK, "id": f"corp-{link.entity_id}", "name": name, "corp": name,
                                          "corp_id": link.entity_id, "group": link.group, "customer": None,
                                          "pilots": 0, "main": _main_of(link.group)}
            out.append(c)
        c["pilots"] += 1
        for k in SUMMED:
            c[k] += r[k]
        c["last"] = _later(c["last"], r["last"])
    for c in rolled.values():
        c["margin"] = _margin(c)
    return out


def corps(found: list[dict]) -> list[dict]:
    """The same figures rolled up by corporation."""
    out: dict[str, dict] = {}
    for r in found:
        key = r["corp"] or r["name"]
        c = out.setdefault(key, {**BLANK, "corp": key, "members": 0})
        c["members"] += r.get("pilots", 1)
        for k in SUMMED:
            c[k] += r[k]
    return sorted(out.values(), key=lambda c: (-c["earned"], c["corp"]))


def _jobs(db: Session, ids: list[int]) -> list[dict]:
    """Every courier contract and bulk job these characters sent, newest first."""
    snaps: dict[tuple[str, int], HaulPriceSnapshot] = {}
    for s in db.scalars(select(HaulPriceSnapshot).where(HaulPriceSnapshot.source == "job").order_by(HaulPriceSnapshot.id)):
        snaps[("c", s.contract_id) if s.contract_id else ("j", s.job_id)] = s
    jobs = []
    for c in db.scalars(select(Contract).where(Contract.issuer_id.in_(ids), Contract.type == "courier")).unique():
        s = snaps.get(("c", c.contract_id))
        a, b = (c.start_location.system_name if c.start_location else "?"), (c.end_location.system_name if c.end_location else "?")
        jobs.append({"at": c.date_completed or c.date_issued, "kind": "courier", "what": f"{a} → {b}", "status": c.status,
                     "m3": c.volume_m3 or 0.0, "paid": c.reward_isk or 0.0, "collateral": c.collateral_isk or 0.0,
                     "fuel": s.fuel if s else None, "profit": (s.price - s.fuel) if s else None,
                     "href": f"/contracts/{c.contract_id}", "by": c.issuer_id})
    for j in db.scalars(select(BulkJob).where(BulkJob.issuer_id.in_(ids))):
        s = snaps.get(("j", j.id))
        jobs.append({"at": j.last_issued_at, "kind": "bulk", "what": f"{j.title or j.requester} · {j.code}", "status": j.status,
                     "m3": j.m3, "paid": j.earned_isk, "collateral": sum(c.value_isk or 0.0 for c in j.live),
                     "fuel": s.fuel if s else None, "profit": (s.price - s.fuel) if s else None,
                     "href": f"/contracts/bulk/{j.id}", "by": j.issuer_id})
    jobs.sort(key=lambda r: r["at"], reverse=True)
    return jobs


def _credit(db: Session, group) -> dict | None:
    credit = {"saved": 0.0, "refunded": 0.0, "runs": 0}
    if group is not None:
        for e in db.scalars(select(HaulCreditEntry).where(HaulCreditEntry.group_id == group.id)):
            if e.kind == "refunded":
                credit["refunded"] += e.amount or 0.0
            else:
                credit["saved"] += e.fuel_saved or 0.0
                credit["runs"] += 1
    return credit if credit["runs"] or credit["refunded"] else None


def record(db: Session, character_id: int) -> dict | None:
    """Everything on one customer: the figures, and each job with what it paid and cost."""
    cust = db.get(Customer, character_id)
    if cust is None:
        return None
    figures = _tally(db).get(character_id, dict(BLANK))
    jobs = _jobs(db, [character_id])
    group = customers.group_of(db, "character", character_id, cust.corporation_id)
    accounts = list(db.scalars(select(HaulDiscordUser).where(HaulDiscordUser.character_id == character_id)))
    return {"customer": cust, "group": group, "figures": figures, "accounts": accounts, "jobs": jobs[:60], "more": max(0, len(jobs) - 60),
            "credit": _credit(db, group), "margin": _margin(figures)}


def corp_record(db: Session, corp_id: int) -> dict | None:
    """An approved alt corp as one customer: its pilots' figures added up and all their jobs."""
    link = alt_corps(db).get(corp_id)
    if link is None:
        return None
    pilots = list(db.scalars(select(Customer).where(Customer.corporation_id == corp_id).order_by(Customer.name)))
    tally = _tally(db)
    figures = dict(BLANK)
    for p in pilots:
        f = tally.get(p.character_id)
        if f:
            for k in SUMMED:
                figures[k] += f[k]
            figures["last"] = _later(figures["last"], f["last"])
    names = {p.character_id: p.name or str(p.character_id) for p in pilots}
    jobs = _jobs(db, list(names)) if names else []
    for j in jobs:
        j["by"] = names.get(j["by"], "")
    return {"corp_id": corp_id, "name": link.name or (pilots[0].corporation_name if pilots else "") or f"Corp {corp_id}",
            "main": _main_of(link.group), "group": link.group, "pilots": pilots, "figures": figures,
            "jobs": jobs[:60], "more": max(0, len(jobs) - 60), "credit": _credit(db, link.group), "margin": _margin(figures)}
