"""What it really costs to research a blank blueprint original to ME 10 and TE 20.

Level n of either research takes the blueprint's base research time x (M[n] - M[n-1]) / 105,
where M is CCP's cumulative level table. The job fee for the same step is
EIV (one run at ME 0) x the system's research cost index x 2% x the same ratio,
less what the structure and its rigs take off, plus facility tax and the SCC surcharge. ME and TE are
separate jobs, so two free slots run them side by side. Estimates: nothing is started.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.industry import CharacterSkill
from app.models.manufacturing import SdeActivity, SdeProduct, SdeType
from app.services import mfg, mfg_calc as calc

LEVELS = (0, 105, 250, 595, 1414, 3360, 8000, 19000, 45255, 107700, 256000)
SKILLS = {"Metallurgy": 3409, "Research": 3403, "Advanced Industry": 3388}
ACT = {"me": ("research_material", "researching_material_efficiency"),
       "te": ("research_time", "researching_time_efficiency")}
DEFAULTS = {"metallurgy": 5, "research": 5, "advind": 5, "time_bonus": 0.0, "cost_bonus": 0.0, "tax": 0.0}


@dataclass
class Step:
    level: int            # research level 1..10 (TE shows 2 x level)
    shown: int            # the ME or TE value reached
    seconds: float
    isk: float
    cum_seconds: float = 0.0
    cum_isk: float = 0.0


@dataclass
class Plan:
    me: list[Step] = field(default_factory=list)
    te: list[Step] = field(default_factory=list)


def researchable(db: Session) -> list[tuple[int, str]]:
    """Blueprints that have a research time in the static data, by name."""
    ids = set(db.scalars(select(SdeActivity.blueprint_type_id).where(SdeActivity.activity == "research_material")))
    if not ids:
        return []
    rows = db.execute(select(SdeType.type_id, SdeType.name).where(SdeType.type_id.in_(ids))).all()
    return sorted(((r.type_id, r.name) for r in rows), key=lambda r: r[1])


def base_time(db: Session, bp: int, kind: str) -> int:
    return db.scalar(select(SdeActivity.time).where(SdeActivity.blueprint_type_id == bp,
                                                    SdeActivity.activity == ACT[kind][0])) or 0


def skill_levels(db: Session, char_id: int | None, manual: dict) -> tuple[dict[str, int], str]:
    lv = {"metallurgy": DEFAULTS["metallurgy"], "research": DEFAULTS["research"], "advind": DEFAULTS["advind"]}
    who = "default"
    if char_id:
        got = {s.skill_id: s.active_level or 0 for s in db.scalars(select(CharacterSkill).where(
            CharacterSkill.character_id == char_id, CharacterSkill.skill_id.in_(list(SKILLS.values()))))}
        if got:
            lv = {"metallurgy": got.get(SKILLS["Metallurgy"], 0), "research": got.get(SKILLS["Research"], 0),
                  "advind": got.get(SKILLS["Advanced Industry"], 0)}
            who = "character"
    for k in lv:
        if manual.get(k) is not None:
            lv[k] = max(0, min(5, int(manual[k])))
            who = "manual"
    return lv, who


def steps(base_seconds: float, eiv: float, index: float, mult: float, fee_mult: float,
          cost_bonus: float, tax: float, scc: float, te: bool) -> list[Step]:
    out, cs, ci = [], 0.0, 0.0
    for n in range(1, 11):
        ratio = (LEVELS[n] - LEVELS[n - 1]) / 105
        secs = base_seconds * ratio * mult
        gross = eiv * index * 0.02 * ratio
        isk = gross * (1 - cost_bonus) + eiv * 0.02 * ratio * (tax + scc) / 100
        cs, ci = cs + secs, ci + isk
        out.append(Step(n, 2 * n if te else n, secs, isk, cs, ci))
    return out


def facility(db: Session, hub_name: str | None) -> dict:
    """The hub's pinned research structure: its tax, what it takes off science jobs and the
    system's research cost index. Two things cut a science job's time and fee, and they
    multiply: the structure's own bonus (an Engineering Complex: Raitaru 15% time and 3% ISK,
    Azbel 20% and 4%, Sotiyo 30% and 5%; a Refinery gives none) and its research rigs (times
    the system's security multiplier). `time` and `cost` are the two together, in percent."""
    s = mfg.settings(db)
    hubs = mfg.hub_systems(db)
    hub = {h.name: h for h in hubs}.get(hub_name or s["build_hub"]) or (hubs[0] if hubs else None)
    out = {"hub": hub.name if hub else "", "system_id": hub.system_id if hub else None, "structure": None,
           "hull": "", "tax": 0.0, "time": 0.0, "cost": 0.0, "rig": "none",
           "role_time": 0.0, "role_cost": 0.0, "rig_time": 0.0, "rig_cost": 0.0,
           "band": "", "index": {}, "index_src": {}}
    if hub is None:
        return out
    band = calc.security_band(hub.security, hub.system_id)
    out["band"] = band
    row = mfg.pinned(db, hub.system_id, "research")
    if row is not None:
        t, c = calc.RESEARCH_RIGS.get(row.research_rig or "none", (0.0, 0.0))
        sec = calc.MFG_SEC[band]
        rig_t, rig_c = t * sec, c * sec
        hull = mfg.structure_kind(db, row)
        kind, _me, role_t, role_c = calc.STRUCTURES.get(hull, ("", 0.0, 0.0, 0.0))
        if kind != "engineering":                 # a Refinery's own bonus is for reactions only
            role_t = role_c = 0.0
        out.update(structure=row.name, hull=hull, tax=row.tax or 0.0, rig=row.research_rig or "none",
                   role_time=role_t * 100, role_cost=role_c * 100, rig_time=rig_t * 100, rig_cost=rig_c * 100,
                   time=(1 - (1 - role_t) * (1 - rig_t)) * 100, cost=(1 - (1 - role_c) * (1 - rig_c)) * 100)
    for k in ACT:
        out["index"][k], out["index_src"][k] = mfg.cost_index(db, hub.system_id, ACT[k][1])
    return out


def evaluate(db: Session, bp: int, char_id: int | None = None, manual: dict | None = None,
             price: float = 0.0, time_bonus: float | None = None, cost_bonus: float | None = None,
             tax: float | None = None, index_pct: float | None = None, hub: str | None = None) -> dict | None:
    """time_bonus / cost_bonus / tax / index_pct left as None come from the hub's pinned
    research structure (and ESI); a number replaces them."""
    manual = manual or {}
    bt = {k: base_time(db, bp, k) for k in ACT}
    if not bt["me"] and not bt["te"]:
        return None
    lv, who = skill_levels(db, char_id, manual)
    prod = db.scalar(select(SdeProduct.type_id).where(SdeProduct.blueprint_type_id == bp,
                                                      SdeProduct.activity == "manufacturing"))
    rec = mfg.recipes(db).get(prod) if prod else None
    adjusted = mfg.adjusted_prices(db, set(rec.materials) if rec else set())
    eiv = calc.eiv(rec.materials, 1, adjusted) if rec else 0.0
    fac = facility(db, hub)
    time_bonus = fac["time"] if time_bonus is None else time_bonus
    cost_bonus = fac["cost"] if cost_bonus is None else cost_bonus
    tax = fac["tax"] if tax is None else tax
    idx = {k: (index_pct / 100 if index_pct is not None else fac["index"].get(k, 0.0)) for k in ACT}
    tb = 1 - time_bonus / 100
    mult = {"me": (1 - 0.05 * lv["metallurgy"]) * (1 - 0.03 * lv["advind"]) * tb,
            "te": (1 - 0.05 * lv["research"]) * (1 - 0.03 * lv["advind"]) * tb}
    plan = Plan(
        me=steps(bt["me"], eiv, idx["me"], mult["me"], 1, cost_bonus / 100, tax, calc.SCC_SURCHARGE, False),
        te=steps(bt["te"], eiv, idx["te"], mult["te"], 1, cost_bonus / 100, tax, calc.SCC_SURCHARGE, True))
    me_s, te_s = plan.me[-1].cum_seconds, plan.te[-1].cum_seconds
    fees = plan.me[-1].cum_isk + plan.te[-1].cum_isk
    name = db.scalar(select(SdeType.name).where(SdeType.type_id == bp)) or str(bp)
    return {"name": name, "plan": plan, "skills": lv, "source": who, "eiv": eiv, "index": idx, "fac": fac,
            "time_bonus": time_bonus, "cost_bonus": cost_bonus, "tax": tax,
            "me_s": me_s, "te_s": te_s, "parallel_s": max(me_s, te_s), "serial_s": me_s + te_s,
            "fees": fees, "price": price, "total": fees + price,
            "no_eiv": eiv <= 0, "no_index": not any(idx.values())}
