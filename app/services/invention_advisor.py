"""Invention advisor: the odds of an invention, what each decryptor does to them, and what
a successful Tech II copy is worth.

Chance = base x (1 + (science1 + science2) / 30 + encryption / 40) x decryptor multiplier.
An invented copy starts at ME 2 / TE 4 with the product's base runs; a decryptor moves all
three. Everything here is an estimate from current price inputs; nothing is bought or run.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.industry import Blueprint, CharacterSkill
from app.models.manufacturing import (SdeActivity, SdeDecryptor, SdeMaterial, SdeProduct, SdeSkill,
                                      SdeType)
from app.services import mfg, mfg_calc as calc, mfg_supply as supply, prices

BASE_ME, BASE_TE = 2, 4
DEFAULTS = {"science": 4, "encryption": 4, "t1_bpc_cost": 0.0, "basis": "jita"}
BASES = ("jita", "staging")


def chance(base: float, sci1: int, sci2: int, enc: int, dec_mult: float = 1.0) -> float:
    """Success chance of one attempt, capped at 100%."""
    return max(0.0, min(1.0, base * (1 + (sci1 + sci2) / 30 + enc / 40) * dec_mult))


# ------------------------------------------------------------------ the route

@dataclass
class Target:
    blueprint_id: int            # the Tech II blueprint
    item_id: int                 # what it makes
    name: str
    runs: int                    # runs on the invented copy before a decryptor
    base: float                  # base chance
    units_per_run: int = 1


@dataclass
class Route:
    t1_blueprint: int
    name: str                    # T1 blueprint's name
    datacores: dict[int, int]    # type id -> quantity per attempt
    seconds: int                 # invention job time before skills
    targets: list[Target]
    skills: dict[int, int]       # required skill id -> level


def route(db: Session, t1_bp: int) -> Route | None:
    """What inventing from this Tech I blueprint takes and can make; None if it can't be."""
    prods = list(db.scalars(select(SdeProduct).where(
        SdeProduct.blueprint_type_id == t1_bp, SdeProduct.activity == "invention")))
    if not prods:
        return None
    t2_ids = [p.type_id for p in prods]
    made = {p.blueprint_type_id: p for p in db.scalars(select(SdeProduct).where(
        SdeProduct.blueprint_type_id.in_(t2_ids), SdeProduct.activity == "manufacturing"))}
    names = {t.type_id: t.name for t in db.scalars(select(SdeType).where(
        SdeType.type_id.in_(set(t2_ids) | {t1_bp} | {m.type_id for m in made.values()})))}
    targets = []
    for p in prods:
        item = made.get(p.type_id)
        if item is None:
            continue
        targets.append(Target(p.type_id, item.type_id, names.get(item.type_id, f"Type {item.type_id}"),
                              int(p.quantity), float(p.probability or 0), int(item.quantity or 1)))
    if not targets:
        return None
    targets.sort(key=lambda t: t.name)
    mats = {m.type_id: int(m.quantity) for m in db.scalars(select(SdeMaterial).where(
        SdeMaterial.blueprint_type_id == t1_bp, SdeMaterial.activity == "invention"))}
    act = db.scalar(select(SdeActivity.time).where(SdeActivity.blueprint_type_id == t1_bp,
                                                   SdeActivity.activity == "invention"))
    skills = {s.skill_id: s.level for s in db.scalars(select(SdeSkill).where(
        SdeSkill.blueprint_type_id == t1_bp, SdeSkill.activity == "invention"))}
    return Route(t1_bp, names.get(t1_bp, f"Type {t1_bp}"), mats, int(act or 0), targets, skills)


def invention_blueprints(db: Session) -> list[tuple[int, str]]:
    """Every Tech I blueprint that can be invented from, by name."""
    ids = set(db.scalars(select(SdeProduct.blueprint_type_id).where(SdeProduct.activity == "invention")))
    if not ids:
        return []
    rows = db.execute(select(SdeType.type_id, SdeType.name).where(SdeType.type_id.in_(ids))).all()
    return sorted(((r.type_id, r.name) for r in rows), key=lambda r: r[1])


# ------------------------------------------------------------------ skills

@dataclass
class Skills:
    sci1: int
    sci2: int
    enc: int
    source: str                  # "default", "manual" or the character's name
    names: list[str] = field(default_factory=list)   # [science, science, encryption]


def skills_for(db: Session, rt: Route, char_id: int | None = None, manual: dict | None = None) -> Skills:
    """The levels that count: manual overrides first, then the chosen character's trained
    levels, then the configured defaults."""
    names = {t.type_id: t.name for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(rt.skills)))}
    enc_id = next((i for i, n in names.items() if "Encryption" in n), None)
    sci_ids = sorted(i for i in rt.skills if i != enc_id)[:2]
    manual = manual or {}
    lv: dict[int, int] = {}
    who = "default"
    if char_id:
        lv = {s.skill_id: (s.active_level or 0) for s in db.scalars(select(CharacterSkill).where(
            CharacterSkill.character_id == char_id, CharacterSkill.skill_id.in_(list(rt.skills))))}
        if lv:
            from app.models import Character
            ch = db.get(Character, char_id)
            who = ch.name if ch else "character"

    def level(skill_id: int | None, key: str) -> int:
        if manual.get(key) is not None:
            return max(0, min(5, int(manual[key])))
        if skill_id is not None and skill_id in lv:
            return lv[skill_id]
        return DEFAULTS["encryption" if key == "enc" else "science"]
    s1 = sci_ids[0] if sci_ids else None
    s2 = sci_ids[1] if len(sci_ids) > 1 else None
    got = Skills(level(s1, "sci1"), level(s2, "sci2"), level(enc_id, "enc"), who,
                 [names.get(s1, "Science"), names.get(s2, "Science"), names.get(enc_id, "Encryption")])
    if any(manual.get(k) is not None for k in ("sci1", "sci2", "enc")):
        got.source = "manual"
    return got


# ------------------------------------------------------------------ prices

def decryptors(db: Session) -> list[SdeDecryptor]:
    """The eight invention decryptors. Older static-data loads stored none (CCP renamed their
    group), so when the table is empty they are built from the item names and the published
    values, rather than every result quietly saying "No decryptor"."""
    rows = list(db.scalars(select(SdeDecryptor)))
    if not rows:
        from app.services.sde import DECRYPTOR_FALLBACK
        found = db.execute(select(SdeType.type_id, SdeType.name).where(SdeType.name.in_(list(DECRYPTOR_FALLBACK)))).all()
        rows = [SdeDecryptor(type_id=t, name=n, probability=DECRYPTOR_FALLBACK[n][0], me=DECRYPTOR_FALLBACK[n][1],
                             te=DECRYPTOR_FALLBACK[n][2], runs=DECRYPTOR_FALLBACK[n][3]) for t, n in found]
    return sorted(rows, key=lambda d: d.name)


def invention_index(db: Session) -> list[dict]:
    """Everything the search box can find: each Tech II item (what you want to make), with
    the Tech I blueprint it is invented from, plus the Tech I blueprints themselves."""
    inv = list(db.scalars(select(SdeProduct).where(SdeProduct.activity == "invention")))
    if not inv:
        return []
    t2_bps = {p.type_id for p in inv}
    makes = {p.blueprint_type_id: p.type_id for p in db.scalars(select(SdeProduct).where(
        SdeProduct.blueprint_type_id.in_(t2_bps), SdeProduct.activity == "manufacturing"))}
    ids = {p.blueprint_type_id for p in inv} | set(makes.values())
    names = {t.type_id: t.name for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(ids)))}
    out = []
    for p in inv:
        item = makes.get(p.type_id)
        if item and item in names and p.blueprint_type_id in names:
            out.append({"label": names[item], "from": names[p.blueprint_type_id], "bp": p.blueprint_type_id,
                        "target": p.type_id, "kind": "t2"})
    for bp in {p.blueprint_type_id for p in inv}:
        if bp in names:
            out.append({"label": names[bp], "from": "", "bp": bp, "target": 0, "kind": "t1"})
    return sorted(out, key=lambda r: (r["label"].lower(), r["kind"]))


def input_prices(db: Session, ids: set[int], basis: str = "jita") -> dict[int, float]:
    """ISK each for datacores, decryptors and build materials. "jita" = Jita sell;
    "staging" = however Manufacturing prices what you buy (your Settings)."""
    ids = {i for i in ids if i}
    if not ids:
        return {}
    if basis == "staging":
        s = mfg.settings(db)
        try:
            price, _detail = supply.material_prices(db, ids, s, s["build_hub"], mfg.adjusted_prices(db, ids))
            return {k: v for k, v in price.items() if v}
        except Exception:     # noqa: BLE001 — fall back to Jita rather than show nothing
            pass
    return prices.jita_sell(db, ids)


async def ensure_prices(ids: set[int]) -> None:
    try:
        await prices.ensure({i for i in ids if i})
    except Exception:         # noqa: BLE001 — stale prices beat no page
        pass


# ------------------------------------------------------------------ the numbers

def _facility(db: Session, family: str) -> calc.Facility:
    s = mfg.settings(db)
    hub = {h.name: h for h in mfg.hub_systems(db)}.get(s["build_hub"])
    try:
        return mfg.facility(db, hub, "manufacturing", family)
    except Exception:         # noqa: BLE001
        return calc.Facility()


def build_cost_per_run(db: Session, item_id: int, me: int, runs: int, price: dict[int, float]) -> tuple[float, bool]:
    """Materials for one run of the T2 item at this ME, rounded the way a job of all `runs`
    rounds. Returns (ISK, every material priced?)."""
    rec = mfg.recipes(db).get(item_id)
    if rec is None or runs < 1:
        return 0.0, False
    mod = calc.material_modifier("manufacturing", me, _facility(db, rec.family))
    mats = calc.job_materials(rec.materials, [runs], mod)
    cost = sum(n * price.get(t, 0.0) for t, n in mats.items())
    return cost / runs, all(price.get(t) for t in mats)


def _est_value(db: Session, item_id: int, adjusted: dict[int, float]) -> float:
    rec = mfg.recipes(db).get(item_id)
    return calc.eiv(rec.materials, 1, adjusted) if rec else 0.0


def job_fee(db: Session, item_id: int, adjusted: dict[int, float], hub: str | None = None) -> dict:
    """What one invention job costs to install, the way the game charges it: 2% of the
    item's estimated value, times (the system's invention index, less what the structure
    and its rigs take off, plus the facility tax and the SCC surcharge). The structure is
    the one pinned for research in the hub."""
    from app.services import research_cost
    fac = research_cost.facility(db, hub)
    index, src = mfg.cost_index(db, fac["system_id"], "invention") if fac["system_id"] else (0.0, "missing")
    value = _est_value(db, item_id, adjusted)
    rate = index * (1 - fac["cost"] / 100) + (fac["tax"] + calc.SCC_SURCHARGE) / 100
    return {"fee": value * 0.02 * rate, "value": value, "index": index, "index_src": src, "tax": fac["tax"],
            "scc": calc.SCC_SURCHARGE, "bonus": fac["cost"], "structure": fac["structure"], "hub": fac["hub"]}


def copy_fee_per_run(db: Session, item_id: int, hub: str | None = None) -> float:
    """What one run of a copy costs to make from its original: the copy job's fee, charged
    the way an invention job's is (see job_fee) with the system's copying index: 2% of the
    item's estimated value, times (the index, less what the structure and its rigs take off,
    plus the facility tax and the SCC surcharge). 0 when the item's value is not known."""
    from app.services import research_cost
    rec = mfg.recipes(db).get(item_id)
    if rec is None:
        return 0.0
    value = calc.eiv(rec.materials, 1, mfg.adjusted_prices(db, set(rec.materials)))
    fac = research_cost.facility(db, hub)
    index = mfg.cost_index(db, fac["system_id"], "copying")[0] if fac["system_id"] else 0.0
    return value * 0.02 * (index * (1 - fac["cost"] / 100) + (fac["tax"] + calc.SCC_SURCHARGE) / 100)


def t1_copy_fee(db: Session, t1_bp: int, hub: str | None = None) -> float:
    """The Tech I copy run an invention attempt uses up, priced at its copy job's fee."""
    item = db.scalar(select(SdeProduct.type_id).where(SdeProduct.blueprint_type_id == t1_bp,
                                                      SdeProduct.activity == "manufacturing"))
    return copy_fee_per_run(db, item, hub) if item else 0.0


def own_copy_costs(db: Session, wanted: dict[int, int]) -> dict[int, float]:
    """{item: ISK a run} for the items in `wanted` ({item: its blueprint}) whose original you
    hold: a copy made from it costs its copy job's fee a run. Items whose fee cannot be
    worked out are left out."""
    if not wanted:
        return {}
    held = set(db.scalars(select(Blueprint.type_id).where(Blueprint.type_id.in_(set(wanted.values())),
                                                          Blueprint.quantity == -1)))
    out = {}
    for item, bp in wanted.items():
        if bp in held:
            fee = copy_fee_per_run(db, item)
            if fee > 0:
                out[item] = fee
    return out


@dataclass
class Option:
    id: int | None
    name: str
    price: float
    chance: float
    runs: int
    me: int
    te: int
    attempt: float = 0.0          # ISK per attempt (datacores + decryptor + fee + T1 copy)
    per_success: float = 0.0      # ISK per successful copy
    per_run: float = 0.0          # invention ISK per run of the copy
    profit_run: float = 0.0
    profit_bpc: float = 0.0       # per successful copy
    ev_attempt: float = 0.0       # expected profit per attempt
    best: bool = False
    priced: bool = True           # False: no price for this decryptor, so it can't be judged


def options(*, base: float, sk: Skills, runs0: int, datacore_cost: float, fee: float, t1_cost: float,
            dec_rows: list, dec_price: dict[int, float], unit_net: float, units_per_run: int,
            build_run: dict[int, float] | None = None, build_default: float = 0.0) -> list[Option]:
    """None plus every decryptor, with chances and what each is worth. `build_run` maps an ME
    to the materials ISK per run at that ME (the copy's ME depends on the decryptor)."""
    out: list[Option] = []
    rows = [None] + list(dec_rows)
    for d in rows:
        mult = d.probability if d else 1.0
        me = max(0, min(10, BASE_ME + (d.me if d else 0)))
        te = max(0, min(20, BASE_TE + (d.te if d else 0)))
        runs = max(1, runs0 + (d.runs if d else 0))
        p = chance(base, sk.sci1, sk.sci2, sk.enc, mult)
        o = Option(d.type_id if d else None, d.name if d else "No decryptor",
                   dec_price.get(d.type_id, 0.0) if d else 0.0, p, runs, me, te)
        o.priced = d is None or bool(dec_price.get(d.type_id))
        o.attempt = datacore_cost + o.price + fee + t1_cost
        o.per_success = o.attempt / p if p else 0.0
        o.per_run = o.per_success / runs if runs else 0.0
        build = (build_run or {}).get(me, build_default)
        margin_run = unit_net * units_per_run - build           # before the invention cost
        o.profit_run = margin_run - o.per_run
        o.profit_bpc = o.profit_run * runs
        o.ev_attempt = p * runs * margin_run - o.attempt
        out.append(o)
    judged = [o for o in out if o.priced]           # an unpriced decryptor would look free and always win
    if judged:
        max(judged, key=lambda o: o.ev_attempt).best = True
    return out


def evaluate(db: Session, t1_bp: int, target_bp: int | None = None, char_id: int | None = None,
             dec_id: int | None = None, manual: dict | None = None,
             t1_cost: float | None = None, basis: str = "jita", hub: str | None = None) -> dict | None:
    """The whole advisor view for one Tech I blueprint: options table, the chosen option
    and the step list."""
    rt = route(db, t1_bp)
    if rt is None:
        return None
    tgt = next((t for t in rt.targets if t.blueprint_id == target_bp), rt.targets[0])
    sk = skills_for(db, rt, char_id, manual)
    decs = decryptors(db)
    # The Tech I copy run each attempt uses up: its copy job's fee, unless a cost is given.
    t1_cost = (t1_copy_fee(db, t1_bp, hub) or DEFAULTS["t1_bpc_cost"]) if t1_cost is None else t1_cost
    rec = mfg.recipes(db).get(tgt.item_id)
    ids = set(rt.datacores) | {d.type_id for d in decs} | set(rec.materials if rec else ())
    price = input_prices(db, ids, basis)
    s = mfg.settings(db)
    sell = supply.sell_prices(db, {tgt.item_id}, s).get(tgt.item_id) or {}
    net = float(sell.get("net") or 0.0)
    adjusted = mfg.adjusted_prices(db, set(rec.materials) if rec else set())
    fee_at = job_fee(db, tgt.item_id, adjusted, hub)
    fee = fee_at["fee"]
    dcost = sum(n * price.get(t, 0.0) for t, n in rt.datacores.items())
    cost_by_me: dict[int, float] = {}
    priced = True
    for me in range(0, 11):
        cost_by_me[me], ok = build_cost_per_run(db, tgt.item_id, me, max(tgt.runs, 1), price)
        priced = priced and ok
    opts = options(base=tgt.base, sk=sk, runs0=tgt.runs, datacore_cost=dcost, fee=fee, t1_cost=t1_cost,
                   dec_rows=decs, dec_price=price, unit_net=net, units_per_run=tgt.units_per_run,
                   build_run=cost_by_me)
    # dec_id: None = the best option, 0 = no decryptor, else that decryptor.
    chosen = (next((o for o in opts if (o.id or 0) == dec_id), None) if dec_id is not None else None) \
        or next((o for o in opts if o.best), opts[0])
    names = {t.type_id: t.name for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(set(rt.datacores))))}
    owned = _owned(db, t1_bp)
    steps = [
        {"n": 1, "label": "T1 BPC", "value": f"{rt.name}", "note": owned, "isk": t1_cost},
        {"n": 2, "label": "Datacores", "value": ", ".join(f"{q}× {names.get(t, t)}" for t, q in rt.datacores.items()),
         "isk": dcost},
        {"n": 3, "label": "Decryptor", "value": chosen.name, "isk": chosen.price},
        {"n": 4, "label": "Invent", "value": f"{chosen.chance * 100:.1f}%", "seconds": rt.seconds},
        {"n": 5, "label": "T2 BPC", "value": tgt.name,
         "runs": chosen.runs, "me": chosen.me, "te": chosen.te},
    ]
    unpriced = [t for t in ids if not price.get(t)]
    return {"route": rt, "target": tgt, "skills": sk, "options": opts, "chosen": chosen, "steps": steps,
            "net": net, "fee": fee, "datacore_cost": dcost, "t1_cost": t1_cost, "basis": basis,
            "complete": priced and bool(net) and not [t for t in rt.datacores if not price.get(t)],
            "unpriced": len(unpriced), "owned": owned, "fee_at": fee_at}


def invented_from(db: Session, item_ids) -> dict[int, tuple[int, int]]:
    """{item: (its blueprint, the Tech I blueprint that one is invented from)} for the items
    whose blueprint only comes from invention."""
    ids = set(item_ids)
    if not ids:
        return {}
    made = {p.type_id: p.blueprint_type_id for p in db.scalars(select(SdeProduct).where(
        SdeProduct.type_id.in_(ids), SdeProduct.activity == "manufacturing"))}
    if not made:
        return {}
    src = {p.type_id: p.blueprint_type_id for p in db.scalars(select(SdeProduct).where(
        SdeProduct.type_id.in_(set(made.values())), SdeProduct.activity == "invention"))}
    return {item: (bp, src[bp]) for item, bp in made.items() if bp in src}


def copy_costs(db: Session, item_ids) -> dict[int, dict]:
    """What a run of an invented copy costs, for each item that is built from one: the
    advisor's best option (the highest expected profit an attempt), so the datacores, the
    decryptor and the invention job fee spread over the runs of a successful copy.
    {item: {per_run, decryptor, chance, runs, me, te, t1_blueprint}}. An item whose datacores
    have no price yet is left out: a number without them would be far too low."""
    out: dict[int, dict] = {}
    for item, (bp, t1) in invented_from(db, item_ids).items():
        ev = evaluate(db, t1, bp)
        if not ev:
            continue
        rt = ev["route"]
        prices = input_prices(db, set(rt.datacores), ev["basis"])
        o = ev["chosen"]
        if any(not prices.get(t) for t in rt.datacores) or o.per_run <= 0:
            continue
        out[item] = {"per_run": o.per_run, "decryptor": o.name, "chance": o.chance, "runs": o.runs,
                     "me": o.me, "te": o.te, "t1_blueprint": t1}
    return out


def _owned(db: Session, t1_bp: int) -> str:
    """Do you hold the Tech I blueprint?  'BPO', 'BPC' or ''."""
    rows = list(db.scalars(select(Blueprint.quantity).where(Blueprint.type_id == t1_bp)))
    if any(q == -1 for q in rows):
        return "BPO"
    return "BPC" if rows else ""
