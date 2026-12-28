"""What the science slots must run before a build's jobs can start: copies made from an
original you hold, and Tech II copies invented from a Tech I blueprint. The slot plan covers
manufacturing and reactions only, so "Finishes in" used to leave this time out.

A build's blueprint coverage says which jobs have no copy to run from. For each of those:
  * you hold the original          -> copy it: base copy time x runs
  * its blueprint comes by invention -> invent it: attempts x the invention time, where the
    attempts are the number that gives enough copies nine times in ten (the average is too
    few half the time), plus a Tech I copy run for every attempt when you hold that original
  * neither                        -> not yours to make (ask the Orchard or buy): not listed

Times use the Science and Advanced Industry levels of your best character with science slots
(level 4 where no skills are synced) and the research structure's own bonus. The lead time
spreads the job time over the science slots that are free, and never goes under the longest
single job."""
from math import ceil, comb

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Blueprint, CharacterSkill, SdeActivity
from app.services import industry, invention_advisor, mfg, research_cost
from app.services import mfg_calc as calc

SCIENCE, ADV_INDUSTRY = 3402, 3388
SURE = 0.9
ASSUMED_LEVEL = 4


def attempts_for(copies: int, chance: float, sure: float = SURE) -> int:
    """The fewest invention attempts that give at least `copies` successes with probability
    `sure`. 13 copies at 49.6%: 27 on average, 33 to be 90% sure."""
    if copies <= 0 or chance <= 0:
        return 0
    if chance >= 1:
        return copies
    n = copies
    while n < copies * 400:
        miss = sum(comb(n, k) * chance ** k * (1 - chance) ** (n - k) for k in range(copies))
        if 1 - miss >= sure:
            return n
        n += 1
    return n


def _levels(db: Session, chars: list) -> tuple[int, int, bool]:
    """(Science, Advanced Industry, assumed) for the character with science slots whose
    levels are best; level 4 each, and assumed, when none has synced skills."""
    ids = [c.character.character_id for c in chars if c.capacity.get("science")]
    best = None
    if ids:
        rows: dict[int, dict[int, int]] = {}
        for s in db.scalars(select(CharacterSkill).where(CharacterSkill.character_id.in_(ids),
                                                         CharacterSkill.skill_id.in_((SCIENCE, ADV_INDUSTRY)))):
            rows.setdefault(s.character_id, {})[s.skill_id] = int(s.active_level or s.trained_level or 0)
        for lv in rows.values():
            pair = (lv.get(SCIENCE, 0), lv.get(ADV_INDUSTRY, 0))
            if best is None or sum(pair) > sum(best):
                best = pair
    if best is None:
        return ASSUMED_LEVEL, ASSUMED_LEVEL, True
    return best[0], best[1], False


def _values(db: Session, items: set[int]) -> dict[int, float]:
    """The estimated value the game charges a science job on: the item's materials for one
    run at CCP's adjusted prices."""
    rec = mfg.recipes(db)
    mats = {m for t in items if t in rec for m in rec[t].materials}
    adjusted = mfg.adjusted_prices(db, mats) if mats else {}
    return {t: calc.eiv(rec[t].materials, 1, adjusted) for t in items if t in rec}


def _copy_rate(db: Session) -> float:
    """What a copy job costs to install as a share of 2% of the estimated value a run: the
    system's copying index, less what the research structure takes off, plus its tax and
    the SCC surcharge. The same sum as an invention job (invention_advisor.job_fee)."""
    fac = research_cost.facility(db, None)
    index = mfg.cost_index(db, fac["system_id"], "copying")[0] if fac["system_id"] else 0.0
    return index * (1 - fac["cost"] / 100) + (fac["tax"] + calc.SCC_SURCHARGE) / 100


def plan(db: Session, res) -> dict:
    """{rows, seconds (lead time), job_seconds (all jobs added up), longest, slots: {free,
    total}, assumed (skills were guessed), sci, adv, fees}. rows: {kind: 'copy' | 'invent',
    name, type_id, blueprint_type_id, copies, runs, seconds, each, fee (what the jobs cost to
    install), and for invention: chance, decryptor, attempts_avg, attempts, t1: {state, runs,
    seconds}}. The fees are shown, not added to the build's cost: an invented copy's cost a
    run already carries its invention fee, and a copy of your own original was never priced."""
    need = [d for d in (res.coverage or []) if d.get("activity") == "manufacturing" and not d.get("bpo_planned")
            and d.get("uncovered")]
    chars = industry.character_overview(db)
    free = sum(c.free("science") for c in chars)
    total = sum(c.capacity.get("science", 0) for c in chars)
    out = {"rows": [], "seconds": 0.0, "job_seconds": 0.0, "longest": 0.0, "slots": {"free": free, "total": total},
           "assumed": False, "sci": 0, "adv": 0, "fees": 0.0}
    if not need:
        return out
    sci, adv, assumed = _levels(db, chars)
    role = float(research_cost.facility(db, None).get("role_time") or 0.0) / 100
    copy_mult = (1 - 0.05 * sci) * (1 - 0.03 * adv) * (1 - role)
    inv_mult = (1 - 0.03 * adv) * (1 - role)
    bps = {d["blueprint_type_id"] for d in need}
    products = {d["products"][0] for d in need if d.get("products")}
    invented = invention_advisor.invented_from(db, products)
    t1s = {t1 for _bp, t1 in invented.values()}
    copy_time = dict(db.execute(select(SdeActivity.blueprint_type_id, SdeActivity.time).where(
        SdeActivity.blueprint_type_id.in_(bps | t1s), SdeActivity.activity == "copying")).all())
    t1_owned: dict[int, list[int]] = {}
    for b in db.scalars(select(Blueprint).where(Blueprint.type_id.in_(t1s))) if t1s else ():
        t1_owned.setdefault(b.type_id, []).append(-1 if not b.is_copy else max(b.runs, 0))
    auto = res.bpc_auto or {}
    value = _values(db, {p for p in products if p is not None})
    copy_rate = _copy_rate(db)
    adjusted_for: dict = {}
    rows = []
    for d in need:
        bp, product = d["blueprint_type_id"], (d["products"][0] if d.get("products") else None)
        jobs = list(d["uncovered"])
        name = res.names.get(product, str(product))
        if d.get("originals"):
            base = float(copy_time.get(bp) or 0)
            rows.append({"kind": "copy", "name": name, "type_id": product, "blueprint_type_id": bp, "copies": len(jobs),
                         "runs": sum(jobs), "each": base * max(jobs) * copy_mult, "seconds": base * sum(jobs) * copy_mult,
                         "timed": bool(base), "fee": value.get(product, 0.0) * 0.02 * copy_rate * sum(jobs)})
            continue
        if product not in invented:
            continue                                   # not yours to make: the Orchard or the market
        t1 = invented[product][1]
        o = auto.get(product)
        if o is None:
            ev = invention_advisor.evaluate(db, t1, bp)
            ch = ev["chosen"] if ev else None
            o = {"chance": ch.chance, "runs": ch.runs, "decryptor": ch.name} if ch else None
        route = invention_advisor.route(db, t1)
        if not o or not o.get("chance") or route is None:
            continue
        copies = ceil(sum(jobs) / max(1, int(o["runs"])))
        tries = attempts_for(copies, float(o["chance"]))
        each = float(route.seconds) * inv_mult
        held = t1_owned.get(t1, [])
        t1_runs = sum(r for r in held if r > 0)
        if any(r == -1 for r in held):
            t1_row = {"state": "original", "runs": tries, "seconds": float(copy_time.get(t1) or 0) * tries * copy_mult}
        elif held:
            t1_row = {"state": "copies", "runs": max(0, tries - t1_runs), "seconds": 0.0}
        else:
            t1_row = {"state": "none", "runs": tries, "seconds": 0.0}
        rows.append({"kind": "invent", "name": name, "type_id": product, "blueprint_type_id": bp, "copies": copies,
                     "runs": sum(jobs), "chance": float(o["chance"]), "decryptor": o.get("decryptor") or "No decryptor",
                     "attempts_avg": ceil(copies / float(o["chance"])), "attempts": tries, "each": each,
                     "seconds": each * tries + t1_row["seconds"], "t1": t1_row, "t1_blueprint": t1, "timed": bool(route.seconds),
                     # an invention job's fee as the Invention page works it out, for every attempt planned
                     "fee": invention_advisor.job_fee(db, product, adjusted_for.setdefault(
                         product, mfg.adjusted_prices(db, set(mfg.recipes(db)[product].materials))
                         if product in mfg.recipes(db) else {}))["fee"] * tries})
    rows.sort(key=lambda r: -r["seconds"])
    job_seconds = sum(r["seconds"] for r in rows)
    longest = max((r["each"] for r in rows), default=0.0)
    out.update(rows=rows, job_seconds=job_seconds, longest=longest, assumed=assumed, sci=sci, adv=adv,
               fees=sum(r["fee"] for r in rows),
               seconds=max(longest, job_seconds / max(1, free or total or 1)) if rows else 0.0)
    return out
