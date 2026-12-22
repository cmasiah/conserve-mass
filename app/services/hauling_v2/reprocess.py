"""Reprocessing jobs: a bulk job whose loot is hauled to the drop-off, reprocessed there, and
given back as what it reprocesses into (minerals), optionally after a freighter move in the
same system to the output station (the Sotiyo).

- `expected`: what the job's items should come back as, from CCP's reprocessing tables
  (per portion), at the ore yield for ore and the item yield for everything else. Part of a
  portion left over, and anything that doesn't reprocess, goes back as it is.
- The return check (hauls.verify) compares the returns with this instead of the loot, so
  the loot is never owed and the minerals are never "extra".
- The price adds the in-system move of the output's m³ at the in-system rate when the job
  moves it (no fee for the reprocessing itself).
"""
from __future__ import annotations

from math import floor

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import BulkJob, ContractItem, Location, WalletJournal
from app.models.manufacturing import SdeType, SdeTypeMaterial

ORE_CATEGORY = 25          # Asteroid: ore, ice, moon ore, compressed or not
TAX_REF = "reprocessing_tax"   # the wallet journal line EVE writes when you reprocess


def find_station(db: Session, text: str) -> Location | None:
    """A station or structure by its name or part of it, ignoring case. An exact name wins;
    a name in brackets after it (the owner, as EVE sometimes shows it) is ignored."""
    text = (text or "").strip()
    if not text:
        return None
    exact = db.scalar(select(Location).where(func.lower(Location.name) == text.lower()).limit(1))
    if exact is not None:
        return exact
    for t in (text, text.split(" (")[0].strip()):
        loc = db.scalar(select(Location).where(func.lower(Location.name).contains(t.lower()))
                        .order_by(func.length(Location.name), Location.name).limit(1))
        if loc is not None:
            return loc
    return None


def output_station(db: Session, s) -> Location | None:
    """The output station named in Setup, or None."""
    return find_station(db, s.reprocess_station or "")


def job_items(db: Session, job: BulkJob) -> dict[int, int]:
    """Every unit the job's live contracts hand over, by type."""
    ids = [c.contract_id for c in job.live]
    got: dict[int, int] = {}
    if not ids:
        return got
    for tid, qty in db.execute(select(ContractItem.type_id, func.sum(ContractItem.quantity))
                               .where(ContractItem.contract_id.in_(ids), ContractItem.is_included.is_(True))
                               .group_by(ContractItem.type_id)):
        got[tid] = int(qty or 0)
    return got


def expected(db: Session, items: dict[int, int], s) -> dict[int, int]:
    """{type: units} the items reprocess into at the Setup yields. Leftovers of a portion,
    and items with nothing to reprocess into, come back as they are."""
    if not items:
        return {}
    types = {t.type_id: t for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(items)))}
    mats: dict[int, list[tuple[int, int]]] = {}
    for r in db.scalars(select(SdeTypeMaterial).where(SdeTypeMaterial.type_id.in_(items))):
        mats.setdefault(r.type_id, []).append((r.material_type_id, r.quantity))
    out: dict[int, int] = {}
    for tid, qty in items.items():
        t = types.get(tid)
        recipe = mats.get(tid)
        if t is None or not recipe:
            out[tid] = out.get(tid, 0) + qty                 # nothing to reprocess it into
            continue
        portion = max(1, t.portion_size or 1)
        runs, left = divmod(qty, portion)
        rate = s.reprocess_ore_yield if t.category_id == ORE_CATEGORY else s.reprocess_item_yield
        for mid, per in recipe:
            got = floor(runs * per * rate)
            if got:
                out[mid] = out.get(mid, 0) + got
        if left:
            out[tid] = out.get(tid, 0) + left                # part of a portion stays as it is
    return out


def slack(db: Session, job: BulkJob) -> dict[int, int]:
    """{mineral: units} a return may come up short by rounding alone. EVE rounds each stack
    you reprocess down on its own, while the expected figure rounds each item type once, so
    every stack that gives a mineral can cost one unit of it."""
    stacks: dict[int, int] = {}
    for c in job.live:
        for it in c.items:
            if it.is_included:
                stacks[it.type_id] = stacks.get(it.type_id, 0) + 1
    if not stacks:
        return {}
    out: dict[int, int] = {}
    for r in db.scalars(select(SdeTypeMaterial).where(SdeTypeMaterial.type_id.in_(stacks))):
        out[r.material_type_id] = out.get(r.material_type_id, 0) + stacks[r.type_id]
    return out


def unit_m3(db: Session, type_ids) -> dict[int, float]:
    """Packaged m³ per unit (ESI's when known, else the static data)."""
    from app.services.bulk_plan import VOLUMES_KEY
    from app.services.jump import _get_json
    vols = {int(k): float(v) for k, v in (_get_json(db, VOLUMES_KEY, {}) or {}).items() if v}
    want = set(type_ids)
    out = {t: vols[t] for t in want if t in vols}
    rest = want - set(out)
    if rest:
        for t, p, v in db.execute(select(SdeType.type_id, SdeType.packaged_volume, SdeType.volume)
                                  .where(SdeType.type_id.in_(rest))):
            out[t] = float(p or v or 0.0)
    return out


def plan(db: Session, job: BulkJob, s=None) -> dict | None:
    """What a reprocessing job gives back: {"items", "expected" {type: units}, "m3", "move"
    (the output station's name when the minerals are moved there first, else None),
    "ready" (CCP's reprocessing data is loaded)}. None for an ordinary job."""
    if not job.reprocess:
        return None
    from app.services.hauling_v2 import pricing
    s = s or pricing.load_settings(db)
    items = job_items(db, job)
    exp = expected(db, items, s)
    vol = unit_m3(db, exp)
    station = output_station(db, s) if job.reprocess_move else None
    ready = (db.scalar(select(func.count(func.distinct(SdeTypeMaterial.type_id)))) or 0) > 1000   # not just the alchemy rows
    return {"items": items, "expected": exp, "m3": sum(n * vol.get(t, 0.0) for t, n in exp.items()),
            "move": station.name if station is not None else None, "ready": ready}


# ------------------------------------------------------------------ the reprocessing tax
# What reprocessing cost is in the wallet journal, to the ISK: those lines are the job's own,
# carried back to the customer in its price. A line is claimed by itself when exactly one open
# reprocessing job was waiting for it (after its contracts were issued, before its first
# return); otherwise you add it on the job. Until one is there, the price uses an estimate.

def _held(job: BulkJob) -> tuple[list[int], bool]:
    """(journal line ids, set by hand) of a job."""
    raw = job.reprocess_taxes or ""
    manual = raw.startswith("!")
    return [int(x) for x in raw.lstrip("!").split(",") if x.strip().isdigit()], manual


def _keep(job: BulkJob, ids: list[int], manual: bool) -> None:
    job.reprocess_taxes = ("!" if manual else "") + ",".join(str(i) for i in dict.fromkeys(ids))


def window(job: BulkJob):
    """When its reprocessing was paid: from its contracts being issued to its first return."""
    from app.services.hauls import RETURN_FAILED
    back = [r.date_issued for r in job.returns if r.date_issued and (r.status or "") not in RETURN_FAILED]
    return job.first_issued_at, (min(back) if back else utcnow())


def _claimed(db: Session) -> set[int]:
    got: set[int] = set()
    for raw in db.scalars(select(BulkJob.reprocess_taxes).where(BulkJob.reprocess_taxes != "")):
        got |= {int(x) for x in (raw or "").lstrip("!").split(",") if x.strip().isdigit()}
    return got


def _lines(db: Session, ids) -> list[WalletJournal]:
    if not ids:
        return []
    seen, out = set(), []
    for ln in db.scalars(select(WalletJournal).where(WalletJournal.id.in_(list(ids)), WalletJournal.ref_type == TAX_REF)
                         .order_by(WalletJournal.date)):
        if ln.id not in seen:                       # the same line read from two wallets once
            seen.add(ln.id)
            out.append(ln)
    return out


def taxes(db: Session, job: BulkJob) -> list[WalletJournal]:
    """The tax lines this job carries."""
    return _lines(db, _held(job)[0])


def candidates(db: Session, job: BulkJob) -> list[WalletJournal]:
    """Reprocessing tax nobody has claimed, paid while this job was waiting for it."""
    start, end = window(job)
    if start is None:
        return []
    taken = _claimed(db)
    q = select(WalletJournal).where(WalletJournal.ref_type == TAX_REF, WalletJournal.date >= start,
                                    WalletJournal.date <= end).order_by(WalletJournal.date)
    seen, out = set(), []
    for ln in db.scalars(q):
        if ln.id not in taken and ln.id not in seen:
            seen.add(ln.id)
            out.append(ln)
    return out


def claim_taxes(db: Session) -> int:
    """Put each unclaimed tax line on the one open reprocessing job it can belong to (several
    could: it waits for you to add it). Jobs you set by hand are left alone. Returns how many."""
    from app.services.hauls import OPEN
    jobs = [j for j in db.scalars(select(BulkJob).where(BulkJob.reprocess.is_(True),
                                                        BulkJob.status.in_(OPEN + ("delivered",))))
            if not _held(j)[1] and j.first_issued_at is not None]
    if not jobs:
        return 0
    spans = {j.id: window(j) for j in jobs}
    taken, n = _claimed(db), 0
    first = min(a for a, _b in spans.values())
    for ln in db.scalars(select(WalletJournal).where(WalletJournal.ref_type == TAX_REF, WalletJournal.date >= first)
                         .order_by(WalletJournal.date)):
        if ln.id in taken:
            continue
        fits = [j for j in jobs if spans[j.id][0] <= ln.date <= spans[j.id][1]]
        if len(fits) == 1:
            ids, manual = _held(fits[0])
            _keep(fits[0], ids + [ln.id], manual)
            taken.add(ln.id)
            n += 1
    if n:
        db.flush()
    return n


def set_tax(db: Session, job: BulkJob, line_id: int, on: bool) -> None:
    """Add or take off a tax line by hand; from then on the job is yours to keep right."""
    ids, _manual = _held(job)
    ids = ids + [line_id] if on else [i for i in ids if i != line_id]
    _keep(job, ids, True)
    db.flush()


def tax_total(db: Session, job: BulkJob) -> float:
    """ISK paid in reprocessing tax for this job (journal amounts are negative)."""
    return round(sum(-(ln.amount or 0.0) for ln in taxes(db, job)), 2)


def tax_estimate(db: Session, expected_out: dict[int, int], s) -> float:
    """Before it's paid: the Setup tax rate on what comes out, at Jita sell."""
    from app.services import prices
    if not expected_out or not s.reprocess_tax_rate:
        return 0.0
    px = prices.jita_sell(db, set(expected_out))
    return round(s.reprocess_tax_rate * sum(n * px.get(t, 0.0) for t, n in expected_out.items()), 2)
