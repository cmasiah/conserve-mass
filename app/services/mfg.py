"""Manufacturing: settings, structures per hub, recipes from the static data, cost indices
and adjusted prices, search, and working out a build list (see mfg_calc for the maths)."""
from __future__ import annotations

import json
from collections import defaultdict
import logging
import re
from dataclasses import dataclass

from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

from app.db import session_scope, utcnow
from app.esi import client as esi
from app.models import (AdjustedPrice, CostIndex, IndustryJob, Location, MapSystem, MfgProject,
                        MfgStructure, SdeActivity, SdeBlueprint, SdeCategory, SdeDecryptor,
                        SdeGroup, SdeMaterial, SdeProduct, SdeType)
from app.services import mfg_calc as calc
from app.services import mfg_supply as supply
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
    "scc": calc.SCC_SURCHARGE,
    "index_overrides": {},             # "system_id:activity" -> percent
    # Buying: Jita buy or sell per material group, optionally plus shipping to the hub.
    "price_source": "buy",
    "ship_default": False,
    "group_sources": {},               # group_id -> "buy" | "sell" | "buy+ship" | "sell+ship"
    "shipping": {},                    # hub name -> {"isk_m3": ISK per m3, "collateral_pct": %}
    # Selling.
    "markets": [dict(m) for m in supply.DEFAULT_MARKETS],
    "sell_market": "Jita",
    "sell_mode": "order",              # order | instant | exempt
    "sell_source": "sell",             # Jita sell or buy as a product's market price
}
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


# ------------------------------------------------------------------ settings

def settings(db: Session) -> dict:
    s = dict(DEFAULTS)
    s.update(_get_json(db, SETTINGS_KEY, {}))
    return s


def save_settings(db: Session, values: dict) -> dict:
    s = settings(db)
    s.update(values)
    _set_json(db, SETTINGS_KEY, s)
    return s


# ------------------------------------------------------------------ static data lookups

def _groups(db: Session) -> dict[int, tuple[str, int]]:
    if "groups" not in _CACHE:
        _CACHE["groups"] = {g.group_id: (g.name, g.category_id) for g in db.scalars(select(SdeGroup))}
        _CACHE["cats"] = {c.category_id: c.name for c in db.scalars(select(SdeCategory))}
    return _CACHE["groups"]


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


def recipes(db: Session) -> dict[int, calc.Recipe]:
    """Every item that can be made (manufacturing or reaction) and how."""
    if "recipes" in _CACHE:
        return _CACHE["recipes"]
    mats: dict[tuple[int, str], dict[int, int]] = {}
    for bid, act, tid, q in db.execute(select(SdeMaterial.blueprint_type_id, SdeMaterial.activity,
                                              SdeMaterial.type_id, SdeMaterial.quantity)
                                       .where(SdeMaterial.activity.in_(("manufacturing", "reaction")))):
        mats.setdefault((bid, act), {})[tid] = q
    times = {(a.blueprint_type_id, a.activity): a.time for a in db.scalars(select(SdeActivity))}
    max_runs = {b.blueprint_type_id: b.max_runs for b in db.scalars(select(SdeBlueprint))}
    published = {t.type_id: t for t in db.scalars(select(SdeType))}
    out: dict[int, calc.Recipe] = {}
    for p in db.scalars(select(SdeProduct).where(SdeProduct.activity.in_(("manufacturing", "reaction")))
                        .order_by(SdeProduct.blueprint_type_id)):
        if p.type_id in out:
            continue
        bp = published.get(p.blueprint_type_id)
        if bp is not None and not bp.published:
            continue                       # unreleased / dev blueprints
        bgroup = _groups(db).get(bp.group_id, ("", 0))[0] if bp else ""
        out[p.type_id] = calc.Recipe(p.blueprint_type_id, p.activity, p.quantity or 1,
                                     mats.get((p.blueprint_type_id, p.activity), {}),
                                     times.get((p.blueprint_type_id, p.activity), 0),
                                     max_runs.get(p.blueprint_type_id, 1),
                                     family(db, published.get(p.type_id), p.activity, bgroup))
    _CACHE["recipes"] = out
    return out


def types(db: Session, ids) -> dict[int, SdeType]:
    ids = {i for i in ids if i}
    return {t.type_id: t for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(ids)))} if ids else {}


def names(db: Session, ids) -> dict[int, str]:
    return {k: v.name for k, v in types(db, ids).items()}


def group_name(db: Session, t: SdeType | None) -> str:
    return _groups(db).get(t.group_id, ("", 0))[0] if t else ""


def is_t2(t: SdeType | None) -> bool:
    return bool(t) and (t.meta_group_id == 2 or t.tech_level == 2)


def is_capital_hull(db: Session, t: SdeType | None) -> bool:
    return bool(t) and group_name(db, t) in CAPITAL_HULL_GROUPS and not is_t2(t)


def invention_runs(db: Session, blueprint_type_id: int) -> int | None:
    """Runs on a copy invented into this (Tech II) blueprint, before decryptors."""
    row = db.execute(select(SdeProduct.quantity).where(SdeProduct.activity == "invention",
                                                       SdeProduct.type_id == blueprint_type_id)).first()
    return row[0] if row else None


def decryptors(db: Session) -> list[SdeDecryptor]:
    return list(db.scalars(select(SdeDecryptor).order_by(SdeDecryptor.name)))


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
        ms = db.scalar(select(MapSystem).where(MapSystem.name == name))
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
    return list(db.scalars(q))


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


def pin(db: Session, structure_id: int, activity: str) -> None:
    row = db.get(MfgStructure, structure_id)
    if row is None:
        return
    col = "pinned_reaction" if activity == "reaction" else "pinned_manufacturing"
    for s in structures(db, row.system_id):
        setattr(s, col, s.structure_id == structure_id)


def structure_kind(db: Session, row: MfgStructure) -> str:
    return structure_type_ids(db).get(row.type_id or 0, "")


def families(row: MfgStructure) -> set[str]:
    try:
        f = json.loads(row.rig_families) if row.rig_families else None
    except ValueError:
        f = None
    return set(f) if f is not None else set(MFG_FAMILIES) | set(REACTION_FAMILIES)


def pinned(db: Session, system_id: int, activity: str) -> MfgStructure | None:
    col = MfgStructure.pinned_reaction if activity == "reaction" else MfgStructure.pinned_manufacturing
    return db.scalar(select(MfgStructure).where(MfgStructure.system_id == system_id, col.is_(True)))


def cost_index(db: Session, system_id: int, activity: str) -> tuple[float, str]:
    """(index as a fraction, source) for a system: your override, else ESI's."""
    s = settings(db)
    ov = s["index_overrides"].get(f"{system_id}:{activity}")
    if ov not in (None, ""):
        return float(ov) / 100, "override"
    row = db.get(CostIndex, (system_id, activity))
    return (row.cost_index, "esi") if row else (0.0, "missing")


def facility(db: Session, system: MapSystem | None, activity: str, fam: str) -> calc.Facility:
    """The pinned structure in a system for an activity, as the engine needs it."""
    s = settings(db)
    act_key = "reaction" if activity == "reaction" else "manufacturing"
    row = pinned(db, system.system_id, act_key) if system else None
    band = calc.security_band(system.security if system else None, system.system_id if system else None)
    idx, _src = cost_index(db, system.system_id, act_key) if system else (0.0, "missing")
    if row is None:
        return calc.Facility("NPC", band, "none", "none", False, 0.0, idx, s["scc"],
                             name="no structure pinned")
    return calc.Facility(structure_kind(db, row) or "NPC", band, row.me_rig, row.te_rig,
                         fam in families(row), row.tax, idx, s["scc"], name=row.name)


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
    row = db.scalar(select(MfgProject).where(MfgProject.is_draft.is_(True)))
    if row is None:
        row = MfgProject(name="Unsaved build", data=json.dumps({"rows": []}), is_draft=True,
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
    return d


def save_project_data(row: MfgProject, data: dict) -> None:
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
    hauls: list[dict]                  # per place to haul from (see mfg_supply.haul_lists)
    hauling: bool                      # True: hauls are part of the plan; False: suggestions
    home_watch: int | None

    @property
    def total(self) -> float:
        return self.material_cost + self.job_cost + self.bpc_cost

    @property
    def total_before(self) -> float:
        return self.material_cost_before + self.job_cost_before + self.bpc_cost

    @property
    def profit(self) -> float | None:
        """Net sales less the full cost (stock counted at market value)."""
        return self.sell_net - self.total_before if self.sell_net else None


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


def compute(db: Session, data: dict) -> Result:
    s = settings(db)
    rec = recipes(db)
    by_name = {h.name: h for h in hub_systems(db)}
    m_name = data.get("build_hub") or s["build_hub"]
    m_hub = by_name.get(m_name)
    r_hub = by_name.get(data.get("reaction_hub") or s["reaction_hub"])
    fac_cache: dict[tuple[str, str], calc.Facility] = {}

    def facility_for(recipe: calc.Recipe) -> calc.Facility:
        key = (recipe.activity, recipe.family)
        if key not in fac_cache:
            hub = r_hub if recipe.activity == "reaction" else m_hub
            fac_cache[key] = facility(db, hub, recipe.activity, recipe.family)
        return fac_cache[key]

    seen = tree_types(rec, data["rows"])
    adjusted = adjusted_prices(db, seen)
    price, detail = supply.material_prices(db, seen, s, m_name, adjusted)
    over = {int(k): calc.Settings(v.get("me", s["me"]), v.get("te", s["te"]), v.get("bpo", False),
                                  v.get("runs_per_job")) for k, v in data["overrides"].items()}
    rows = [{"type_id": r["type_id"], "units": r["units"], "me": r["me"], "te": r["te"],
             "bpo": r.get("bpo", False), "runs_per_job": r.get("runs_per_job")}
            for r in data["rows"] if r.get("enabled", True)]
    which = data.get("stockpile") or ""
    # One stockpile picked: what's in the other watched places can be hauled over.
    home_wid = int(which[1:]) if which.startswith("w") and which[1:].isdigit() else None
    places = supply.stock_by_place(db) if home_wid else {}
    others = {w: d for w, d in places.items() if w != home_wid}
    hauling = bool(home_wid and data.get("haul"))
    on_hand = dict(places.get(home_wid, {})) if home_wid else (supply.stock(db, which) if which else {})
    local = dict(on_hand)
    if hauling:
        for d in others.values():
            for t, n in d.items():
                on_hand[t] = on_hand.get(t, 0) + n
    coming, jobs = supply.running_jobs(db, rec) if data.get("use_jobs", True) else ({}, {})
    args = dict(buy=set(data["buy"]), default=calc.Settings(s["me"], s["te"]),
                reaction_runs=s["reaction_runs"])
    before = calc.plan(rows, rec, over, facility_for, adjusted, price, **args)
    p = calc.plan(rows, rec, over, facility_for, adjusted, price, stock=on_hand,
                  in_production=coming, **args) if (on_hand or coming) else before

    bpc_notes = supply.latest_notes(db, "bpc", {st.type_id for st in before.steps})
    bpc_each = {t: n.value for t, n in bpc_notes.items()}

    def bpc(plan: calc.Plan) -> float:
        return sum(st.runs * bpc_each.get(st.type_id, 0) for st in plan.steps
                   if not st.bpo and st.recipe.activity == "manufacturing")

    products = {r["type_id"] for r in rows}
    sell = supply.sell_prices(db, products, s)
    units = defaultdict(int)
    for r in rows:
        units[r["type_id"]] += r["units"]
    gross = sum(n * (sell[t]["gross"] or 0) for t, n in units.items())
    net = sum(n * (sell[t]["net"] or 0) for t, n in units.items())

    # Hauls: with hauling on, whatever the build stockpile couldn't cover came from the
    # other places; with it off, what still has to be bought but sits elsewhere.
    if hauling:
        remote = {t: used - min(local.get(t, 0), used) for t, used in p.from_stock.items()}
        moves = supply.allocate({t: n for t, n in remote.items() if n > 0}, others)
    else:
        moves = supply.allocate(dict(p.buy), others) if home_wid else {}
    relevant = set(before.need) | set(before.demand)
    start = sum(n * price.get(t, 0) for t, n in on_hand.items() if t in relevant)
    used = sum(n * price.get(t, 0) for t, n in p.from_stock.items())
    spare = sum(st.excess * price.get(st.type_id, 0) for st in p.steps if st.row is None)
    ids = seen | set(p.buy) | products
    tinfo = types(db, ids | {st.recipe.blueprint_type_id for st in before.steps})
    missing = {t for st in p.steps for t in st.recipe.materials if not adjusted.get(t)}
    return Result(
        plan=p, before=before, names={k: v.name for k, v in tinfo.items()}, types=tinfo,
        price=price, price_detail=detail, adjusted=adjusted,
        material_cost=sum(n * price.get(t, 0) for t, n in p.buy.items()),
        material_cost_before=sum(n * price.get(t, 0) for t, n in before.buy.items()),
        job_cost=sum(st.fee.total for st in p.steps if st.fee),
        job_cost_before=sum(st.fee.total for st in before.steps if st.fee),
        bpc_cost=bpc(p), bpc_each=bpc_each, sell=sell, sell_gross=gross, sell_net=net,
        hubs={"manufacturing": m_hub, "reaction": r_hub}, missing_adjusted=missing,
        stock=on_hand, stockpile=which, jobs_running={t: jobs[t] for t in p.from_jobs if t in jobs},
        stock_start=start, stock_used=used, stock_end=start - used + spare, spare_value=spare,
        coverage=supply.coverage(db, p.steps), prices_at=supply.prices_age(db, seen | products),
        assets_at=supply.assets_synced(db) if which else (None, None), all_ids=seen | products,
        hauls=supply.haul_lists(db, moves, price, {k: v.name for k, v in tinfo.items()}) if moves else [],
        hauling=hauling, home_watch=home_wid)
