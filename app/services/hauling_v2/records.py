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


def row_ids(db: Session) -> tuple[dict[int, object], dict[int, object]]:
    """({contract id: customer row id}, {job id: customer row id}): which Customers row a job
    belongs to, a character id or "corp-<id>"."""
    def key(payer):
        return f"corp-{payer[1]}" if payer[0] == "corp" else payer[1]
    c = {x.contract_id: key(payer_of_contract(x)) for x in db.scalars(select(Contract)).unique()}
    j = {x.id: key(payer_of_job(x)) for x in db.scalars(select(BulkJob))}
    return c, j


def payer_of_contract(c: Contract) -> tuple[str, int]:
    """Who a contract is from, as the game shows it: ("corp", id) when it was issued on the
    corporation's behalf (an alt corp, say), else ("char", the character who issued it)."""
    if c.for_corporation and c.issuer_corp_id:
        return "corp", c.issuer_corp_id
    return "char", c.issuer_id


def payer_of_job(j: BulkJob) -> tuple[str, int]:
    corp = next((x.issuer_corp_id for x in j.contracts if x.for_corporation and x.issuer_corp_id), None)
    return ("corp", corp) if corp else ("char", j.issuer_id)


def _tally(db: Session) -> dict[tuple[str, int], dict]:
    """{payer: figures}, a payer being the corporation a contract was issued for, or the
    character when it was personal; "via" holds the characters who sent a corp's contracts.
    A job counts once it is delivered; open work is 'in hand'."""
    out: dict[tuple[str, int], dict] = {}

    def row(key):
        return out.setdefault(key, {**BLANK, "via": set()})
    by_contract, by_job = {}, {}
    for c in db.scalars(select(Contract).where(Contract.type == "courier")).unique():
        key = by_contract[c.contract_id] = payer_of_contract(c)
        r = row(key)
        r["via"].add(c.issuer_id)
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
        key = by_job[j.id] = payer_of_job(j)
        r = row(key)
        r["via"].add(j.issuer_id)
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
    linked = {u.character_id: u.discord_name for u in db.scalars(select(HaulDiscordUser)) if u.character_id}
    quotes: dict[int, int] = {}
    for s in db.scalars(select(HaulPriceSnapshot)):
        if s.source == "job":
            key = by_contract.get(s.contract_id) if s.contract_id else by_job.get(s.job_id)
            if key is None:
                continue
            r = row(key)
            r["fuel"] += s.fuel
            r["profit"] += s.price - s.fuel
            r["priced"] += 1
        elif s.source == "quote":
            for cid, name in linked.items():
                if name and s.label.endswith(f"Discord {name}"):
                    quotes[cid] = quotes.get(cid, 0) + 1
    for (kind, ident), r in out.items():                 # a character's quotes, on whatever they're a customer as
        r["quotes"] = quotes.get(ident, 0) if kind == "char" else sum(quotes.get(v, 0) for v in r["via"])
    return out


def _corp_name(db: Session, corp_id: int) -> str:
    from app.models import EntityName
    link = alt_corps(db).get(corp_id)
    if link is not None and link.name:
        return link.name
    name = db.scalar(select(Customer.corporation_name).where(Customer.corporation_id == corp_id,
                                                             Customer.corporation_name.is_not(None)).limit(1))
    if name:
        return name
    row = db.get(EntityName, corp_id)
    return row.name if row else f"Corporation {corp_id}"


def rows(db: Session) -> list[dict]:
    """One row per actual customer, most earned first: the corporation when its contracts
    were issued on the corp's behalf (with the characters who sent them), else the character
    who contracted personally. Only customers with a haul, done or under way: someone who
    has only asked for quotes isn't one yet."""
    tally = _tally(db)
    if not tally:
        return []
    ids = {i for (_k, i), r in tally.items()} | {v for r in tally.values() for v in r["via"]}
    people = {c.character_id: c for c in db.scalars(select(Customer).where(Customer.character_id.in_(list(ids))))}
    out = []
    for (kind, ident), r in tally.items():
        if not (r["jobs"] or r["open"]):
            continue
        via = sorted((people[v].name or str(v)) for v in r["via"] if v in people)
        if kind == "corp":
            out.append({**r, "kind": "corp", "id": f"corp-{ident}", "name": _corp_name(db, ident), "corp": "",
                        "corp_id": ident, "group": customers.group_of(db, "corporation", ident), "customer": None,
                        "via_names": via, "margin": _margin(r)})
            continue
        cust = people.get(ident)
        if cust is None:
            continue
        out.append({**r, "kind": "char", "id": ident, "name": cust.name or str(ident), "corp": cust.corporation_name or "",
                    "corp_id": cust.corporation_id, "group": customers.group_of(db, "character", ident, cust.corporation_id),
                    "customer": cust, "via_names": [], "margin": _margin(r)})
    out = _one_per_client(out)
    out.sort(key=lambda r: (-r["earned"], -r["jobs"], r["name"]))
    return out


def _one_per_client(found: list[dict]) -> list[dict]:
    """A client is one row. A pilot's alts and their alt corp are linked as one customer on the
    Customers page; contracts sent personally by one of them and contracts sent for the corp
    were listed apart. Rows of the same customer are added up into one: named for the
    customer (its alt corp's row, when it has one), with every sender beside it. "ids" holds
    the rows it stands for, so a job still finds its customer."""
    merged: dict[tuple, dict] = {}
    for r in found:
        g = r.get("group")
        key = ("g", g.id) if g is not None else ("r", r["id"])
        m = merged.get(key)
        if m is None:
            merged[key] = {**r, "ids": [r["id"]], "via_names": sorted(set(r["via_names"]) | ({r["name"]} if r["kind"] == "char" and g is not None else set()))}
            continue
        for k, v in BLANK.items():
            if k == "last":
                m[k] = _later(m[k], r[k])
            else:
                m[k] = m[k] + r[k]
        m["ids"].append(r["id"])
        m["via_names"] = sorted(set(m["via_names"]) | set(r["via_names"]) | ({r["name"]} if r["kind"] == "char" else set()))
        if r["kind"] == "corp" and m["kind"] != "corp":          # the alt corp's row is the client's face
            for k in ("kind", "id", "name", "corp", "corp_id", "customer"):
                m[k] = r[k]
        m["margin"] = _margin(m)
    for (kind, _i), m in merged.items():
        g = m.get("group")
        if kind == "g" and len(m["ids"]) > 1 and g is not None and getattr(g, "name", None):
            m["name"] = g.name                                    # the name you gave the customer
    return list(merged.values())


SUMMED = ("jobs", "couriers", "bulk", "open", "m3", "earned", "collateral", "in_hand", "fuel", "profit", "priced", "quotes", "failed")


def _margin(r: dict) -> float | None:
    return r["profit"] / (r["profit"] + r["fuel"]) if r["priced"] and (r["profit"] + r["fuel"]) else None


def alt_corps(db: Session) -> dict[int, HaulGroupMember]:
    """{corp id: its link}: the alt corps you approved and put under someone's main."""
    return {m.entity_id: m for m in db.scalars(select(HaulGroupMember).where(HaulGroupMember.kind == "corporation"))}


def _main_of(group) -> str:
    if group is None:
        return ""
    chars = [m for m in group.members if m.kind == "character"]
    head = next((m for m in chars if m.is_head), chars[0] if chars else None)
    return (head.name or "") if head else ""


def _jobs(db: Session, ids: list[int], payer: tuple[str, int] | None = None, *, corp_id: int | None = None) -> list[dict]:
    """Every courier contract and bulk job these characters sent, newest first; with `payer`,
    only those that customer paid for (a corp's, or a character's personal ones). With
    `corp_id` (and no `ids`), every one sent from inside that corporation: on its behalf or
    personally by a character in it."""
    snaps: dict[tuple[str, int], HaulPriceSnapshot] = {}
    for s in db.scalars(select(HaulPriceSnapshot).where(HaulPriceSnapshot.source == "job").order_by(HaulPriceSnapshot.id)):
        snaps[("c", s.contract_id) if s.contract_id else ("j", s.job_id)] = s
    jobs = []
    who = Contract.issuer_corp_id == corp_id if corp_id is not None else Contract.issuer_id.in_(ids)
    for c in db.scalars(select(Contract).where(who, Contract.type == "courier")).unique():
        if payer is not None and payer_of_contract(c) != payer:
            continue
        s = snaps.get(("c", c.contract_id))
        a, b = (c.start_location.system_name if c.start_location else "?"), (c.end_location.system_name if c.end_location else "?")
        jobs.append({"at": c.date_completed or c.date_issued, "kind": "courier", "what": f"{a} → {b}", "status": c.status,
                     "m3": c.volume_m3 or 0.0, "paid": c.reward_isk or 0.0, "collateral": c.collateral_isk or 0.0,
                     "fuel": s.fuel if s else None, "profit": (s.price - s.fuel) if s else None,
                     "href": f"/contracts/{c.contract_id}", "by": c.issuer_id})
    for j in db.scalars(select(BulkJob).where(BulkJob.issuer_id.in_(ids)) if corp_id is None else select(BulkJob)):
        if payer is not None and payer_of_job(j) != payer:
            continue
        if corp_id is not None and not any(x.issuer_corp_id == corp_id for x in j.contracts):
            continue
        s = snaps.get(("j", j.id))
        jobs.append({"at": j.last_issued_at, "kind": "bulk", "what": f"{j.title or j.requester} · {j.code}", "status": j.status,
                     "m3": j.m3, "paid": j.earned_isk, "collateral": sum(c.value_isk or 0.0 for c in j.live),
                     "fuel": s.fuel if s else None, "profit": (s.price - s.fuel) if s else None,
                     "href": f"/contracts/bulk/{j.id}", "by": j.issuer_id, "obj": j})
    jobs.sort(key=lambda r: r["at"], reverse=True)
    return jobs


def counted(db: Session, group_ids: set[int]) -> list[dict]:
    """Hauls done by hand for these customer records (a saved simulation counted for them):
    finished, at what they paid, in the same shape as _jobs' rows."""
    import json
    from datetime import datetime
    if not group_ids:
        return []
    out = []
    for snap in db.scalars(select(HaulPriceSnapshot).where(HaulPriceSnapshot.source == "quote",
                                                           HaulPriceSnapshot.data.contains('"counted"'))):
        try:
            data = json.loads(snap.data or "{}")
        except ValueError:
            continue
        c, sim = data.get("counted") or {}, data.get("sim") or {}
        if c.get("gid") not in group_ids:
            continue
        kind = sim.get("kind") or snap.kind or "bulk"
        try:
            at = datetime.fromisoformat(c.get("at")) if c.get("at") else snap.created_at
        except ValueError:
            at = snap.created_at
        out.append({"at": at, "kind": kind, "what": sim.get("name") or snap.label, "status": "finished" if kind == "courier" else "closed",
                    "m3": float(sim.get("m3") or 0.0), "paid": float(c.get("paid") or 0.0),
                    "collateral": float(sim.get("collateral") or 0.0), "fuel": snap.fuel,
                    "profit": float(c.get("paid") or 0.0) - (snap.fuel or 0.0),
                    "href": f"/hauling-v2/ledger#sim{snap.id}", "by": None, "manual": True, "sim_id": snap.id,
                    "gid": c.get("gid")})
    return out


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
    """Everything one character contracted personally: the figures, and each job with what it
    paid and cost. (What they sent for a corporation is on that corporation's record.)"""
    cust = db.get(Customer, character_id)
    if cust is None:
        return None
    figures = _tally(db).get(("char", character_id)) or {**BLANK, "via": set()}
    jobs = _jobs(db, [character_id], ("char", character_id))
    group = customers.group_of(db, "character", character_id, cust.corporation_id)
    accounts = list(db.scalars(select(HaulDiscordUser).where(HaulDiscordUser.character_id == character_id)))
    return {"customer": cust, "group": group, "figures": figures, "accounts": accounts, "jobs": jobs[:60], "more": max(0, len(jobs) - 60),
            "credit": _credit(db, group), "margin": _margin(figures)}


def corp_record(db: Session, corp_id: int) -> dict | None:
    """A corporation as one customer: what was contracted on its behalf, who sent it, and each job."""
    figures = _tally(db).get(("corp", corp_id))
    link = alt_corps(db).get(corp_id)
    if figures is None and link is None:
        return None
    figures = figures or {**BLANK, "via": set()}
    pilots = list(db.scalars(select(Customer).where(Customer.character_id.in_(list(figures["via"]))).order_by(Customer.name))) \
        if figures["via"] else []
    names = {p.character_id: p.name or str(p.character_id) for p in pilots}
    jobs = _jobs(db, list(names), ("corp", corp_id)) if names else []
    for j in jobs:
        j["by"] = names.get(j["by"], "")
    group = customers.group_of(db, "corporation", corp_id)
    return {"corp_id": corp_id, "name": _corp_name(db, corp_id), "main": _main_of(group), "group": group,
            "pilots": pilots, "figures": figures, "jobs": jobs[:60], "more": max(0, len(jobs) - 60),
            "credit": _credit(db, group), "margin": _margin(figures)}
