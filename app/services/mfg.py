"""Manufacturing: settings, structures per hub, recipes from the static data, cost indices
and adjusted prices, search, and working out a build list (see mfg_calc for the maths)."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import pickle
import re
import threading
import time
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from typing import NamedTuple

from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

from app.db import has_unsaved_writes, note_reads, reads, session_scope, utcnow, write_generation
from app.esi import client as esi
from app.models import (AdjustedPrice, CostIndex, IndustryJob, Location, MapSystem, MarketPrice, MfgProject,
                        MfgStructure, SdeActivity, SdeBlueprint, SdeCategory,
                        SdeGroup, SdeMaterial, SdeProduct, SdeType)
from app.services import memo
from app.services import mfg_haul
from app.services import mfg_calc as calc
from app.services import mfg_supply as supply
from app.services import owner
from app.services.jump import _get_json, _set_json

log = logging.getLogger(__name__)

SETTINGS_KEY = "mfg:settings"
PUBLIC_KEY = "mfg:public_status"
DEFAULT_HUBS = ("AC2E-3", "R3W-XU", "L-A5XP")
DEFAULTS = {
    "hubs": list(DEFAULT_HUBS),
    "build_hub": "AC2E-3",            # where jobs run unless a step says otherwise
    "reaction_hub": "AC2E-3",
    "me": 10, "te": 20,                # blueprint copies you buy
    "capital_me": 0, "capital_te": 0,  # capital hull copies
    "reaction_runs": 250,              # runs per reaction job (250 or 500 recommended)
    "slot_reserve": True,              # slot plan keeps one slot per character free
    "buy_buffer_pct": 15.0,            # shopping list: buy this much extra, rounded up
    "index_overrides": {},             # "system_id:activity" -> percent
    # Buying: per material category (mfg_supply.CATEGORIES): buy | sell | depth | depth+ship.
    "cat_sources": {},
    # Per item (type id as text): its own source, set with the button on the production tree.
    "item_sources": {},
    # Never built, always bought: group names ("Fuel Block") or "t<type id>".
    "never_build": ["Fuel Block"],
    # Who you picked to build an item (type id as text -> character id): kept for later builds.
    "builder_picks": {},
    # How many times you switched an item from build to buy by hand (type id as text): the
    # Buy list offers the ones you keep switching.
    # Bought at a price you set (a corp mate's), by group name or "t<type id>".
    "fixed_buy": {"Fuel Block": 15500.0},
    # Shipping to and from Jita.
    "import": {"isk_m3": 200.0, "collateral_pct": 0.5, "discount_pct": 0.0},
    "export_same": True,
    "export": {"isk_m3": 200.0, "collateral_pct": 0.5, "discount_pct": 0.0},
    # Selling.
    "markets": [dict(m) for m in supply.DEFAULT_MARKETS],   # broker fee and sales tax for Fountain and Jita
    "decompress_yield": 95.0,          # % of compressed gas left after decompressing
    "alchemy_yield": 50.0,             # % reprocessing yield on unrefined reaction products
    "auto_compressed_gas": True,       # buy gas compressed wherever that's cheaper
    "auto_unrefined": False,           # make reaction products the unrefined way where cheaper
    # Materials priced at Jita buy: add Jita's broker fee, as for a buy order you place there.
    # Off by default: bought from corp or local producers at JBV there is no order and no fee.
    "buy_order_fee": False,
    # Buy an item in the home (Fountain) market by itself when that market covers the whole
    # amount for less than the usual price, the way gas is bought compressed where cheaper.
    "auto_fountain": True,
    # Split jobs so none runs longer than this many days (0 = off): the runs are spread evenly
    # over more jobs. Needs free slots; costs a little in rounding (shown on the build).
    "reaction_split_days": 0.0,
    "mfg_split_days": 0.0,
    "planning_hubs": [],               # hubs open only in a monthly window: compared, not built in
    # Hubs the alliance makes you build supercarriers and titans in: the final hull's install
    # job runs there (its cost index); every component and part stays in your other hubs.
    "super_hubs": ["6F-H3W"],
}
SUPER_GROUPS = {"Supercarrier", "Titan"}


def is_super(db: Session, type_id: int) -> bool:
    return supply.groups_for(db, {type_id}).get(type_id) in SUPER_GROUPS
INDUSTRY_STRUCTURES = tuple(calc.STRUCTURES)    # Raitaru, Azbel, Sotiyo, Athanor, Tatara
CAPITAL_HULL_GROUPS = {"Carrier", "Dreadnought", "Lancer Dreadnought", "Force Auxiliary",
                       "Supercarrier", "Titan", "Capital Industrial Ship", "Freighter"}
# Rig families (which rigs cover a product).
MFG_FAMILIES = {"ships": "Ships", "components": "Components, fuel blocks & structures",
                "equipment": "Modules, ammo, drones & other equipment"}
REACTION_FAMILIES = {"composite": "Composite", "hybrid": "Hybrid (polymer)",
                     "biochemical": "Biochemical"}

_CACHE: dict = {}


def clear_caches() -> None:
    _CACHE.clear()
    _costed.clear()
    _parts.clear()
    mfg_haul.clear_routes()


def warm_caches() -> None:
    """Load the game-data caches now (blocking: run it in a worker thread), so the first
    Build page after a start doesn't wait for them."""
    try:
        with session_scope() as db:
            recipes(db)
            recipe_labels(db)
            compressed_variants(db)
            _products(db)
            structure_type_ids(db)
        if not _CACHE.get("recipes"):
            clear_caches()          # nothing imported yet: don't remember an empty answer
    except Exception:       # no game data yet, or the database isn't ready: the page loads them
        log.debug("Cache warm-up skipped", exc_info=True)


# ------------------------------------------------------------------ settings

def settings(db: Session) -> dict:
    s = dict(DEFAULTS)
    stored = _get_json(db, SETTINGS_KEY, {})
    s.update(stored)
    # Who builds what is each account's own choice (kept per account since 0.11): the
    # logged-in account's picks, none outside a request.
    s["builder_picks"] = dict((stored.get(PICKS_KEY) or {}).get(owner.current()) or {})
    s.pop(PICKS_KEY, None)
    # "FTN" was a placeholder for Fountain.
    s["markets"] = [dict(m, name="Fountain") if m.get("name") == "FTN" else m for m in s["markets"]]
    for gone in ("sell_market", "sell_mode", "sell_source"):    # settings that no longer do anything
        s.pop(gone, None)
    # A Supers/Titans hub is always a hub, even in settings saved before it existed.
    s["hubs"] = list(s["hubs"]) + [n for n in (s.get("super_hubs") or []) if n not in s["hubs"]]
    return s


PICKS_KEY = "builder_picks_by"           # {account id: {type id: character id}}


def save_settings(db: Session, values: dict) -> dict:
    """Change only these settings. The stored record is read again under the write lock, so
    two saves at the same moment (a builder picked while the settings form is posted) can't
    undo each other. builder_picks are the logged-in account's own."""
    from sqlalchemy import update

    from app.models import Setting
    db.flush()
    db.execute(update(Setting).where(Setting.key == SETTINGS_KEY).values(value=Setting.value))   # takes the write lock first
    raw = db.execute(select(Setting.value).where(Setting.key == SETTINGS_KEY)).scalar()
    try:
        stored = json.loads(raw) if raw else {}
    except ValueError:
        stored = {}
    values = dict(values)
    if "builder_picks" in values:
        by = dict(stored.get(PICKS_KEY) or {})
        by[owner.current()] = dict(values.pop("builder_picks") or {})
        stored[PICKS_KEY] = by
    stored.update(values)
    stored.pop("builder_picks", None)              # never a shared list again (see owner.claim_legacy)
    _set_json(db, SETTINGS_KEY, stored)
    db.flush()
    return settings(db)


def all_products(db: Session) -> set[int]:
    """Every item on any build list, saved or unsaved, of every account (for background
    jobs, which have no account of their own). Creates nothing."""
    out: set[int] = set()
    for raw in db.scalars(select(MfgProject.data)):
        try:
            rows = (json.loads(raw or "{}") or {}).get("rows") or []
        except ValueError:
            continue
        out |= {int(r["type_id"]) for r in rows if isinstance(r, dict) and str(r.get("type_id", "")).isdigit()}
    return out


# ------------------------------------------------------------------ static data lookups

def _groups(db: Session) -> dict[int, tuple[str, int]]:
    if "groups" not in _CACHE:
        _CACHE["groups"] = {g.group_id: (g.name, g.category_id) for g in db.scalars(select(SdeGroup))}
        _CACHE["cats"] = {c.category_id: c.name for c in db.scalars(select(SdeCategory))}
    return _CACHE["groups"]


def group_names(db: Session) -> dict[int, str]:
    """Every item group's name. Static data: read once, kept until the next import
    (sde.py clears the caches), so pages don't re-read the table. Do not mutate."""
    if "group_names" not in _CACHE:
        names = {gid: name for gid, (name, _cat) in _groups(db).items()}
        if not names:               # nothing imported yet: don't remember an empty answer
            _CACHE.pop("groups", None)
            _CACHE.pop("cats", None)
            return names
        _CACHE["group_names"] = names
    return _CACHE["group_names"]


def category_names(db: Session) -> dict[int, str]:
    """Every item category's name, cached with group_names. Do not mutate."""
    return _CACHE["cats"] if group_names(db) else {}


def _cat_name(db: Session, cid: int | None) -> str:
    _groups(db)
    return _CACHE["cats"].get(cid or 0, "")


def family(db: Session, product: SdeType | None, activity: str, blueprint_group: str = "") -> str:
    """Which rig family covers making this."""
    if activity == "reaction":
        g = blueprint_group.lower()
        return ("hybrid" if "hybrid" in g else "biochemical" if "biochem" in g else "composite")
    if product is None:
        return "equipment"
    gname, cid = _groups(db).get(product.group_id, ("", product.category_id))
    cat = _cat_name(db, cid)
    if cat == "Ship":
        return "ships"
    if cat in ("Commodity", "Material", "Structure", "Starbase", "Sovereignty Structures",
               "Structure Module") or "component" in gname.lower() or gname == "Fuel Block":
        return "components"
    return "equipment"


class _TypeBits(NamedTuple):
    """The few SdeType columns recipe building looks at."""
    group_id: int | None
    category_id: int | None
    published: bool


def recipes(db: Session) -> dict[int, calc.Recipe]:
    """Every item that can be made (manufacturing or reaction) and how."""
    if "recipes" in _CACHE:
        return _CACHE["recipes"]
    mats: dict[tuple[int, str], dict[int, int]] = {}
    for bid, act, tid, q in db.execute(select(SdeMaterial.blueprint_type_id, SdeMaterial.activity,
                                              SdeMaterial.type_id, SdeMaterial.quantity)
                                       .where(SdeMaterial.activity.in_(("manufacturing", "reaction")))):
        mats.setdefault((bid, act), {})[tid] = q
    times = {(bid, act): t for bid, act, t in db.execute(
        select(SdeActivity.blueprint_type_id, SdeActivity.activity, SdeActivity.time))}
    max_runs = dict(db.execute(select(SdeBlueprint.blueprint_type_id, SdeBlueprint.max_runs)).all())
    # only the columns the recipes need, not a full row object for every item in the game
    published = {tid: _TypeBits(gid, cid, pub) for tid, gid, cid, pub in db.execute(
        select(SdeType.type_id, SdeType.group_id, SdeType.category_id, SdeType.published))}
    groups = _groups(db)
    # Tech II jobs run 1% faster for each level of each science skill the blueprint asks for.
    from app.models import SdeSkill
    from app.services.mfg_slots import BASE_SKILLS
    t2 = set(db.scalars(select(SdeType.type_id).where((SdeType.meta_group_id == 2) | (SdeType.tech_level == 2))))
    asked: dict[int, set[int]] = {}
    for bid, sid in db.execute(select(SdeSkill.blueprint_type_id, SdeSkill.skill_id).where(SdeSkill.activity == "manufacturing")):
        asked.setdefault(bid, set()).add(sid)
    skill_ids = {sid for ids in asked.values() for sid in ids}
    plain = set(db.scalars(select(SdeType.type_id).where(SdeType.type_id.in_(skill_ids), SdeType.name.in_(BASE_SKILLS)))) if skill_ids else set()
    out: dict[int, calc.Recipe] = {}
    for bid, act, tid, qty in db.execute(
            select(SdeProduct.blueprint_type_id, SdeProduct.activity, SdeProduct.type_id, SdeProduct.quantity)
            .where(SdeProduct.activity.in_(("manufacturing", "reaction")))
            .order_by(SdeProduct.blueprint_type_id)):
        if tid in out:
            continue
        bp = published.get(bid)
        if bp is not None and not bp.published:
            continue                       # unreleased / dev blueprints
        bgroup = groups.get(bp.group_id, ("", 0))[0] if bp else ""
        out[tid] = calc.Recipe(bid, act, qty or 1,
                               mats.get((bid, act), {}),
                               times.get((bid, act), 0),
                               max_runs.get(bid, 1),
                               family(db, published.get(tid), act, bgroup),
                               len(asked.get(bid, set()) - plain) if act == "manufacturing" and tid in t2 else 0)
    _CACHE["recipes"] = out
    return out


def recipe_labels(db: Session) -> dict[int, tuple[str, str]]:
    """{buildable item: (name, group name)} for the Never-build rule check. Kept with the
    other game-data caches, so it only reloads after an SDE import."""
    if "labels" not in _CACHE:
        rec = recipes(db)
        groups = _groups(db)
        out: dict[int, tuple[str, str]] = {}
        ids = list(rec)
        for i in range(0, len(ids), 500):
            q = select(SdeType.type_id, SdeType.name, SdeType.group_id).where(
                SdeType.type_id.in_(ids[i:i + 500]))
            for tid, name, gid in db.execute(q):
                out[tid] = (name, groups.get(gid, ("", 0))[0])
        _CACHE["labels"] = {t: out.get(t, ("", "")) for t in rec}
    return _CACHE["labels"]


def types(db: Session, ids) -> dict[int, SdeType]:
    """{type id: SdeType} for those that exist, in type-id order. Each type is read once
    per request however many times it is asked for."""
    ids = {i for i in ids if i}
    if not ids:
        return {}
    known: dict[int, SdeType | None] = memo.remember(db, "types", dict)
    missing = sorted(ids - known.keys())
    for i in range(0, len(missing), 500):
        for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(missing[i:i + 500]))):
            known[t.type_id] = t
    for i in missing:
        known.setdefault(i, None)
    return {i: known[i] for i in sorted(ids) if known[i] is not None}


def names(db: Session, ids) -> dict[int, str]:
    return {k: v.name for k, v in types(db, ids).items()}


def group_name(db: Session, t: SdeType | None) -> str:
    return _groups(db).get(t.group_id, ("", 0))[0] if t else ""


def compressed_variants(db: Session) -> dict[int, int]:
    """{gas type: its compressed type} ("Compressed <name>" in a gas group). Compression is
    1 unit to 1 unit; decompressing loses some."""
    if "compressed" not in _CACHE:
        groups = _groups(db)
        rows = db.execute(select(SdeType.name, SdeType.type_id, SdeType.group_id)).all()
        by_name = {name: tid for name, tid, _g in rows}
        group_of = {tid: gid for _n, tid, gid in rows}
        out = {}
        for name, tid in by_name.items():
            if name.startswith("Compressed "):
                raw = by_name.get(name[len("Compressed "):])
                if raw and "Gas" in groups.get(group_of[tid], ("", 0))[0]:
                    out[raw] = tid
        _CACHE["compressed"] = out
    return _CACHE["compressed"]


def gas_options(plan: calc.Plan, price: dict[int, float], variants: dict[int, int],
                yield_pct: float, chosen: set[int]) -> list[dict]:
    """For each gas bought: raw vs compressed (bought 1:1, then decompressed at yield_pct),
    each with shipping if its group is set to ship. Cheaper one is recommended."""
    out = []
    y = max(min(yield_pct, 100.0), 1.0) / 100
    for t, n in plan.buy.items():
        c = variants.get(t)
        if not c or not n:
            continue
        need_c = math.ceil(n / y)
        raw_cost = n * price.get(t, 0) if price.get(t) else None
        comp_cost = need_c * price.get(c, 0) if price.get(c) else None
        best = ("compressed" if comp_cost is not None and (raw_cost is None or comp_cost < raw_cost)
                else "raw" if raw_cost is not None else None)
        out.append({"raw": t, "compressed": c, "need": n, "need_c": need_c, "raw_cost": raw_cost,
                    "comp_cost": comp_cost, "best": best, "use": t in chosen, "kept": y * 100,
                    "saving": (raw_cost - comp_cost) if raw_cost is not None and comp_cost is not None else None})
    return sorted(out, key=lambda o: -abs(o["saving"] or 0))


def swap_compressed(plan: calc.Plan, options: list[dict]) -> None:
    """Buy the compressed form instead, for the gases chosen."""
    for o in options:
        if o["use"] and o["raw"] in plan.buy:
            plan.buy.pop(o["raw"])
            plan.buy[o["compressed"]] = plan.buy.get(o["compressed"], 0) + o["need_c"]
            plan.uses[o["compressed"]] = set(plan.uses.get(o["raw"], set()))


@dataclass
class Alchemy:
    """An unrefined reaction route to a reaction product X: run the "Unrefined X" formula,
    reprocess what it makes into X plus some of its inputs back."""
    product: int                       # X
    unrefined: int                     # "Unrefined X"
    recipe: calc.Recipe                # the unrefined formula
    reproc: dict[int, int]             # per portion of Unrefined X
    portion: int


def alchemy_routes(db: Session) -> dict[int, Alchemy]:
    """{reaction product: its unrefined route}, from the static data."""
    if "alchemy" not in _CACHE:
        from app.models import SdeTypeMaterial
        rec = recipes(db)
        by_name = {t.name: t for t in db.scalars(select(SdeType).where(SdeType.name.like("Unrefined %")))}
        reproc: dict[int, dict[int, int]] = {}
        for r in db.scalars(select(SdeTypeMaterial).where(
                SdeTypeMaterial.type_id.in_([t.type_id for t in by_name.values()]))):
            reproc.setdefault(r.type_id, {})[r.material_type_id] = r.quantity
        names_ = {t.type_id: t.name for t in db.scalars(select(SdeType).where(
            SdeType.type_id.in_([x for x, r in rec.items() if r.activity == "reaction"])))}
        out = {}
        for x, name in names_.items():
            u = by_name.get("Unrefined " + name)
            if u is None or u.type_id not in rec or x not in reproc.get(u.type_id, {}):
                continue
            out[x] = Alchemy(x, u.type_id, rec[u.type_id], reproc[u.type_id], u.portion_size or 1)
        _CACHE["alchemy"] = out
    return _CACHE["alchemy"]


def alchemy_yield_per_run(a: Alchemy, yield_pct: float) -> tuple[float, dict[int, float]]:
    """(units of X, {byproduct: units}) one run of the unrefined formula ends up as."""
    batches = a.recipe.units_per_run / a.portion
    y = max(min(yield_pct, 100.0), 0.0) / 100
    x = batches * a.reproc.get(a.product, 0) * y
    return x, {m: batches * q * y for m, q in a.reproc.items() if m != a.product}


def reaction_cost(recipe: calc.Recipe, units: int, out_per_run: float, fac: calc.Facility,
                  price: dict[int, float], adjusted: dict[int, float], per_job: int,
                  credit_per_run: float = 0.0) -> dict:
    """Make `units` with a reaction recipe: runs, materials, job fees, cost per unit."""
    runs = math.ceil(units / out_per_run) if out_per_run > 0 and units > 0 else 0
    jobs = calc.split_runs(runs, per_job)
    mod = calc.material_modifier("reaction", 0, fac)
    mats = calc.job_materials(recipe.materials, jobs, mod)
    fee = sum(calc.job_fee(calc.eiv(recipe.materials, r, adjusted), fac).total for r in jobs)
    mat_cost = sum(n * price.get(t, 0) for t, n in mats.items())
    credit = runs * credit_per_run
    made = runs * out_per_run
    total = mat_cost + fee - credit
    return {"runs": runs, "jobs": jobs, "materials": mats, "fee": fee, "material_cost": mat_cost,
            "credit": credit, "total": total, "made": made,
            "per_unit": total / made if made else None,
            "missing_prices": [t for t in mats if not price.get(t)]}


def alchemy_options(db: Session, demand: dict[int, int], rec: dict[int, calc.Recipe],
                    routes: dict[int, Alchemy], facility_for, price: dict[int, float],
                    adjusted: dict[int, float], s: dict, chosen: set[int]) -> list[dict]:
    """Normal vs unrefined route for every reaction product the build makes."""
    out = []
    y = float(s.get("alchemy_yield") or 50)
    for x, units in demand.items():
        a = routes.get(x)
        if a is None or not units:
            continue
        normal = rec[x]
        n = reaction_cost(normal, units, normal.units_per_run, facility_for(normal), price, adjusted,
                          s["reaction_runs"])
        per_x, by = alchemy_yield_per_run(a, y)
        credit = sum(q * price.get(m, 0) for m, q in by.items())
        al = reaction_cost(a.recipe, units, per_x, facility_for(a.recipe), price, adjusted,
                           s["reaction_runs"], credit)
        saving = (n["per_unit"] - al["per_unit"]) * units if n["per_unit"] and al["per_unit"] else None
        out.append({"product": x, "unrefined": a.unrefined, "units": units, "normal": n, "alchemy": al,
                    "per_run_x": per_x, "byproducts": by, "saving": saving, "use": x in chosen,
                    "best": "alchemy" if saving and saving > 0 else "normal"})
    return sorted(out, key=lambda o: -(o["saving"] or 0))


def alchemy_recipes(rec: dict[int, calc.Recipe], routes: dict[int, Alchemy], chosen: set[int],
                    yield_pct: float) -> tuple[dict[int, calc.Recipe], dict[int, float]]:
    """Recipes with the chosen products made the unrefined way, and the byproduct credit
    per run (ISK is worked out once prices are known): {product: per-run credit units}."""
    out = dict(rec)
    for x in chosen:
        a = routes.get(x)
        if a is None:
            continue
        per_x, _by = alchemy_yield_per_run(a, yield_pct)
        if per_x < 1:
            continue
        out[x] = calc.Recipe(a.recipe.blueprint_type_id, "reaction", int(per_x), a.recipe.materials,
                             a.recipe.time, a.recipe.max_runs, a.recipe.family)
    return out, {}


def is_t2(t: SdeType | None) -> bool:
    return bool(t) and (t.meta_group_id == 2 or t.tech_level == 2)


def is_capital_hull(db: Session, t: SdeType | None) -> bool:
    return bool(t) and group_name(db, t) in CAPITAL_HULL_GROUPS and not is_t2(t)


def invention_runs(db: Session, blueprint_type_id: int) -> int | None:
    """Runs on a copy invented into this (Tech II) blueprint, before decryptors."""
    row = db.execute(select(SdeProduct.quantity).where(SdeProduct.activity == "invention",
                                                       SdeProduct.type_id == blueprint_type_id)).first()
    return row[0] if row else None


def defaults_for(db: Session, type_id: int, project: dict | None = None) -> dict:
    """ME / TE / copy runs a new build-list row starts with."""
    s = settings(db)
    t = types(db, {type_id}).get(type_id)
    rec = recipes(db).get(type_id)
    out = {"me": s["me"], "te": s["te"], "bpo": False, "kind": "normal",
           "max_runs": rec.max_runs if rec else 1}
    if rec and rec.activity == "reaction":
        out.update(me=0, te=0, kind="reaction", bpo=True)
    elif is_capital_hull(db, t):
        p = project or {}
        out.update(me=p.get("capital_me", s["capital_me"]), te=p.get("capital_te", s["capital_te"]),
                   kind="capital")
    elif is_t2(t):
        out.update(me=2, te=4, kind="t2",
                   max_runs=invention_runs(db, rec.blueprint_type_id) if rec else 1)
    return out


# Tidy steps per power of ten for base materials.
GENTLE_STEPS = (1, 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 1.9, 2, 2.5, 3, 3.5, 4, 4.5, 5, 6, 7, 8, 9, 10)


def _step_up(v: float, steps) -> int:
    """v rounded up to the next value on a 1..10 ladder, per power of ten."""
    if v <= 0:
        return 0
    mag = 10 ** math.floor(math.log10(v))
    for s in steps:
        x = round(s * mag, 6)
        if x >= v - 1e-9:
            return int(math.ceil(x))
    return int(10 * mag)


def buffered(qty: int, pct: float, rule: str = "gentle") -> int:
    """What to actually buy. Base materials ("gentle": minerals, moon, ice, gas, salvage,
    planetary, fuel blocks, datacores) get the extra % and round up to a tidy step (456 ->
    500, 1,150 -> 1,200, 88,550 -> 90,000); everything else ("exact") is bought as needed, no
    extra. Under 10 stays exact."""
    if qty <= 0:
        return 0
    if rule == "exact":
        return qty
    v = qty * (1 + max(0.0, pct) / 100)
    if v < 10:
        return max(qty, math.ceil(v - 1e-9))     # 5 x 1.2 must stay 6, not drift to 7
    return max(qty, _step_up(v, GENTLE_STEPS))


def even_te(te) -> int:
    """TE goes in steps of 2 (0, 2 ... 20): an odd value rounds down (15 -> 14)."""
    te = max(0, min(int(te or 0), 20))
    return te - te % 2


def row_runs(r: dict) -> int | None:
    """Runs per job for a build-list row. A capital hull copy is always a
    1-run copy (the game won't invent or copy more), so N hulls are N jobs
    and no run-count ME savings; an original keeps whatever was set."""
    if r.get("bpo"):
        return None              # an original: every run in one job (ME rounds once)
    if r.get("kind") == "capital":
        return 1
    return r.get("runs_per_job")


def new_row(db: Session, data: dict, type_id: int, units: int, me: int | None = None,
            te: int | None = None, max_runs: int | None = None, bpo: bool = False) -> dict:
    d = defaults_for(db, type_id, data)
    me = d["me"] if me is None else me
    te = d["te"] if te is None else te
    if d["kind"] == "capital":
        data["capital_me"], data["capital_te"] = me, te       # the next hull starts here
    bpo = d["kind"] == "reaction" or bpo
    runs = None if d["kind"] == "reaction" else (max_runs or d["max_runs"])
    r = {"type_id": type_id, "units": max(1, units), "me": max(0, min(me, 10)),
         "te": even_te(te), "bpo": bpo, "runs_per_job": runs,
         "kind": d["kind"]}
    r["runs_per_job"] = row_runs(r)
    data["rows"].append(r)
    return r


# A build far beyond anything flown is a typo, and planning it can stall the server: every
# job is planned one by one (100,000 capital copies are 100,000 jobs).
MAX_UNITS = 1_000_000_000          # of one item on the build list
MAX_JOBS = 5_000                   # in one build, parts and reactions included


def size_problem(db: Session, data: dict) -> str | None:
    """Why this build list is too large to plan, in plain words; None when it is fine.
    Cheap: it counts jobs with plain arithmetic and never plans the build."""
    rec = recipes(db)
    names_ = lambda t: names(db, {t}).get(t, str(t))
    for r in data["rows"]:
        if r["units"] > MAX_UNITS:
            return (f"{r['units']:,} × {names_(r['type_id'])} is more than one build can hold "
                    f"(the limit is {MAX_UNITS:,} of one item). Nothing was changed.")
    s = settings(db)
    seen = tree_types(rec, data["rows"])
    groups = supply.groups_for(db, seen)
    tinfo = types(db, seen)
    always = {t for t in seen if t in rec and groups.get(t, "") in supply.ALWAYS_BUILD_GROUPS
              and t not in set(data["buy"])}
    never = {t for t in seen if t in rec and t not in always and supply.rule_hit(
        s.get("never_build") or [], t, groups.get(t, ""), tinfo[t].name if t in tinfo else "")}
    over = {int(k): calc.Settings(v.get("me", s["me"]), v.get("te", s["te"]), v.get("bpo", False),
                                  v.get("runs_per_job")) for k, v in data["overrides"].items()}
    rows = [{"type_id": r["type_id"], "units": r["units"], "bpo": r.get("bpo", False),
             "runs_per_job": row_runs(r)} for r in data["rows"]]
    total, per = calc.count_jobs(rows, rec, over, buy=(set(data["buy"]) | never) - always,
                                 reaction_runs=s["reaction_runs"], row_buy=set(data["buy"]) - always)
    if total <= MAX_JOBS:
        return None
    worst = max(per, key=per.get)
    return (f"That build comes to about {total:,} jobs ({names_(worst)} alone is {per[worst]:,}); "
            f"one build can hold {MAX_JOBS:,}. Nothing was changed: check the quantity.")


def parse_bulk(db: Session, text: str) -> tuple[list[tuple[int, int, int | None, int | None]], list[str]]:
    """Lines of `Item | Quantity | ME | TE` (pipes, tabs or spaces), into (type id,
    units, ME, TE). Item, quantity and ME are required; TE defaults to 0. Names match
    buildable items exactly, ignoring case. Returns the rows and the lines it couldn't
    place."""
    by_name = {low: tid for tid, _, low in _products(db)}
    out, bad = [], []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if "|" in line:
            cells = [c.strip() for c in line.split("|")]
            name, nums_txt = cells[0], [c for c in cells[1:] if c]
        else:
            parts = line.replace("\t", " ").split()
            nums_txt = []
            while parts and len(nums_txt) < 3 and re.fullmatch(r"[\d,]+x?", parts[-1]):
                nums_txt.insert(0, parts.pop())
            name = " ".join(parts)
        try:
            nums = [int(n.rstrip("x").replace(",", "")) for n in nums_txt]
        except ValueError:
            bad.append(line)
            continue
        tid = by_name.get(name.lower())
        if tid is None or len(nums) < 2:              # item, quantity and ME are required
            bad.append(line)
            continue
        out.append((tid, nums[0], nums[1], nums[2] if len(nums) > 2 else 0))
    return out, bad


# ------------------------------------------------------------------ search

def _products(db: Session) -> list[tuple[int, str, str]]:
    """(type id, name, lowercase name) of everything buildable and published."""
    if "products" not in _CACHE:
        rec = recipes(db)
        rows = types(db, set(rec))
        _CACHE["products"] = sorted(((t.type_id, t.name, t.name.lower()) for t in rows.values()
                                     if t.published), key=lambda x: x[1])
    return _CACHE["products"]


def _fuzzy(needle: str, hay: str) -> int | None:
    """Score a match: exact > starts with > word starts with > contains > letters in order."""
    if not needle:
        return None
    if hay == needle:
        return 0
    if hay.startswith(needle):
        return 1
    if re.search(r"\b" + re.escape(needle), hay):
        return 2
    if needle in hay:
        return 3
    words = needle.split()
    if len(words) > 1 and all(w in hay for w in words):
        return 4
    it = iter(hay)
    if all(ch in it for ch in needle.replace(" ", "")):
        return 5 + len(hay) // 20
    return None


def search(db: Session, q: str, limit: int = 15) -> list[dict]:
    needle = q.strip().lower()
    scored = []
    for tid, name, low in _products(db):
        s = _fuzzy(needle, low)
        if s is not None:
            scored.append((s, len(name), name, tid))
    scored.sort()
    rec = recipes(db)
    tinfo = types(db, {tid for *_x, tid in scored[:limit]})
    out = []
    for _s, _l, name, tid in scored[:limit]:
        t = tinfo.get(tid)
        out.append({"type_id": tid, "name": name, "group": group_name(db, t),
                    "activity": rec[tid].activity, "t2": is_t2(t),
                    "capital": is_capital_hull(db, t)})
    return out


# ------------------------------------------------------------------ hubs and structures

def hub_systems(db: Session) -> list[MapSystem]:
    s = settings(db)
    out = []
    for name in s["hubs"]:
        ms = memo.remember(db, ("system_by_name", name),
                           lambda name=name: db.scalar(select(MapSystem).where(MapSystem.name == name)))
        if ms:
            out.append(ms)
    return out


def structure_type_ids(db: Session) -> dict[int, str]:
    """Type ids of Raitaru, Azbel, Sotiyo, Athanor and Tatara (from the static data)."""
    if "stypes" not in _CACHE:
        _CACHE["stypes"] = {t.type_id: t.name for t in db.scalars(
            select(SdeType).where(SdeType.name.in_(INDUSTRY_STRUCTURES)))}
    return _CACHE["stypes"]


def candidates(db: Session, system_id: int) -> list[Location]:
    """Engineering Complexes and Refineries you know of in a system (from assets, jobs,
    blueprints; their names come from ESI), not added yet."""
    stypes = structure_type_ids(db)
    have = set(db.scalars(select(MfgStructure.structure_id)))
    return [loc for loc in db.scalars(select(Location).where(Location.system_id == system_id,
                                                              Location.kind == "structure"))
            if loc.type_id in stypes and loc.location_id not in have]


def structures(db: Session, system_id: int | None = None) -> list[MfgStructure]:
    q = select(MfgStructure).order_by(MfgStructure.name)
    if system_id:
        q = q.where(MfgStructure.system_id == system_id)
    return list(memo.remember(db, ("structures", system_id), lambda: tuple(db.scalars(q))))


def add_structure(db: Session, structure_id: int, name: str, type_id: int | None,
                  system_id: int | None, by_hand: bool = False) -> MfgStructure:
    tname = structure_type_ids(db).get(type_id or 0, "")
    refinery = calc.STRUCTURES.get(tname, ("",))[0] == "refinery"
    row = db.get(MfgStructure, structure_id) or MfgStructure(structure_id=structure_id)
    row.name, row.type_id, row.system_id, row.added_by_hand = name[:160], type_id, system_id, by_hand
    if row.tax is None or row.created_at is None:
        row.tax = 2.5
    # Like your setup: T1 rigs on the Sotiyo, T2 on the Tatara; change them on the page.
    row.me_rig = row.me_rig or ("t2" if refinery else "t1")
    row.te_rig = row.te_rig or ("t2" if refinery else "t1")
    row.created_at = row.created_at or utcnow()
    db.add(row)
    db.flush()
    # The first of its kind in a system is pinned.
    others = [s for s in structures(db, system_id) if s.structure_id != structure_id]
    if refinery and not any(s.pinned_reaction for s in others):
        row.pinned_reaction = True
    if not refinery and not any(s.pinned_manufacturing for s in others):
        row.pinned_manufacturing = True
    return row


PIN_COLS = {"manufacturing": "pinned_manufacturing", "reaction": "pinned_reaction",
            "research": "pinned_research"}


def pin(db: Session, structure_id: int, activity: str) -> None:
    """Toggle a role (manufacturing / reaction / research) on a structure. A hub has one
    structure per role; one structure may hold several roles."""
    row = db.get(MfgStructure, structure_id)
    if row is None or activity not in PIN_COLS:
        return
    col = PIN_COLS[activity]
    on = not getattr(row, col)
    for s in structures(db, row.system_id):
        setattr(s, col, on and s.structure_id == structure_id)


def structure_kind(db: Session, row: MfgStructure) -> str:
    return structure_type_ids(db).get(row.type_id or 0, "")


def families(row: MfgStructure) -> set[str]:
    try:
        f = json.loads(row.rig_families) if row.rig_families else None
    except ValueError:
        f = None
    return set(f) if f is not None else set(MFG_FAMILIES) | set(REACTION_FAMILIES)


def pinned(db: Session, system_id: int, activity: str) -> MfgStructure | None:
    name = PIN_COLS.get(activity, "pinned_manufacturing")
    col = getattr(MfgStructure, name)
    return memo.remember(db, ("pinned", system_id, name), lambda: db.scalar(
        select(MfgStructure).where(MfgStructure.system_id == system_id, col.is_(True))))


def cost_index(db: Session, system_id: int, activity: str) -> tuple[float, str]:
    """(index as a fraction, source) for a system: your override, else ESI's."""
    s = settings(db)
    ov = s["index_overrides"].get(f"{system_id}:{activity}")
    if ov not in (None, ""):
        return float(ov) / 100, "override"
    # every activity's index for the system comes in one read
    by_act = memo.remember(db, ("cost_index", system_id), lambda: dict(db.execute(
        select(CostIndex.activity, CostIndex.cost_index).where(CostIndex.system_id == system_id)).all()))
    esi_index = by_act.get(activity)
    return (esi_index, "esi") if esi_index is not None else (0.0, "missing")


def facility(db: Session, system: MapSystem | None, activity: str, fam: str) -> calc.Facility:
    """The pinned structure in a system for an activity, as the engine needs it."""
    act_key = "reaction" if activity == "reaction" else "manufacturing"
    row = pinned(db, system.system_id, act_key) if system else None
    band = calc.security_band(system.security if system else None, system.system_id if system else None)
    idx, src = cost_index(db, system.system_id, act_key) if system else (0.0, "missing")
    sname = system.name if system else ""
    if row is None:
        return calc.Facility("NPC", band, "none", "none", False, 0.0, idx, calc.SCC_SURCHARGE,
                             name="no structure pinned", system=sname, index_src=src)
    return calc.Facility(structure_kind(db, row) or "NPC", band, row.me_rig, row.te_rig,
                         fam in families(row), row.tax, idx, calc.SCC_SURCHARGE, name=row.name,
                         system=sname, index_src=src)


# ------------------------------------------------------------------ public ESI data

async def refresh_public() -> dict:
    """Cost indices for every system and CCP's adjusted prices (both public, hourly)."""
    out = {}
    try:
        systems = await esi.get("/industry/systems")
        now = utcnow()
        rows = [{"system_id": s["solar_system_id"], "activity": c["activity"],
                 "cost_index": c["cost_index"], "updated_at": now}
                for s in systems or [] for c in s.get("cost_indices", [])]
        with session_scope() as db:
            db.execute(delete(CostIndex))
            for i in range(0, len(rows), 2000):
                db.execute(insert(CostIndex), rows[i:i + 2000])
            db.commit()
        out["indices"] = len(rows)
    except esi.EsiError as e:
        log.info("Cost indices unavailable: %s", e)
        out["indices_error"] = str(e)[:120]
    try:
        prices = await esi.get("/markets/prices")
        now = utcnow()
        rows = [{"type_id": p["type_id"], "adjusted": p.get("adjusted_price"),
                 "average": p.get("average_price"), "updated_at": now} for p in prices or []]
        with session_scope() as db:
            db.execute(delete(AdjustedPrice))
            for i in range(0, len(rows), 2000):
                db.execute(insert(AdjustedPrice), rows[i:i + 2000])
            db.commit()
        out["prices"] = len(rows)
    except esi.EsiError as e:
        log.info("Adjusted prices unavailable: %s", e)
        out["prices_error"] = str(e)[:120]
    await _discover_facilities()
    with session_scope() as db:
        _set_json(db, PUBLIC_KEY, dict(out, at=utcnow().isoformat()))
        db.commit()
    return out


async def _discover_facilities(budget: int = 20) -> None:
    """Name the structures your industry jobs run in, so they can be picked as hubs."""
    from app.esi import resolver
    with session_scope() as db:
        ids = {i for i in db.scalars(select(IndustryJob.facility_id).distinct()) if i}
        todo = [i for i in ids if i > 100_000_000 and (
            (loc := db.get(Location, i)) is None or loc.type_id is None)]
        b = resolver.LookupBudget(budget)
        for i in todo:
            await resolver.resolve_location(db, i, None, b, source="industry jobs")
        db.commit()


def public_status(db: Session) -> dict:
    st = _get_json(db, PUBLIC_KEY, {})
    st["indices"] = db.query(CostIndex).count()
    st["prices"] = db.query(AdjustedPrice).count()
    return st


def adjusted_prices(db: Session, ids) -> dict[int, float]:
    ids = set(ids)
    return {p.type_id: p.adjusted for p in db.scalars(
        select(AdjustedPrice).where(AdjustedPrice.type_id.in_(ids))) if p.adjusted} if ids else {}


# ------------------------------------------------------------------ projects

def draft(db: Session) -> MfgProject:
    me = owner.current()
    row = db.scalar(select(MfgProject).where(MfgProject.is_draft.is_(True), MfgProject.owner_id == me))
    if row is None:
        row = MfgProject(name="Unsaved build", data=json.dumps({"rows": []}), is_draft=True, owner_id=me,
                         created_at=utcnow(), updated_at=utcnow())
        db.add(row)
        db.flush()
    return row


def project_data(row: MfgProject) -> dict:
    try:
        d = json.loads(row.data or "{}")
    except ValueError:
        d = {}
    d.setdefault("rows", [])
    d.setdefault("buy", [])
    d.setdefault("overrides", {})
    for r in d["rows"]:
        r.pop("enabled", None)     # the on/off box is gone: every row counts
    return d


# How parts made on top of the need are sold: at Jita buy, at Jita sell, in the Fountain market
# (one tick under its cheapest sell, less your Fountain fees), or not at all (kept as stock).
SPARE_SELL = ("jbv", "jsv", "fountain", "keep")

# Kept with a list, but no part of what it builds: the committed build it shows (planner.own).
LIST_MARKS = ("build_id", "began")


def same_list(a: dict, b: dict) -> bool:
    """Whether two lists hold the same thing: the items and every choice made on them. Which
    saved project a list came from, the build it belongs to, and what a page adds for its
    own use (keys starting with an underscore), do not count."""
    skip = ("project_id",) + LIST_MARKS

    def plain(d: dict) -> str:
        return json.dumps({k: v for k, v in (d or {}).items() if k not in skip and not str(k).startswith("_")},
                          sort_keys=True, default=str)
    return plain(a) == plain(b)


def save_project_data(row: MfgProject, data: dict) -> None:
    if getattr(row, "is_draft", False) and not data.get("rows"):
        for k in LIST_MARKS:                          # emptied: the next list is a new plan
            data.pop(k, None)
    data.pop("began", None)                           # (0.12.9 kept a day here; a build keeps its own now)
    row.data = json.dumps(data)
    row.updated_at = utcnow()


# ------------------------------------------------------------------ working it out

@dataclass
class Result:
    plan: calc.Plan                    # after stockpile and running jobs
    before: calc.Plan                  # as if nothing were on hand
    names: dict[int, str]
    types: dict[int, SdeType]
    price: dict[int, float]            # buying, ISK each (incl. shipping where set)
    price_detail: dict[int, dict]
    adjusted: dict[int, float]
    material_cost: float               # to buy now
    material_cost_before: float
    job_cost: float
    job_cost_before: float
    bpc_cost: float                    # copies you pay for, per run
    bpc_each: dict[int, float]         # product -> ISK per run
    sell: dict[int, dict]              # build-list products: gross / net / source
    sell_gross: float
    sell_net: float
    hubs: dict[str, MapSystem | None]
    missing_adjusted: set[int]
    stock: dict[int, int]
    stockpile: str
    jobs_running: dict[int, list]
    stock_start: float                 # value of the relevant stock before
    stock_used: float
    stock_end: float                   # after: start - used + spares made
    spare_value: float
    coverage: list[dict]
    prices_at: object                  # oldest Jita price used (datetime | None)
    assets_at: tuple
    all_ids: set[int]
    hauls: list[dict]                  # per structure to haul from (see mfg_supply.haul_lists)
    hauling: bool                      # True: hauls are part of the plan; False: suggestions
    home_watch: int | None             # (old builds) the watched place built at
    build_site: int | None             # the structure built at
    gas: list[dict]                    # raw vs compressed gas (see gas_options)
    alchemy: list[dict]                # normal vs unrefined reactions (see alchemy_options)
    alchemy_credit: float              # byproducts of the unrefined reactions chosen, ISK
    stock_places: dict = None          # {watch id: units on hand there} (all watched places)
    manual: dict = None                # pasted stock {type: units}
    manual_bad: list = None            # pasted names that aren't items
    never: set = None                  # made items the settings say to always buy
    always: set = None                 # components: always built, valued at build cost
    site_units: dict = None            # {structure: units in the chosen watched places}
    react_site: int | None = None      # where reactions run, if not the build structure
    site_warn: list = None             # hubs with no structure marked for a job type
    build_in: dict = None              # {product: system id} items moved to another hub
    hangar_leads: dict = None          # {product: [who holds its materials where]}
    auto_in: set = None                # moved by itself because someone holds the materials there
    item_site: dict = None             # {product: structure} for items built away from the build structure
    split_cmp: dict = None             # splitting jobs vs not (see split_compare)
    bpc_cost_before: float = 0.0       # copies for the whole build, as if nothing were on hand
    unpriced: list = None              # products on the list with no sale price (type ids)
    unpriced_mats: list = None         # materials with no price at all (no Jita price, no CCP average, none set): they count as 0
    no_index: list = None              # jobs priced without a system cost index: [{system, activity}] (fee = tax and surcharge only)
    jobs_elsewhere: int = 0            # running jobs for this build's items outside your hubs (not counted)
    no_haul: list = None               # stock left where it is and bought instead: [{type_id, name, site_id, label, system, qty}]
    fountain_cheaper: list = None      # partly cheaper in the home market, not taken: [{type_id, name, qty, usual, top, units, avg, saves, listed}]
    fountain_bought: list = None       # bought in the home market: [{type_id, name, units, avg, rest, saves, auto}]
    home_at: object = None             # oldest Fountain price used (datetime | None)
    sold_units: dict = None            # {product: units on the build list}
    bpc_auto: dict = None              # copy cost taken from the invention advisor: {product: {per_run, decryptor, chance, runs, me, te}}
    bpc_own: dict = None               # copy cost from the copy job's fee, for originals you hold: {product: ISK a run}
    haul_cost: float = 0.0             # jump fuel for this build's hauls between systems (see mfg_haul)
    haul_legs: list = None             # the round trips that fuel pays for: [{from, to, stage, out_m3, back_m3, ship, trips, fuel, isk, pilot, hull, ly}]
    haul_unpriced: int = 0             # hauls between systems that could not be priced (no jump pilot or route)
    spare_sold: list = None            # parts made on top of the need, and what they bring in: [{type_id, units, how, each, isk}]
    spare_sale: float = 0.0            # ...in all: counted in the profit
    stock_sites: dict = None           # {structure: {type: units}} the stock this build counts, where it lies

    @property
    def total(self) -> float:
        return self.material_cost + self.job_cost + self.bpc_cost + self.haul_cost

    @property
    def highsec_reactions(self) -> list[str]:
        """Systems where this build plans reactions in high security space. The game does not
        allow reactions there, so those jobs cannot be installed."""
        return sorted({st.facility.system or st.facility.name for st in self.before.steps
                       if st.recipe.activity == "reaction" and st.facility.band == "high"})

    @property
    def total_before(self) -> float:
        return self.material_cost_before + self.job_cost_before + self.bpc_cost_before + self.haul_cost

    @property
    def profit(self) -> float | None:
        """Net sales less the full cost (stock counted at market value). None while any
        product has no sale price (its sale would count as nothing) or any material has no
        price at all (it would cost nothing): the figure would be wrong either way.
        The one profit figure: every page shows this, and cost_lines() is what it is made of."""
        if not self.sell_net or self.unpriced or self.unpriced_mats:
            return None
        return self.sell_net + self.spare_sale - self.total_before

    def cost_lines(self) -> list[tuple[str, float, str]]:
        """What the whole build costs, line by line: (label, ISK, what it is). They add up
        to total_before, the cost profit is worked out from. Every breakdown uses these."""
        return [("Materials to buy", self.material_cost, "at the prices on the Prices tab"),
                ("Materials from stock", max(0.0, self.material_cost_before - self.material_cost),
                 "what you already own, counted at market value"),
                ("Job fees", self.job_cost_before, "index, facility tax and SCC for every job"),
                ("Blueprint copies", self.bpc_cost_before, "the cost per run you've set, or what inventing the copy costs"),
                ("Jump fuel", self.haul_cost, "isotopes for the jump freighter trips between your hubs")]

    def sale_lines(self) -> list[tuple[str, float]]:
        """What selling takes off the sale: market fees, and shipping the products out."""
        export = sum(n * ((self.sell.get(t) or {}).get("export") or 0) for t, n in self.sold_units.items())
        return [("Market fees", max(0.0, self.sell_gross - self.sell_net - export)), ("Shipping out", export)]


def build_costs(plan: calc.Plan, price: dict[int, float], which: set[int]) -> dict[int, float]:
    """ISK per unit to build each item in `which`: its materials (made ones at their own
    build cost, bought ones at their price) plus its share of the job fees."""
    steps = {st.type_id: st for st in plan.steps if st.row is None}
    for st in plan.steps:
        steps.setdefault(st.type_id, st)
    memo: dict[int, float] = {}

    def unit(t: int, depth: int = 0) -> float:
        if t in memo:
            return memo[t]
        st = steps.get(t)
        if st is None or depth > 20:
            return price.get(t, 0.0)
        made = st.runs * st.recipe.units_per_run
        if not made:
            return price.get(t, 0.0)
        isk = sum(q * unit(m, depth + 1) for m, q in st.materials.items())
        isk += st.fee.total if st.fee else 0.0
        memo[t] = isk / made
        return memo[t]
    return {t: unit(t) for t in which if t in steps}


def tree_types(rec: dict[int, calc.Recipe], rows: list[dict]) -> set[int]:
    """Every type that could appear under the build list."""
    seen, stack = set(), [r["type_id"] for r in rows]
    while stack:
        t = stack.pop()
        if t in seen:
            continue
        seen.add(t)
        if t in rec:
            stack.extend(rec[t].materials)
    return seen


HANGAR_MIN_COVER = 0.25      # a character "has the materials" when they hold this share (by value)


def hangar_leads(db: Session, steps, price: dict[int, float], finals: set[int]) -> dict[int, list[dict]]:
    """Who already has the materials for an item, in a hub's structure: {product: [{character,
    structure, system, cover}]}, best first. Only characters who can build it count, and only
    hubs with a manufacturing structure set up (the final products stay home). Characters outside
    the home corps lead only when no home-corp character has the skills."""
    from app.services import mfg_slots
    hubs = {}
    for h in hub_systems(db):
        row = pinned(db, h.system_id, "manufacturing")
        if row is not None and row.structure_id:
            hubs[row.structure_id] = h
    held = supply.character_hangars(db, set(hubs))
    if not held:
        return {}
    bs, _skipped = mfg_slots.builders(db, set(), True)
    by_char = {b.character.character_id: b for b in bs}
    reqs = mfg_slots.requirements(db, {st.recipe.blueprint_type_id for st in steps})
    need: dict[int, dict[int, int]] = {}
    bp: dict[int, int] = {}
    for st in steps:
        if st.recipe.activity != "manufacturing" or st.type_id in finals:
            continue
        bp[st.type_id] = st.recipe.blueprint_type_id
        m = need.setdefault(st.type_id, {})
        for t, q in st.materials.items():
            m[t] = m.get(t, 0) + q
    out: dict[int, list[dict]] = {}
    for tid, m in need.items():
        total = sum(q * (price.get(t) or 1.0) for t, q in m.items())
        if total <= 0:
            continue
        req = reqs.get((bp[tid], "manufacturing"), {})
        # Someone in a home corp can build it: then only home characters can lead. A character
        # outside the home corps (your main, say) leads only for what nobody at home can build.
        home_can = any(b.home and b.can(req) for b in bs)
        cands = []
        for (cid, site), have in held.items():
            b = by_char.get(cid)
            if b is None or not b.can(req) or (home_can and not b.home):
                continue
            cover = sum(min(have.get(t, 0), q) * (price.get(t) or 1.0) for t, q in m.items()) / total
            if cover >= HANGAR_MIN_COVER:
                cands.append({"character_id": cid, "name": b.character.name, "structure_id": site,
                              "system_id": hubs[site].system_id, "hub": hubs[site].name, "cover": cover})
        if cands:
            out[tid] = sorted(cands, key=lambda c: (-c["cover"], c["name"]))
    return out


# ---- One costing for every page ------------------------------------------------------
# Every step of the Build page, Home and the scale check cost the same build. It is costed once and kept until something it rests on changes:
#   * the build list and its choices, the settings, the account    -> part of the key
#   * anything in the database (prices, stock, jobs, structures…)  -> write_generation()
#   * the clock (how fresh a price or an order book is)            -> RESULT_TTL
# What is kept is a pickled copy, and every reader gets its own unpickled one, so no page
# can change what another page is given.
RESULT_TTL = 60.0                  # seconds: what follows the clock (slot plan, hand-overs)
COSTING_TTL = 300.0                # seconds: a costed build, while nothing it was worked out from is written
RESULT_KEEP = 12                   # builds kept (a draft, its unsplit twin, a 2x check…)


class _Costed:
    """Kept results by key, newest last. Thread-safe: pages render in worker threads. Each one
    remembers the tables it was worked out from and how often those had been written: it is
    good while that number stands (whatever else is written) and for `ttl` seconds at most."""

    def __init__(self, keep: int = RESULT_KEEP, ttl: str = "RESULT_TTL") -> None:
        self._items: OrderedDict[tuple, tuple[float, bytes, frozenset, int]] = OrderedDict()
        self._lock = threading.Lock()
        self._keep, self._ttl = keep, ttl               # ttl: the name of this module's setting, read each time
        self.hits = self.misses = 0

    def get(self, key: tuple) -> "Result | None":
        with self._lock:
            got = self._items.get(key)
            if got is None or time.monotonic() - got[0] > globals()[self._ttl] or write_generation(got[2]) != got[3]:
                self._items.pop(key, None)
                self.misses += 1
                return None
            self._items.move_to_end(key)
            self.hits += 1
            blob, tables = got[1], got[2]
        note_reads(tables)                  # what is built on this kept result rests on its tables too
        return pickle.loads(blob)

    def put(self, key: tuple, res: "Result", tables=()) -> None:
        tables = frozenset(tables) | RESTS_ON
        try:
            blob = pickle.dumps(res, protocol=pickle.HIGHEST_PROTOCOL)
        except Exception:                               # never fail a page over the cache
            log.warning("costed build could not be kept", exc_info=True)
            return
        with self._lock:
            self._items[key] = (time.monotonic(), blob, tables, write_generation(tables))
            self._items.move_to_end(key)
            while len(self._items) > self._keep:
                self._items.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


# What a costed build always rests on, read or not this time (a row already loaded in the
# session is not asked for again, so it would not show among the tables read): the build and
# its settings, who can build, what is on hand and running, and the prices.
RESTS_ON = frozenset({"settings", "mfg_projects", "mfg_structures", "mfg_price_notes", "accounts", "characters",
                      "corporations", "character_skills", "assets", "asset_nodes", "asset_watches", "industry_jobs",
                      "blueprints", "market_prices", "adjusted_prices", "cost_indices", "material_targets"})
_costed = _Costed(ttl="COSTING_TTL")
# What a page works out FROM a costed build (the slot plan, the buy lists and hand-overs, the
# hub comparison): kept by the same rules, a few parts for each of a few builds. These follow
# the clock more closely (which slot is free now), so they are kept a minute at most.
_parts = _Costed(keep=60)


def _digest(obj) -> str:
    return hashlib.sha1(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _costed_once(db: Session, data: dict) -> "Result":
    """The build costed (see _compute_alch), from the kept copy when nothing it rests on
    changed. A session holding changes of its own that are not committed yet always costs
    afresh and keeps nothing: what it sees is not what everyone else would."""
    from app import timing
    if has_unsaved_writes(db):
        timing.note("costing", "worked out - unsaved changes")
        return _compute_alch(db, data)
    plain = {k: v for k, v in data.items() if not (k in ("_reserved", "_reserved_bp", "_reserved_jobs", "_spare", "_own_units", "_own_rows", "_own_parts") and not v)}
    key = (owner.current(), _digest(settings(db)), _digest(plain))
    res = _costed.get(key)
    timing.note("costing", "kept" if res is not None else "worked out")
    if res is None:
        before = write_generation()
        with reads() as tables:
            res = _compute_alch(db, data)
        if write_generation() == before:            # nothing was written while it was worked out
            _costed.put(key, res, tables)
    return res


def build_key(db: Session, data: dict) -> tuple | None:
    """What a costed build is told apart by, as _costed_once keys it: the account, the
    settings and the build. (What it was read from is remembered with each kept result.)
    None while this session holds changes that are not committed yet (nothing is kept then)."""
    if has_unsaved_writes(db):
        return None
    plain = {k: v for k, v in data.items() if not (k in ("_reserved", "_reserved_bp", "_reserved_jobs", "_spare", "_own_units", "_own_rows", "_own_parts") and not v)}
    return (owner.current(), _digest(settings(db)), _digest(plain))


def kept_part(key: tuple | None, name: str, make):
    """make()'s result, from the kept copy while nothing the build rests on has changed (see
    build_key and RESULT_TTL). For the heavy parts of a page that are worked out from the
    costed build and the database alone, such as the slot plan: every step of the Build page
    asks for the same ones. The reader gets a copy of its own. make() must not depend on the
    request, and may depend on the clock only as loosely as the costing does (a minute)."""
    if key is None:
        return make()
    full = (name, *key)
    got = _parts.get(full)
    if got is None:
        before = write_generation()
        with reads() as tables:
            got = make()
        if write_generation() == before:            # nothing was written while it was worked out
            # A part is made from the costed build too, so it rests on all a costing reads.
            _parts.put(full, got, tables | _costing_tables(key))
    return got


def _costing_tables(key: tuple) -> frozenset:
    """The tables the kept costing for this build was read from (none kept: every table a
    costing can rest on is in RESTS_ON, and the rest it read is unknown, so the part is
    dropped on any write: see kept_part)."""
    with _costed._lock:
        got = _costed._items.get(key)
    return got[2] if got is not None else frozenset({"*"})


def compute(db: Session, data: dict, compare_split: bool = True) -> Result:
    """The build, costed. With "auto unrefined" on, a first pass finds the reaction products
    that are cheaper the unrefined way and the build is planned with those (unless you
    picked the normal route for them). compare_split: with job splitting on, also cost the
    build unsplit for the comparison box; off where the box isn't shown. Every page that
    costs the same build shares one costing (see _costed_once), and so does the unsplit
    twin. The result is the caller's own copy."""
    res = _costed_once(db, data)
    s = settings(db)
    if compare_split and (s.get("reaction_split_days") or s.get("mfg_split_days")) and not data.get("_nosplit"):
        res.split_cmp = split_compare(res, _costed_once(db, {**data, "_nosplit": True}))
    return res


def _job_time(st: calc.Step, runs: int) -> float:
    """A job's length as the plan counts it (calc.planned_time: the same sum that splits jobs)."""
    return calc.planned_time(st.recipe, runs, st.te, st.facility)


def _longest(plan: calc.Plan, activity: str | None = None) -> float:
    return max((_job_time(st, r)
                for st in plan.steps for r in st.jobs
                if activity is None or st.recipe.activity == activity), default=0.0)


def split_compare(res: "Result", base: "Result") -> dict:
    """What splitting jobs does against the same build left as it was: more jobs, shorter
    ones, and what the extra rounding costs in materials and profit."""
    jobs = lambda r, a: sum(len(st.jobs) for st in r.before.steps if st.recipe.activity == a)
    out = {"jobs": {a: (jobs(base, a), jobs(res, a)) for a in ("reaction", "manufacturing")},
           "longest": {a: (_longest(base.before, a), _longest(res.before, a)) for a in ("reaction", "manufacturing")},
           "materials": (base.material_cost_before, res.material_cost_before),
           "cost": (base.total_before, res.total_before),
           "profit": (base.profit, res.profit),
           "base": base}
    out["extra"] = res.total_before - base.total_before
    # Where the extra rounding lands: per item, the materials bought for the split jobs vs the unsplit ones.
    b_steps = {st.type_id: st for st in base.before.steps}
    rows = []
    for st in res.before.steps:
        b = b_steps.get(st.type_id)
        if b is None or len(b.jobs) == len(st.jobs):
            continue
        extra = sum(res.price.get(m, 0.0) * (q - b.materials.get(m, 0)) for m, q in st.materials.items())
        rows.append({"type_id": st.type_id, "name": res.names.get(st.type_id, str(st.type_id)),
                     "activity": st.recipe.activity, "jobs": (len(b.jobs), len(st.jobs)),
                     "longest": (max((_job_time(b, r) for r in b.jobs), default=0.0),
                                 max((_job_time(st, r) for r in st.jobs), default=0.0)),
                     "extra": extra})
    out["rows"] = sorted(rows, key=lambda r: -r["extra"])
    out["changed"] = out["jobs"]["reaction"][0] != out["jobs"]["reaction"][1] or \
        out["jobs"]["manufacturing"][0] != out["jobs"]["manufacturing"][1]
    p0, p1 = out["profit"]
    out["turned_loss"] = p0 is not None and p1 is not None and p0 >= 0 > p1
    out["is_loss"] = p1 is not None and p1 < 0
    return out


def _compute_alch(db: Session, data: dict) -> "Result":
    s = settings(db)
    if not s.get("auto_unrefined"):
        return _compute(db, data)
    first = _compute(db, data)
    off = {int(x) for x in data.get("alchemy_off") or []}
    picked = {int(x) for x in data.get("alchemy") or []}
    auto = {o["product"] for o in first.alchemy if o["best"] == "alchemy"} - off - picked
    if not auto:
        return first
    import copy
    d2 = copy.deepcopy(data)
    d2["alchemy"] = sorted(picked | auto)
    res = _compute(db, d2)
    for o in res.alchemy:
        o["auto"] = o["product"] in auto
    return res


def _compute(db: Session, data: dict) -> Result:
    s = settings(db)
    rec = recipes(db)
    by_name = {h.name: h for h in hub_systems(db)}
    m_name = data.get("build_hub") or s["build_hub"]
    m_hub = by_name.get(m_name)
    r_hub = by_name.get(data.get("reaction_hub") or s["reaction_hub"])
    fac_cache: dict[tuple[str, str, int], calc.Facility] = {}
    # Items you moved to another hub ("Build in"): {product type: system id}. Planning-only
    # hubs (a monthly window) are compared but never built in.
    plan_only = {h.system_id for h in hub_systems(db) if h.name in (s.get("planning_hubs") or [])}
    hub_by_id = {h.system_id: h for h in hub_systems(db)}
    finals = {r["type_id"] for r in data["rows"]}          # never moved by itself (you can move it)
    build_in = {int(k): int(v) for k, v in (data.get("build_in") or {}).items()
                if int(v) in hub_by_id and int(v) not in plan_only}
    sup_now = {h.system_id for h in hub_systems(db) if h.name in (s.get("super_hubs") or [])}
    if sup_now:
        sg = supply.groups_for(db, set(build_in))
        build_in = {t: v for t, v in build_in.items() if v not in sup_now or sg.get(t) in SUPER_GROUPS}
    # Supers and titans: only the final hull's install job runs in the alliance's hub (unless
    # you moved it yourself); components, parts and reactions stay in your other hubs.
    super_ids = {h.system_id for h in hub_systems(db) if h.name in (s.get("super_hubs") or [])
                 and h.system_id not in plan_only}
    if super_ids:
        fgroups = supply.groups_for(db, finals)
        target = next(h.system_id for h in hub_systems(db) if h.system_id in super_ids)
        for t in finals:
            if fgroups.get(t) in SUPER_GROUPS:        # always: a super or a titan cannot be built anywhere else
                build_in[t] = target
    bp_type = {r.blueprint_type_id: t for t, r in rec.items()}

    def facility_for(recipe: calc.Recipe) -> calc.Facility:
        hub = r_hub if recipe.activity == "reaction" else m_hub
        if recipe.activity != "reaction":
            moved = build_in.get(bp_type.get(recipe.blueprint_type_id, 0))
            if moved:
                hub = hub_by_id[moved]
        key = (recipe.activity, recipe.family, hub.system_id if hub else 0)
        if key not in fac_cache:
            fac_cache[key] = facility(db, hub, recipe.activity, recipe.family)
        return fac_cache[key]

    # Unrefined (alchemy) routes: the chosen products are planned the unrefined way; the
    # rest are compared against it, so their inputs get priced too.
    routes = alchemy_routes(db)
    chosen_alch = {int(x) for x in data.get("alchemy") or []}
    a_yield = float(s.get("alchemy_yield") or 50)
    rec_plain = rec
    rec, _ = alchemy_recipes(rec_plain, routes, chosen_alch, a_yield)
    seen = tree_types(rec_plain, data["rows"]) | tree_types(rec, data["rows"])
    for x in [x for x in seen if x in routes]:
        seen |= set(routes[x].recipe.materials) | set(routes[x].reproc)
    variants = compressed_variants(db)
    seen |= {variants[t] for t in seen if t in variants}        # priced too, to compare
    tinfo0 = types(db, seen)
    adjusted = adjusted_prices(db, seen)
    price, detail = supply.material_prices(db, seen, s, m_name, adjusted)
    over = {int(k): calc.Settings(v.get("me", s["me"]), v.get("te", s["te"]), v.get("bpo", False),
                                  v.get("runs_per_job")) for k, v in data["overrides"].items()}
    rows = [{"type_id": r["type_id"], "units": r["units"], "me": r["me"], "te": r["te"],
             "bpo": r.get("bpo", False), "runs_per_job": row_runs(r)}
            for r in data["rows"]]
    groups = supply.groups_for(db, seen)
    # Components are built by default; the user can flip one to Buy on the production tree.
    always = {t for t in seen if t in rec and groups.get(t, "") in supply.ALWAYS_BUILD_GROUPS
              and t not in set(data["buy"])}
    never = {t for t in seen if t in rec and t not in always and supply.rule_hit(
        s.get("never_build") or [], t, groups.get(t, ""), tinfo0[t].name if t in tinfo0 else "")}
    # A row you put on the build list is built even when its item is on the Never build list
    # (that list is about parts of other things); only Buy set on the row itself buys it.
    args = dict(buy=(set(data["buy"]) | never) - always, row_buy=set(data["buy"]) - always,
                default=calc.Settings(s["me"], s["te"]),
                reaction_runs=s["reaction_runs"],
                make_total={int(t): int(n) for t, n in (data.get("make_total") or {}).items() if n},
                split_days=None if data.get("_nosplit") else
                ({"reaction": float(data["_split"]), "manufacturing": float(data["_split"])} if data.get("_split") else
                 {"reaction": float(s.get("reaction_split_days") or 0), "manufacturing": float(s.get("mfg_split_days") or 0)}))
    before = calc.plan(rows, rec, over, facility_for, adjusted, price, **args)
    # Who already holds the materials where a hub can build: that character builds it, and
    # the item is built in their hub unless you picked a place yourself (or moved it back).
    leads = hangar_leads(db, before.steps, price, finals) if data.get("auto_hangar", True) else {}
    auto_in: set[int] = set()
    default_sys = m_hub.system_id if m_hub else None
    for t, cands in leads.items():
        top = cands[0]
        if (str(t) not in (data.get("build_in") or {}) and t not in build_in and top["system_id"] != default_sys
                and top["system_id"] in hub_by_id and top["system_id"] not in plan_only
                and top["system_id"] not in super_ids):
            build_in[t] = top["system_id"]
            auto_in.add(t)
    if auto_in:
        before = calc.plan(rows, rec, over, facility_for, adjusted, price, **args)
    choice = supply.stock_choice(data)
    by_site = supply.stock_by_site(db) if choice["mode"] == "watched" else {}
    chosen_sites = {k: d for k, d in by_site.items() if k[0] not in choice["off"]}
    places: dict[int, dict[int, int]] = {}            # per watched place, for the place picker
    for (w, _site), d in by_site.items():
        acc = places.setdefault(w, {})
        for t, n in d.items():
            acc[t] = acc.get(t, 0) + n
    chosen_places = {w: d for w, d in places.items() if w not in choice["off"]}
    # Built at a structure: stock in that structure (any container) is on hand; stock in
    # other structures can be hauled over (on by default).
    # Where jobs run comes from Settings: the structure marked Manufacturing in the Build
    # system, the one marked Reactions in the Reactions system, and the Manufacturing
    # structure of any hub an item was moved to. Stock in any of them is on hand.
    home_wid = None
    site_warn: list[dict] = []
    site = rsite = None
    item_site: dict[int, int] = {}
    if choice["mode"] == "watched":
        for hub, act, label in ((m_hub, "manufacturing", "Manufacturing"), (r_hub, "reaction", "Reactions")):
            if hub is None:
                continue
            row = pinned(db, hub.system_id, act)
            if row is None:
                site_warn.append({"system": hub.name, "system_id": hub.system_id, "what": label})
            elif act == "manufacturing":
                site = row.structure_id
            else:
                rsite = row.structure_id
        for t, sid in build_in.items():
            row = pinned(db, sid, "manufacturing")
            if row is None:
                site_warn.append({"system": hub_by_id[sid].name, "system_id": sid, "what": "Manufacturing"})
            else:
                item_site[t] = row.structure_id
        if site is None:
            rsite = None
            item_site = {}
    if site_warn:
        seen_w = set()
        site_warn = [w for w in site_warn if (k := (w["system"], w["what"])) not in seen_w and not seen_w.add(k)]
    hauling = bool(site and data.get("haul", True))
    # The structures your hubs build in are always yours to haul between, whatever the
    # "haul from other stockpiles" switch says: picking another build hub never hides them.
    hub_sites = set()
    if site:
        for h in hub_by_id.values():
            for act in ("manufacturing", "reaction"):
                row = pinned(db, h.system_id, act)
                if row is not None and row.structure_id:
                    hub_sites.add(row.structure_id)
    rsite = rsite if rsite and rsite != site else None
    homes = {site, rsite, *item_site.values()} - {None}
    on_hand: dict[int, int] = {}
    at_home: dict[int, dict[int, int]] = {h: {} for h in homes}
    others: dict[int, dict[int, int]] = {}            # {structure: {type: units}}
    site_places: dict[int, list[str]] = {}
    labels = {w.id: w.label or f"Watched {w.kind}" for w in supply.stockpiles(db)} if by_site else {}
    # Parts and materials another build you already committed still needs, and the products
    # its own jobs have made (Planner).
    held = {int(t): int(n) for t, n in (data.get("_reserved") or {}).items() if n and int(n) > 0}
    # Running jobs feed the build only where you build: in the hubs set in Settings.
    far_jobs: list = []
    # (Read even when running jobs are not counted: what is held comes off them all the same.)
    coming, jobs = (supply.running_jobs(db, rec, set(hub_by_id), far_jobs, data.get("_reserved_jobs"))
                    if data.get("use_jobs", True) or held else ({}, {}))
    # What an older build makes on top of its own need ("How many") is on its way too.
    for t, n in (data.get("_spare") or {}).items():
        if int(n) > 0 and (data.get("use_jobs", True) or held):
            coming[int(t)] = coming.get(int(t), 0) + int(n)
    # What is held comes off the hangars first (home structures before the others): the older
    # build takes the parts that are there, not the ones in a job that ends tomorrow.
    if any(held.values()):
        chosen_sites = {k: dict(d) for k, d in chosen_sites.items()}
        for home_first in (True, False):
            for (_w, st), d in chosen_sites.items():
                if (not site or st in homes) != home_first:
                    continue
                for t in [t for t in d if held.get(t)]:
                    take = min(d[t], held[t])
                    d[t] -= take
                    held[t] -= take
    # Only what the hangars do not cover comes off what is on its way, and never off the
    # jobs of the build on screen: what it installed is its own.
    own_units = {int(t): int(n) for t, n in (data.get("_own_units") or {}).items()}
    for t in [t for t in coming if held.get(t)]:
        take = min(max(0, coming[t] - own_units.get(t, 0)), held[t])
        coming[t] -= take
        held[t] -= take
    if not data.get("use_jobs", True):
        coming, jobs, far_jobs = {}, {}, []
    # "Buy instead": stock you chose to leave where it is, per item and place. It is not
    # counted for this build, so the plan buys that much more.
    no_haul = {int(t): {int(x) for x in v} for t, v in (data.get("no_haul") or {}).items()}
    left_there: dict[tuple[int, int], int] = {}
    for (w, st), d in chosen_sites.items():
        home = not site or st in homes
        for t, n in d.items():
            if home:
                on_hand[t] = on_hand.get(t, 0) + n
                if site:
                    at_home[st][t] = at_home[st].get(t, 0) + n
            elif st in no_haul.get(t, ()):
                left_there[(t, st)] = left_there.get((t, st), 0) + n
            else:
                o = others.setdefault(st, {})
                o[t] = o.get(t, 0) + n
        if site and not home and labels.get(w) and labels[w] not in site_places.setdefault(st, []):
            site_places[st].append(labels[w])
    manual, manual_bad = (supply.manual_stock(db, choice["manual"])
                          if choice["mode"] != "none" and choice["manual"].strip() else ({}, []))
    for t, n in manual.items():
        on_hand[t] = on_hand.get(t, 0) + n
        if site:
            at_home[site][t] = at_home[site].get(t, 0) + n
    which = choice["mode"] if (chosen_places or manual) else ""
    pool = others if hauling else {st: d for st, d in others.items() if st in hub_sites}
    far = {st: d for st, d in others.items() if st not in pool}
    for d in pool.values():
        for t, n in d.items():
            on_hand[t] = on_hand.get(t, 0) + n
    # A committed build's own product jobs: {item: (units made or being made, of them still in a job)}.
    own_rows = {int(t): (int(v[0]), int(v[1])) for t, v in (data.get("_own_rows") or {}).items() if v and v[0]}
    # And its parts with a "How many": {part: (units already delivered, units on top of the whole build's need)}.
    own_parts = {int(t): (int(v[0]), int(v[1])) for t, v in (data.get("_own_parts") or {}).items() if v}
    p = calc.plan(rows, rec, over, facility_for, adjusted, price, stock=on_hand, in_production=coming, rows_started=own_rows,
                  parts_done=own_parts, **args) if (on_hand or coming or own_rows or own_parts) else before

    bpc_notes = supply.latest_notes(db, "bpc", {st.type_id for st in before.steps})
    bpc_each = {t: n.value for t, n in bpc_notes.items()}
    # A copy that is invented costs what inventing it costs, unless you typed a cost per run
    # yourself (clearing yours goes back to this).
    from app.services import invention_advisor
    bpc_auto = invention_advisor.copy_costs(db, {
        st.type_id for st in before.steps
        if not st.bpo and st.recipe.activity == "manufacturing" and not bpc_each.get(st.type_id)})
    bpc_each.update({t: v["per_run"] for t, v in bpc_auto.items()})
    # A copy you make from an original you hold costs its copy job's fee a run (again unless
    # you typed a cost yourself).
    bpc_own = invention_advisor.own_copy_costs(db, {
        st.type_id: st.recipe.blueprint_type_id for st in before.steps
        if not st.bpo and st.recipe.activity == "manufacturing" and not bpc_each.get(st.type_id)})
    bpc_each.update(bpc_own)

    def bpc(plan: calc.Plan) -> float:
        return sum(st.runs * bpc_each.get(st.type_id, 0) for st in plan.steps
                   if not st.bpo and st.recipe.activity == "manufacturing")

    products = {r["type_id"] for r in rows}
    units = defaultdict(int)
    for r in rows:
        units[r["type_id"]] += r["units"]
    sell = supply.sell_prices(db, products, s, dict(units))
    gross = sum(n * (sell[t]["gross"] or 0) for t, n in units.items())
    # Parts made on top of what the build needs ("How many"): they are made to be sold, so
    # they bring something in. At what price is your choice on the tile: Jita buy (the default),
    # Jita sell, the Fountain market, or not sold (kept as stock: counts nothing).
    spare_how = {int(t): str(v) for t, v in (data.get("spare_sell") or {}).items()}
    spare_units = {int(t): int(n) for t, n in (before.more or {}).items() if n > 0}
    spare_sold: list[dict] = []
    if spare_units:
        home = {t for t in spare_units if spare_how.get(t) == "fountain"}
        mk = (supply.sell_prices(db, home, {**s, "sale_channels": {str(t): "fountain" for t in home}}, {t: spare_units[t] for t in home})
              if home else {})
        jita = {m.type_id: m for m in db.scalars(select(MarketPrice).where(MarketPrice.type_id.in_(set(spare_units))))}
        for t, n in spare_units.items():
            how = spare_how.get(t) if spare_how.get(t) in SPARE_SELL else "jbv"
            each = (float(getattr(jita.get(t), "jita_buy", 0) or 0) if how == "jbv"
                    else float(getattr(jita.get(t), "jita_sell", 0) or 0) if how == "jsv"
                    else float((((mk.get(t) or {}).get("options") or {}).get("fountain") or {}).get("net") or 0) if how == "fountain"
                    else 0.0)
            spare_sold.append({"type_id": t, "units": n, "how": how, "each": each, "isk": n * each})
    net = sum(n * (sell[t]["net"] or 0) for t, n in units.items())

    # Hauls: with hauling on, whatever the build stockpile couldn't cover came from the
    # other places; with it off, what still has to be bought but sits elsewhere.
    after: dict = {}
    feeds: dict = {}
    suggest: dict = {}
    moves: dict = {}
    if site:
        moves, after, feeds = supply.plan_hauls(p, site, rsite, at_home, pool, item_site)
        if not hauling:      # what still has to be bought but sits in other places: suggestions
            suggest = {(src, site): d for src, d in supply.allocate(dict(p.buy), far).items()}
    # Groups bought by depth: price them again for the quantity actually bought.
    qty = {t: max(before.need.get(t, 0), p.buy.get(t, 0)) for t in set(before.need) | set(p.buy)}
    # A gas and its compressed form are compared below: both are priced for the quantity that
    # would be bought (compressed: what decompressing leaves), or the compressed one, priced at
    # the single cheapest order, would look cheaper than it is.
    gas_y = max(min(float(s.get("decompress_yield") or 95), 100.0), 1.0) / 100
    for t in [t for t in qty if t in variants and qty[t]]:
        c = variants[t]
        qty[c] = max(qty.get(c, 0), math.ceil(qty[t] / gas_y))
    # The same pass prices what the home market (Fountain) could supply of each quantity.
    if supply.depth_types(db, set(qty), s) or supply.home_levels(db, s, set(qty)):
        p2, d2 = supply.material_prices(db, set(qty), s, m_name, adjusted, qty)
        price.update(p2)
        detail.update(d2)
    # Alchemy: byproducts from reprocessing count as money back; and every reaction product
    # made gets a normal-vs-unrefined comparison.
    def credit(plan: calc.Plan) -> float:
        isk = 0.0
        for st in plan.steps:
            a = routes.get(st.type_id)
            if a is not None and st.recipe.blueprint_type_id == a.recipe.blueprint_type_id:
                _x, by = alchemy_yield_per_run(a, a_yield)
                isk += st.runs * sum(q * price.get(m, 0) for m, q in by.items())
        return isk
    alch_credit, alch_credit_before = credit(p), credit(before)
    demand_x = dict(before.demand)
    for r in rows:
        if r["type_id"] in routes:
            demand_x[r["type_id"]] = demand_x.get(r["type_id"], 0) + r["units"]
    alch = alchemy_options(db, {x: n for x, n in demand_x.items() if x in routes}, rec_plain, routes,
                           facility_for, price, adjusted, s, chosen_alch)
    # Compressed gas: what you picked, plus (with the setting on) every gas where compressed
    # is cheaper, unless you picked raw for it.
    chosen = {int(x) for x in data.get("compressed") or []}
    raw_pick = {int(x) for x in data.get("compressed_off") or []}
    gas = gas_options(p, price, variants, float(s.get("decompress_yield") or 95), chosen)
    if s.get("auto_compressed_gas", True):
        chosen |= {o["raw"] for o in gas if o["best"] == "compressed" and o["raw"] not in raw_pick}
        for o in gas:
            o["use"] = o["raw"] in chosen
            o["auto"] = o["use"] and o["raw"] not in {int(x) for x in data.get("compressed") or []}
    if p is not before:
        swap_compressed(before, gas_options(before, price, variants,
                                            float(s.get("decompress_yield") or 95), chosen))
    swap_compressed(p, gas)
    # Components are valued at what they cost to build here, not at a market price.
    for t, unit in build_costs(before, price, always).items():
        price[t] = unit
        detail[t] = {"base": unit, "source": "Build cost (always built)", "ship": 0.0, "volume": 0,
                     "short": "Build", "category": "components", "built": True, "updated": None}
    relevant = set(before.need) | set(before.demand)
    start = sum(n * price.get(t, 0) for t, n in on_hand.items() if t in relevant)
    used = sum(n * price.get(t, 0) for t, n in p.from_stock.items())
    spare = sum(st.excess * price.get(st.type_id, 0) for st in p.steps if st.row is None)
    ids = seen | set(p.buy) | products
    tinfo = types(db, ids | {st.recipe.blueprint_type_id for st in before.steps})
    missing = {t for st in p.steps for t in st.recipe.materials if not adjusted.get(t)}
    names = {k: v.name for k, v in tinfo.items()}
    bought = _bought_at_home(db, by_name.get(s["build_hub"]), p, site, rsite, item_site, detail) if site else {}
    carried = {k: dict(v) for k, v in moves.items()}          # stock to move, plus what is bought at home for another hub
    for k, d in bought.items():
        for t, n in d.items():
            carried.setdefault(k, {})[t] = carried.get(k, {}).get(t, 0) + n
    hauls = (supply.haul_lists(db, carried, price, names, site_places, feeds=feeds)
             + supply.haul_lists(db, after, price, names, {}, stage="after", feeds=feeds)
             + [dict(h, suggest=True) for h in supply.haul_lists(db, suggest, price, names, site_places, feeds=feeds)])
    for h in hauls:                                            # mark what on a haul is bought, not stock
        got = bought.get((h["site_id"], h["to_site"])) if h.get("stage") == "before" and not h.get("suggest") else None
        for it in h["items"] if got else ():
            if got.get(it["type_id"]):
                it["bought"] = got[it["type_id"]]
    haul_cost, haul_legs = mfg_haul.price_hauls(db, hauls)
    return Result(
        plan=p, before=before, names=names, types=tinfo,
        price=price, price_detail=detail, adjusted=adjusted,
        material_cost=sum(n * price.get(t, 0) for t, n in p.buy.items()) - alch_credit,
        material_cost_before=sum(n * price.get(t, 0) for t, n in before.buy.items()) - alch_credit_before,
        job_cost=sum(st.fee.total for st in p.steps if st.fee),
        job_cost_before=sum(st.fee.total for st in before.steps if st.fee),
        bpc_cost=bpc(p), bpc_cost_before=bpc(before), bpc_each=bpc_each, bpc_auto=bpc_auto, bpc_own=bpc_own, sold_units=dict(units),
        home_at=min((v["home_at"] for v in sell.values() if v.get("home_at")), default=None), sell=sell, sell_gross=gross, sell_net=net,
        spare_sold=spare_sold, spare_sale=sum(x["isk"] for x in spare_sold),
        unpriced=[t for t in units if not sell[t]["gross"]],
        unpriced_mats=sorted({t for pl in (p, before) for t, n in pl.buy.items() if n > 0 and not price.get(t)},
                             key=lambda t: names.get(t, str(t))),
        no_index=[{"system": sysname, "activity": act} for sysname, act in sorted(
            {(st.facility.system or "no hub", st.recipe.activity) for st in before.steps
             if st.fee and st.facility.index_src == "missing"})],
        jobs_elsewhere=sum(1 for j in far_jobs if j.product_type_id in before.demand or j.product_type_id in products),
        hubs={"manufacturing": m_hub, "reaction": r_hub}, missing_adjusted=missing,
        stock=on_hand, stockpile=which, jobs_running={t: jobs[t] for t in p.from_jobs if t in jobs},
        stock_start=start, stock_used=used, stock_end=start - used + spare, spare_value=spare,
        coverage=supply.coverage(db, p.steps, data.get("_reserved_bp")), prices_at=supply.prices_age(db, seen | products),
        assets_at=supply.assets_synced(db) if chosen_places else (None, None), all_ids=seen | products,
        item_site=item_site,
        no_haul=_left_there(db, left_there, no_haul, tinfo),
        fountain_cheaper=_fountain_cheaper(db, s, p.buy, price, detail, tinfo),
        fountain_bought=_fountain_bought(p.buy, detail, tinfo),
        hauls=hauls, haul_cost=haul_cost, haul_legs=haul_legs,
        haul_unpriced=sum(1 for h in hauls if h.get("unpriced")),
        react_site=rsite, site_warn=site_warn, build_in=build_in, hangar_leads=leads, auto_in=auto_in,
        hauling=hauling, home_watch=home_wid, build_site=site, never=never, always=always,
        stock_sites={**at_home, **{st: dict(d) for st, d in pool.items()}},
        site_units={st: sum(d.values()) for (_w, st), d in chosen_sites.items()},
        stock_places={w: sum(d.values()) for w, d in places.items()}, manual=manual, manual_bad=manual_bad, gas=gas, alchemy=alch, alchemy_credit=alch_credit)


def bought_locally(detail: dict, t: int) -> bool:
    """True for a material bought where you live: nothing in its price for shipping it in, and
    not bought off the home market's orders (those sit in that market's structure)."""
    d = detail.get(t) or {}
    return not d.get("ship") and not d.get("home_mode")


def _bought_at_home(db: Session, home_hub, p, site: int, rsite: int | None, item_site: dict[int, int],
                    detail: dict) -> dict:
    """What is bought where you live but used in a hub in another system: it has to be
    carried there. {(home structure, structure it's used in): {type: units}}. Home is the
    Manufacturing structure of the build system in Settings. The units bought are shared
    between the structures that use the material by how much each uses."""
    row = pinned(db, home_hub.system_id, "manufacturing") if home_hub is not None else None
    if row is None or not row.structure_id:
        return {}
    home = row.structure_id
    use: dict[int, dict[int, float]] = {}
    for st in p.steps:
        w = (rsite or site) if st.recipe.activity == "reaction" else item_site.get(st.type_id, site)
        for m, q in st.materials.items():
            if p.buy.get(m) and bought_locally(detail, m):
                use.setdefault(m, {})[w] = use.get(m, {}).get(w, 0) + q
    sites = supply.site_info(db, {home} | {w for d in use.values() for w in d})
    home_sys = sites[home]["system_id"]
    out: dict[tuple[int, int], dict[int, int]] = {}
    for m, by in use.items():
        all_use = sum(by.values()) or 1
        for w, q in by.items():
            if w == home or not home_sys or sites[w]["system_id"] in (None, home_sys):
                continue
            n = min(p.buy[m], math.ceil(p.buy[m] * q / all_use))
            if n > 0:
                out.setdefault((home, w), {})[m] = n
    return out


def _fountain_cheaper(db: Session, s: dict, buy: dict[int, int], price: dict, detail: dict, tinfo: dict) -> list[dict]:
    """What the home market (Fountain) sells for less than this build pays, where it was
    NOT taken by itself: its cheaper orders cover only part of the amount (taking them means
    buying in two places, which is yours to decide). Items bought there already, items you
    set a price source for yourself and fixed-price items are left out. Biggest saving first."""
    own = s.get("item_sources") or {}
    out = []
    for t, (levels, _at, listed) in supply.home_levels(db, s, set(buy)).items():
        d = detail.get(t) or {}
        if not buy.get(t) or d.get("home_mode") or d.get("fixed") or not price.get(t) or str(t) in own:
            continue
        got = supply.take_home(levels, buy[t], price[t], only_cheaper=True)
        saves = got["units"] * price[t] - got["cost"]
        if got["units"] and saves >= 1:
            out.append({"type_id": t, "name": tinfo[t].name if t in tinfo else str(t), "qty": buy[t], "usual": price[t],
                        "source": d.get("short", ""), "top": levels[0][0], "units": got["units"], "avg": got["avg"],
                        "saves": saves, "listed": listed})
    return sorted(out, key=lambda r: -r["saves"])


def _fountain_bought(buy: dict[int, int], detail: dict, tinfo: dict) -> list[dict]:
    """What this build buys in the home market (Fountain): by itself where that covers the
    whole amount for less, or because the item or its category is set to it."""
    out = []
    for t, n in buy.items():
        sp = (detail.get(t) or {}).get("split")
        if not n or not sp:
            continue
        out.append({"type_id": t, "name": tinfo[t].name if t in tinfo else str(t), "units": min(sp["units"], n),
                    "avg": sp["avg"], "rest": sp["rest"], "saves": sp["units"] * (sp["rest_price"] - sp["avg"]),
                    "auto": bool(detail[t].get("home_auto"))})
    return sorted(out, key=lambda r: r["name"])


def _left_there(db: Session, left: dict[tuple[int, int], int], chosen: dict[int, set[int]], tinfo: dict) -> list[dict]:
    """The "buy instead" choices of a build, for the page: what is left where, newest stock
    count beside it (0 when that place no longer holds any)."""
    if not chosen:
        return []
    info = supply.site_info(db, {st for sts in chosen.values() for st in sts})
    nm = names(db, set(chosen) - set(tinfo))
    out = [{"type_id": t, "name": tinfo[t].name if t in tinfo else nm.get(t, str(t)), "site_id": st,
            "label": (info.get(st) or {}).get("name", str(st)), "system": (info.get(st) or {}).get("system", ""),
            "qty": left.get((t, st), 0)} for t, sts in chosen.items() for st in sts]
    return sorted(out, key=lambda r: (r["system"], r["label"], r["name"]))


# ------------------------------------------------------------------ where to build

SPRINT_DAYS = 30


def hub_flows(db: Session, res: Result, data: dict) -> mfg_haul.Flows:
    """What the jobs still to install move between systems (see mfg_haul.Flows): made items go
    from where they are built to where they are used, materials bought where you live go from
    the build system in Settings, and what you hold or have in a job already goes from where
    it is. Parts that are finished need no more jobs: only their way to the next job counts."""
    s = settings(db)
    by_name = {h.name: h for h in hub_systems(db)}
    home = by_name.get(s["build_hub"])
    default = by_name.get(data.get("build_hub") or s["build_hub"])
    r_hub = (res.hubs or {}).get("reaction")
    moved = res.build_in or {}
    steps: dict[int, dict[int, float]] = {}
    where: dict[int, int | None] = {}
    for st in res.plan.steps:
        mats = steps.setdefault(st.type_id, {})
        for m, q in st.materials.items():
            mats[m] = mats.get(m, 0) + q
        if st.recipe.activity == "reaction":
            where[st.type_id] = r_hub.system_id if r_hub is not None else None
        else:
            where[st.type_id] = moved.get(st.type_id) or (default.system_id if default is not None else None)
    used = {m for mats in steps.values() for m in mats}
    leaves = used - set(steps)
    volume = {t: ((v.packaged_volume or v.volume or 0) if v else 0)
              for t in leaves | set(steps) for v in [res.types.get(t)]}
    return mfg_haul.Flows(db, steps, where, volume, home.system_id if home is not None else None,
                          {m for m in leaves if bought_locally(res.price_detail, m)}, _held_in(db, res, used, home))


def _held_in(db: Session, res: Result, used: set[int], home) -> dict[int, dict[int, float]]:
    """{material: {system: units}}: the stock and the running jobs this build takes them from,
    by system. Stock whose place is not known (pasted in) counts as being home."""
    at = home.system_id if home is not None else None
    sites = supply.site_info(db, set(res.stock_sites or {}))
    lie: dict[int, dict[int, float]] = {}
    for st, d in (res.stock_sites or {}).items():
        sid = (sites.get(st) or {}).get("system_id") or at
        for m, n in d.items():
            if sid and n and m in used and res.plan.from_stock.get(m):
                lie.setdefault(m, {})[sid] = lie.get(m, {}).get(sid, 0.0) + n
    for m, n in res.plan.from_stock.items():
        if m in used and n and m not in lie and at:
            lie[m] = {at: float(n)}
    jobs = [j for m in used & set(res.plan.from_jobs) for j in res.jobs_running.get(m, ())]
    places = supply.job_systems(db, jobs) if jobs else {}
    for m in used & set(res.plan.from_jobs):
        js = res.jobs_running.get(m, ())
        runs = sum(j.runs or 0 for j in js)
        for j in js:
            sid = places.get(j.job_id) or at
            if sid and runs:
                lie.setdefault(m, {})[sid] = lie.get(m, {}).get(sid, 0.0) + res.plan.from_jobs[m] * (j.runs or 0) / runs
    return lie


def hub_compare(db: Session, res: Result, data: dict, flows: mfg_haul.Flows | None = None) -> list[dict]:
    """For every manufactured item: what the jobs STILL TO INSTALL would cost in each hub (job
    fee, plus the materials if the rigs differ, plus the jump fuel to carry its inputs there
    and bring it back to where it is used), against where it's built now. "delta" is fees and
    materials alone; "haul" the change in the build's jump fuel (None when it can't be priced:
    no jump pilot set up, or no route); "net" the two together, which is what picks the best
    hub. An item with no job left ("done") can save nothing any more: all its figures are 0.
    Planning-only hubs (a monthly window) are included for planning, with how many runs fit
    in a 30-day job."""
    s = settings(db)
    hubs = hub_systems(db)
    if len(hubs) < 2:
        return []
    plan_only = set(s.get("planning_hubs") or [])
    default = s["build_hub"] if not data.get("build_hub") else data["build_hub"]
    moved = res.build_in or {}
    flows = flows or hub_flows(db, res, data)
    left: dict[int, list] = {}                          # an item can have two steps: on the build list, and as a part
    for st in res.plan.steps:
        left.setdefault(st.type_id, []).append(st)
    out, seen = [], set()
    for st in res.before.steps:
        if st.recipe.activity == "reaction" or not st.eiv or st.type_id in seen:
            continue
        seen.add(st.type_id)
        todo = left.get(st.type_id, [])
        mat = lambda x, ratio=1.0: sum(q * ratio * res.price.get(m, 0) for m, q in x.materials.items())
        here_fee, here_mats = sum(x.fee.total for x in todo if x.fee), sum(mat(x) for x in todo)
        here_cost = here_fee + here_mats
        cur_sys = moved.get(st.type_id)
        unit_time = calc.planned_time(st.recipe, 1, st.te, st.facility) or 1.0
        per_run_secs = (st.seconds / st.runs) if st.runs else 0.0
        opts = []
        for h in hubs:
            if (h.name in (s.get("super_hubs") or [])) != is_super(db, st.type_id):
                continue                # the alliance's super hub is only for supers and titans, and they for it
            fac = facility(db, h, st.recipe.activity, st.recipe.family)
            fee = sum(calc.job_fee(x.eiv, fac).total for x in todo)
            mats = sum(mat(x, calc.material_modifier(st.recipe.activity, x.me, fac) / x.modifier if x.modifier else 1.0) for x in todo)
            cost = fee + mats
            current = (cur_sys == h.system_id) if cur_sys else (h.name == default)
            secs = per_run_secs * (calc.planned_time(st.recipe, 1, st.te, fac) / unit_time)
            mv = flows.moved(st.type_id, h.system_id)
            haul = None if mv["unpriced"] else mv["isk"]
            opts.append({"system_id": h.system_id, "name": h.name, "fee": fee, "mat_delta": mats - here_mats,
                         "cost": cost, "delta": cost - here_cost, "current": current, "default": h.name == default,
                         "haul": haul, "haul_m3": mv["m3"], "haul_trips": mv["trips"],
                         "net": cost - here_cost + (haul or 0.0),
                         "planning": h.name in plan_only, "structure": fac.name != "no structure pinned",
                         "runs_30d": int(SPRINT_DAYS * 86400 // secs) if secs else 0})
        runs = sum(x.runs for x in todo)
        best = min((o for o in opts if not o["current"] and o["structure"] and not o["planning"]),
                   key=lambda o: o["net"], default=None)
        plan_best = min((o for o in opts if o["planning"] and o["structure"]), key=lambda o: o["delta"], default=None)
        out.append({"type_id": st.type_id, "name": res.names.get(st.type_id, str(st.type_id)), "runs": runs, "done": not todo,
                    "made": runs * st.recipe.units_per_run or 1, "cost": here_cost, "fee": here_fee, "options": opts,
                    "moved": cur_sys, "home": next((o for o in opts if o["default"]), None),
                    "best": best if best and best["net"] < 0 else None,
                    # cheaper on fees and materials alone, but the haul eats it (shown, never suggested)
                    "eaten": (lambda o: o if o and o["delta"] < 0 and o["net"] >= 0 else None)(
                        min((o for o in opts if not o["current"] and o["structure"] and not o["planning"]),
                            key=lambda o: o["delta"], default=None)),
                    "plan": plan_best if plan_best and plan_best["delta"] < 0 else None})
    return out


def hub_plans(db: Session, res: Result, data: dict, cmp_rows: list[dict] | None = None,
              flows: mfg_haul.Flows | None = None) -> list[dict]:
    """What is left of the build, one row for the way it's planned now, one for building all
    of it in each hub, and one for building the products alone there while every part stays
    where it is planned: what the jobs and materials come to, what crosses between systems,
    the jump freighter trips and fuel for that, and the total against now. Reactions stay
    where they run. Planning-only hubs and the alliance's super hub are left out. Empty with
    fewer than two hubs to build in, or with no job left to install."""
    s = settings(db)
    skip = set(s.get("planning_hubs") or []) | set(s.get("super_hubs") or [])
    hubs = [h for h in hub_systems(db) if h.name not in skip]
    if len(hubs) < 2 or res is None or not res.plan.steps:
        return []
    flows = flows or hub_flows(db, res, data)
    cmp_rows = [c for c in (hub_compare(db, res, data, flows) if cmp_rows is None else cmp_rows) if not c["done"]]
    if not cmp_rows:
        return []
    now = flows.now
    default = data.get("build_hub") or s["build_hub"]
    rows = [{"system_id": None, "name": "As planned", "now": True, "jobs": sum(c["fee"] for c in cmp_rows), "delta": 0.0,
             "haul": None if now["unpriced"] else now["isk"], "m3": now["m3"], "trips": now["trips"], "net": 0.0, "hub": default,
             "moved": sum(1 for c in cmp_rows for o in c["options"] if o["current"] and not o["default"])}]
    finals = {int(r["type_id"]) for r in data.get("rows") or []} & {c["type_id"] for c in cmp_rows}

    def add(h, which: set[int], **extra) -> None:
        pick = {c["type_id"]: next((o for o in c["options"] if o["system_id"] == h.system_id), None) for c in cmp_rows if c["type_id"] in which}
        if not pick or any(o is None or not o["structure"] for o in pick.values()) or all(o["current"] for o in pick.values()):
            return                                    # something can't be built there, or that is the plan as it stands
        delta = sum(o["delta"] for o in pick.values())
        f = flows.everything_in(h.system_id, set(pick))
        priced = not (f["unpriced"] or now["unpriced"])
        rows.append({"system_id": h.system_id, "name": h.name, "now": False, "delta": delta, **extra,
                     "haul": None if f["unpriced"] else f["isk"], "m3": f["m3"], "trips": f["trips"],
                     "net": delta + ((f["isk"] - now["isk"]) if priced else 0.0)})
    every = {c["type_id"] for c in cmp_rows}
    for h in hubs if every - finals else []:          # (only products left: "everything" is the products)
        add(h, every)
    for h in hubs:
        add(h, finals, split=True)
    best = min((r for r in rows if not r["now"]), key=lambda r: r["net"], default=None)
    if best is not None and best["net"] < -0.5:
        best["best"] = True
    return rows if len(rows) > 1 else []


def what_ifs(db: Session, data: dict) -> list[dict]:
    """The build costed with its jobs not split, and split so that none runs longer than
    one, two or three days: profit beside time. More, shorter jobs finish sooner and need
    you back sooner, and cost more because each job rounds its materials up. Each row:
    {days (0 = not split), profit, cost, jobs, longest (seconds, the longest job), extra
    (cost against not splitting), now (this is what Settings does today)}."""
    s = settings(db)
    mine = {float(s.get("reaction_split_days") or 0), float(s.get("mfg_split_days") or 0)}
    rows = []
    for days in (0, 1, 2, 3):
        res = _costed_once(db, {**data, "_nosplit": True} if not days else {**data, "_split": days})
        rows.append({"days": days, "profit": res.profit, "cost": res.total_before,
                     "jobs": sum(len(st.jobs) for st in res.plan.steps), "longest": _longest(res.plan),
                     "now": mine == {float(days)}})
    for r in rows:
        r["extra"] = r["cost"] - rows[0]["cost"]
    return rows


def build_or_buy(db: Session, res: Result, data: dict, limit: int = 12) -> list[dict]:
    """For each part the build makes: what it costs to make the amount this build needs
    against buying that amount the way you buy that kind of item. Making it counts what the
    build really pays: bought materials at this build's prices, materials the build makes
    itself at what THEY cost to make (not at their market price: the build does not buy
    them), the job fees all the way down, and copies you pay for. So "saves" is what the
    build's total cost drops by when the part is switched to Buy, and the profit rises by
    the same amount. Rows where buying is cheaper come first, by what it saves; then the
    closest calls. {type_id, name, units (needed), build_each, buy_each, build_all, buy_all,
    saves (ISK by buying; negative: building is cheaper), source}. Build-list rows are not
    judged: you asked for those."""
    s = settings(db)
    by = {st.type_id: st for st in res.before.steps if st.row is None}      # the step that feeds other jobs
    for st in res.before.steps:
        by.setdefault(st.type_id, st)                                       # (a build-list row, when nothing else makes it)
    steps = [st for st in res.before.steps if st.row is None and st.runs and st.units_needed]
    if not steps:
        return []
    need = {st.type_id: st.units_needed for st in steps}
    hub = (res.hubs or {}).get("manufacturing")
    ids = set(need)
    price, detail = supply.material_prices(db, ids, s, hub.name if hub is not None else s["build_hub"],
                                           adjusted_prices(db, ids), dict(need))
    whole: dict[int, float] = {}

    def step_cost(st, above: tuple = ()) -> float:
        """Everything the build pays for one step: fees, paid copies, and its materials."""
        isk = st.fee.total if st.fee else 0.0
        if not st.bpo and st.recipe.activity == "manufacturing":
            isk += st.runs * (res.bpc_each.get(st.type_id) or 0)
        for m, q in st.materials.items():
            sub = by.get(m)
            if sub is not None and sub is not st and sub.units_needed and m not in above and m != st.type_id:
                isk += cost(m, above + (st.type_id,)) * min(1.0, q / sub.units_needed)   # its share of a part made here
            else:
                isk += q * res.price.get(m, 0)
        return isk

    def cost(t: int, above: tuple = ()) -> float:
        """Everything the build pays to make what its jobs need of t."""
        if t not in whole:
            whole[t] = step_cost(by[t], above)
        return whole[t]
    def parts(st) -> list[tuple[str, float, str]]:
        """What making one step is made of, dearest first: (what, ISK, note). An input the
        build makes itself counts at what it costs to make; the rest at this build's prices."""
        out = [("Job fees", st.fee.total if st.fee else 0.0, f"{st.runs:,} runs")]
        if not st.bpo and st.recipe.activity == "manufacturing" and res.bpc_each.get(st.type_id):
            out.append(("Blueprint copies", st.runs * res.bpc_each[st.type_id], ""))
        for m, q in st.materials.items():
            sub = by.get(m)
            made = sub is not None and sub is not st and sub.units_needed and m != st.type_id
            isk = cost(m, (st.type_id,)) * min(1.0, q / sub.units_needed) if made else q * res.price.get(m, 0)
            out.append((res.names.get(m, str(m)), isk, f"{q:,} {'made' if made else 'bought'}"))
        return sorted((x for x in out if x[1] > 0), key=lambda x: -x[1])

    # A part that is also on the build list in its own right: Buy switches both, so both count.
    listed: dict[int, list] = {}
    for st in res.before.steps:
        if st.row is not None and st.runs and st.units_needed:
            listed.setdefault(st.type_id, []).append(st)
    rows = []
    for st in steps:
        also = listed.get(st.type_id) or []
        units = need[st.type_id] + sum(x.units_needed for x in also)
        buy_each = price.get(st.type_id) or 0.0
        if not buy_each or str((detail.get(st.type_id) or {}).get("short") or "").startswith("CCP avg"):
            continue                                   # no real market price: nothing to compare with
        build_all = cost(st.type_id) + sum(step_cost(x) for x in also)
        rows.append({"type_id": st.type_id, "name": res.names.get(st.type_id, str(st.type_id)), "units": units,
                     "build_each": build_all / units, "buy_each": buy_each, "build_all": build_all,
                     "buy_all": buy_each * units, "saves": build_all - buy_each * units,
                     "source": (detail.get(st.type_id) or {}).get("short") or "", "parts": parts(st),
                     # the price it is set to buy at, when it has one of its own (else its kind's rule)
                     "own": (s.get("item_sources") or {}).get(str(st.type_id))})
    rows.sort(key=lambda r: -r["saves"])
    return rows[:limit]


def fit_as_lines(text: str) -> str | None:
    """A ship fit copied from the game or a fitting tool ("[Hull, Name]" then a module a
    line, "Drone x5" for stacks) as "name quantity" lines for Bulk add: the hull and every
    module, rig and drone, counted. Loaded charges ("Module, Charge") and empty slots are
    left out. None when the text is not a fit."""
    import re
    lines = [ln.strip() for ln in (text or "").splitlines()]
    head = next((ln for ln in lines if ln), "")
    m = re.match(r"^\[([^,\]]+),\s*[^\]]*\]$", head)
    if not m:
        return None
    counts: dict[str, int] = {m.group(1).strip(): 1}
    for ln in lines[lines.index(head) + 1:]:
        if not ln or ln.lower().startswith("[empty "):
            continue
        stack = re.match(r"^(.*?)\s+x(\d+)$", ln)
        name, n = (stack.group(1).strip(), int(stack.group(2))) if stack else (ln.split(",")[0].strip(), 1)
        if name:
            counts[name] = counts.get(name, 0) + n
    return "\n".join(f"{k} {v}" for k, v in counts.items())


def other_hubs(db: Session, res: Result, floor: float = 0.02) -> dict:
    """What on the buy list sells for less at another trade hub (Amarr, Dodixie, Rens, Hek)
    than this plan pays for it, from the prices last asked for (prices.ensure_hubs: by hand,
    kept an hour). It only advises: the plan keeps buying where you set it to, and getting
    the goods home from there is not priced, so each row says how much there is to carry.
    {rows: [{type_id, name, qty, here, hub, there, saves, m3}] by saving, checked: when,
    or None when nothing has been asked for}. Savings under `floor` of the line are left out."""
    from app.models import SdeType
    from app.services import prices
    buy = {t: n for t, n in res.plan.buy.items() if n > 0}
    sells, checked = prices.hub_sells(set(buy))
    vol = {v.type_id: (v.packaged_volume or v.volume or 0) for v in db.scalars(select(SdeType).where(SdeType.type_id.in_(sells)))} if sells else {}
    rows = []
    for t, by_hub in sells.items():
        here = res.price.get(t) or 0
        hub, there = min(by_hub.items(), key=lambda kv: kv[1])
        saves = (here - there) * buy[t]
        if here <= 0 or saves <= here * buy[t] * floor:
            continue
        rows.append({"type_id": t, "name": res.names.get(t, str(t)), "qty": buy[t], "here": here, "hub": hub,
                     "there": there, "saves": saves, "m3": vol.get(t, 0) * buy[t]})
    return {"rows": sorted(rows, key=lambda r: -r["saves"]), "checked": checked}
