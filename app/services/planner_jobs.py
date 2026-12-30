"""Industry › Planner: what is worth running in a slot. Shared by the Reactions, Window and
Finder pages.

One *job* of an item is costed with the same arithmetic as a build (mfg_calc): what the game
takes for that many runs in the structure pinned in the hub, the job fee, how long it runs.
It is then valued the way you sell:

    corp first   up to the quantity corp takes per cycle (your cap), at Jita buy (JBV)
    then Jita    one tick under the cheapest sell, less your Jita fees and export shipping
    never more   than a share of what Jita trades in the same time (so a plan never floods
                 a market); unknown volume = one job

and ranked by profit per slot per day, because slots are what you run out of.

Reactions can make their own inputs ("chain") or buy them: both are costed, with the slot
time the inputs take, and the better profit per slot-day wins unless you pick one.

fill() then puts jobs into your slots: what your own builds need first, then the best
earners, under an ISK budget, each item only as far as it can be sold.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import session_scope, utcnow
from app.models import MarketPrice, SdeType
from app.services import mfg
from app.services import mfg_calc as calc
from app.services import mfg_supply as supply
from app.services.jump import _get_json, _set_json

VOLUME_KEY = "mfg:volumes"            # {type id: [units traded a day in Jita (30-day average), when read]}
VOLUME_MAX_AGE = timedelta(days=7)
VOLUME_BUDGET = 80                    # history reads per page view (one ESI call each)
THE_FORGE = 10000002
SETTINGS_KEY = "mfg:planner"
DEFAULTS = {
    # Reactions
    "rx_slots": 140, "rx_runs": 250,           # your main slots and the runs each job gets
    "rx_slots_other": 40, "rx_runs_other": 500,  # hand-over characters: few inputs, long jobs
    "rx_budget": 0.0,                          # ISK to commit (0 = no limit)
    "rx_mode": "auto",                         # auto | buy | chain (inputs that are reactions)
    "rx_max_inputs": 3,                        # hand-over jobs: at most this many kinds of input
    # Window (a hub open once a month)
    "win_slots": 180, "win_days": 30.0, "win_budget": 0.0, "win_me": 10, "win_te": 20,
    "win_groups": ["Capital Construction Components", "Advanced Capital Construction Components",
                   "Construction Components", "Hybrid Tech Components"],
    # Finder
    "find_group": "", "find_me": 10, "find_te": 20,
    # Selling
    "vol_share": 10.0,                         # % of Jita's traded volume a plan may add
    "caps": {},                                # type id (text) -> units corp takes per cycle
    "targets": {},                             # type id (text) -> units to keep on hand
    "rx_hub": "",                              # where reactions run ("" = the Manufacturing setting)
}


def settings(db: Session) -> dict:
    s = dict(DEFAULTS)
    s.update(_get_json(db, SETTINGS_KEY, {}) or {})
    s["caps"] = dict(s.get("caps") or {})
    s["targets"] = dict(s.get("targets") or {})
    return s


def save_settings(db: Session, values: dict) -> dict:
    stored = dict(_get_json(db, SETTINGS_KEY, {}) or {})
    stored.update(values)
    _set_json(db, SETTINGS_KEY, stored)
    db.flush()
    return settings(db)


# ------------------------------------------------------------------ Jita volume

def volumes(db: Session) -> dict[int, float]:
    return {int(t): v[0] for t, v in (_get_json(db, VOLUME_KEY, {}) or {}).items()}


def volumes_wanted(db: Session, ids, now: datetime | None = None) -> list[int]:
    now = now or utcnow()
    have = _get_json(db, VOLUME_KEY, {}) or {}
    out = []
    for t in ids:
        v = have.get(str(t))
        if v is None or datetime.fromisoformat(v[1]).replace(tzinfo=timezone.utc) < now - VOLUME_MAX_AGE:
            out.append(int(t))
    return out


def daily_average(rows: list[dict], days: int = 30) -> float:
    """Units a day over the last `days` days of ESI market history (days with no trade count
    as zero, so a thin market reads as thin)."""
    rows = sorted(rows or [], key=lambda r: r.get("date", ""))[-days:]
    return sum(float(r.get("volume") or 0) for r in rows) / days if rows else 0.0


async def ensure_volumes(ids: list[int], budget: int = VOLUME_BUDGET) -> int:
    """Read Jita's (The Forge) traded volume for these items. Network first, then one write."""
    from app.esi import client as esi
    got: dict[int, float] = {}
    for t in list(ids)[:budget]:
        try:
            got[t] = daily_average(await esi.get(f"/markets/{THE_FORGE}/history/", params={"type_id": t}))
        except Exception:  # noqa: BLE001 — not on the market, or ESI is down: try again another time
            continue
    if not got:
        return 0
    stamp = utcnow().replace(tzinfo=None).isoformat()
    with session_scope() as db:
        have = dict(_get_json(db, VOLUME_KEY, {}) or {})
        have.update({str(t): [v, stamp] for t, v in got.items()})
        _set_json(db, VOLUME_KEY, have)
        db.commit()
    return len(got)


# ------------------------------------------------------------------ one job, costed and valued

@dataclass
class Ctx:
    """Everything a page needs to cost jobs, read once."""
    s: dict                     # manufacturing settings
    ps: dict                    # planner settings
    rec: dict
    names: dict[int, str]
    types: dict[int, SdeType]
    price: dict[int, float]     # buying, each
    detail: dict[int, dict]
    adjusted: dict[int, float]
    jbv: dict[int, float]
    jsell: dict[int, float]
    vol: dict[int, float]
    hubs: dict[str, object]
    jita_fee: float
    export: dict
    fac: dict = field(default_factory=dict)
    db: Session | None = None

    def facility(self, hub_name: str, recipe: calc.Recipe) -> calc.Facility:
        key = (hub_name, recipe.activity, recipe.family)
        if key not in self.fac:
            self.fac[key] = mfg.facility(self.db, self.hubs.get(hub_name), recipe.activity, recipe.family)
        return self.fac[key]

    def jita_net(self, tid: int) -> float | None:
        """One unit sold in Jita: a tick under the cheapest sell, less fees and shipping there."""
        sell = self.jsell.get(tid) or self.jbv.get(tid)
        lst = supply.undercut(sell)
        if not lst:
            return None
        t = self.types.get(tid)
        vol = ((t.packaged_volume or t.volume or 0) if t else 0)
        return lst * (1 - self.jita_fee / 100) - supply.ship_cost(self.export, vol, lst)

    def cap(self, tid: int) -> int | None:
        v = self.ps["caps"].get(str(tid))
        return int(v) if v not in (None, "") else None

    def sell_limit(self, tid: int, days: float) -> float | None:
        """Units the plan may sell in `days`: corp's cap plus a share of Jita's trade; None = unknown."""
        v = self.vol.get(tid)
        if v is None:
            return None
        return (self.cap(tid) or 0) + v * days * float(self.ps.get("vol_share") or 10) / 100


def context(db: Session, ids: set[int]) -> Ctx:
    """ids: every item the page will cost or value (products and everything they take)."""
    s = mfg.settings(db)
    ps = settings(db)
    rec = mfg.recipes(db)
    hubs = {h.name: h for h in mfg.hub_systems(db)}
    adjusted = mfg.adjusted_prices(db, ids)
    price, detail = supply.material_prices(db, ids, s, s["build_hub"], adjusted)
    rows = {p.type_id: p for p in db.scalars(select(MarketPrice).where(MarketPrice.type_id.in_(ids)))} if ids else {}
    tinfo = mfg.types(db, ids)
    return Ctx(s=s, ps=ps, rec=rec, names={t: x.name for t, x in tinfo.items()}, types=tinfo, price=price,
               detail=detail, adjusted=adjusted,
               jbv={t: p.jita_buy for t, p in rows.items() if p.jita_buy},
               jsell={t: p.jita_sell for t, p in rows.items() if p.jita_sell},
               vol=volumes(db), hubs=hubs, jita_fee=supply.market_fee(s, "Jita"),
               export=supply.shipping_rate(s, "export"), db=db)


@dataclass
class Job:
    type_id: int
    name: str
    activity: str
    runs: int
    units: float                 # what one job makes (after reprocessing, for the unrefined route)
    seconds: float
    takes: dict[int, int]        # what the game takes for the job
    material_isk: float
    fee: float
    credit: float = 0.0          # byproducts back (unrefined route)
    route: str = ""              # "" | unrefined
    unpriced: list[int] = field(default_factory=list)
    made_inputs: list[int] = field(default_factory=list)   # inputs that are themselves reactions
    # chain: the same job with its reaction inputs made in your own slots
    chain_isk: float | None = None
    chain_slot_days: float | None = None
    chain_takes: dict[int, float] | None = None
    # valued
    each: float | None = None    # ISK a unit brings (first units sold)
    where: str = ""              # Corp JBV | Jita
    mode: str = "buy"
    vol_day: float | None = None

    @property
    def days(self) -> float:
        return self.seconds / 86400

    def cost(self, mode: str | None = None) -> float:
        base = self.chain_isk if (mode or self.mode) == "chain" and self.chain_isk is not None else self.material_isk
        return base + self.fee - self.credit

    def slot_days(self, mode: str | None = None) -> float:
        if (mode or self.mode) == "chain" and self.chain_slot_days is not None:
            return self.chain_slot_days
        return self.days

    def revenue(self) -> float | None:
        return self.units * self.each if self.each else None

    def profit(self, mode: str | None = None) -> float | None:
        r = self.revenue()
        if self.unpriced:                # an input with no price would look free
            return None
        return r - self.cost(mode) if r is not None else None

    def per_slot_day(self, mode: str | None = None) -> float | None:
        p, d = self.profit(mode), self.slot_days(mode)
        return p / d if p is not None and d > 0 else None

    def margin(self) -> float | None:
        p, c = self.profit(), self.cost()
        return p / c * 100 if p is not None and c > 0 else None

    def kinds(self, fuel: set[int]) -> int:
        """Kinds of input you have to hand over (fuel blocks aside)."""
        return sum(1 for t in self.takes if t not in fuel)


def make_job(ctx: Ctx, tid: int, runs: int, hub: str, me: int = 10, te: int = 20,
             recipe: calc.Recipe | None = None, units_per_run: float | None = None,
             credit_per_run: float = 0.0, route: str = "") -> Job | None:
    recipe = recipe or ctx.rec.get(tid)
    if recipe is None or runs <= 0:
        return None
    fac = ctx.facility(hub, recipe)
    mod = calc.material_modifier(recipe.activity, me, fac)
    takes = calc.job_materials(recipe.materials, [runs], mod)
    fee = calc.job_fee(calc.eiv(recipe.materials, runs, ctx.adjusted), fac).total
    secs = calc.planned_time(recipe, runs, te, fac)
    return Job(tid, ctx.names.get(tid, str(tid)), recipe.activity, runs,
               runs * (units_per_run if units_per_run is not None else recipe.units_per_run), secs, takes,
               sum(n * ctx.price.get(t, 0) for t, n in takes.items()), fee, credit=runs * credit_per_run,
               route=route, unpriced=[t for t in takes if not ctx.price.get(t)],
               made_inputs=[t for t in takes if t in ctx.rec and ctx.rec[t].activity == "reaction"],
               vol_day=ctx.vol.get(tid))


def unit_make(ctx: Ctx, tid: int, hub: str, per_job: int, memo: dict, seen: frozenset = frozenset()) -> tuple | None:
    """A reaction product made in your own slots: (ISK a unit, slot-days a unit, {bought input:
    units} a unit). Its own reaction inputs are made too, all the way down."""
    if tid in memo:
        return memo[tid]
    recipe = ctx.rec.get(tid)
    if recipe is None or recipe.activity != "reaction" or tid in seen:
        return None
    j = make_job(ctx, tid, per_job, hub)
    isk, slot, base = j.fee, j.days, {}
    for m, n in j.takes.items():
        sub = unit_make(ctx, m, hub, per_job, memo, seen | {tid})
        if sub is not None:
            isk += n * sub[0]
            slot += n * sub[1]
            for b, q in sub[2].items():
                base[b] = base.get(b, 0) + n * q
        else:
            isk += n * ctx.price.get(m, 0)
            base[m] = base.get(m, 0) + n
    memo[tid] = (isk / j.units, slot / j.units, {b: q / j.units for b, q in base.items()})
    return memo[tid]


def add_chain(ctx: Ctx, j: Job, hub: str, per_job: int, memo: dict) -> None:
    if not j.made_inputs:
        return
    isk, slot, base = 0.0, j.days, {}
    for m, n in j.takes.items():
        sub = unit_make(ctx, m, hub, per_job, memo) if m in j.made_inputs else None
        if sub is not None:
            isk += n * sub[0]
            slot += n * sub[1]
            for b, q in sub[2].items():
                base[b] = base.get(b, 0) + n * q
        else:
            isk += n * ctx.price.get(m, 0)
            base[m] = base.get(m, 0) + n
    j.chain_isk, j.chain_slot_days, j.chain_takes = isk, slot, base


def value(ctx: Ctx, j: Job, mode: str = "auto") -> Job:
    """Price what the job makes (corp first, else Jita) and pick buy or chain."""
    cap = ctx.cap(j.type_id)
    jbv, net = ctx.jbv.get(j.type_id), ctx.jita_net(j.type_id)
    if cap == 0 or not jbv:
        j.each, j.where = net, "Jita"
    else:
        j.each, j.where = jbv, "Corp JBV"
    if j.chain_isk is not None and mode != "buy":
        a, b = j.per_slot_day("buy"), j.per_slot_day("chain")
        j.mode = "chain" if mode == "chain" or (a is not None and b is not None and b > a) else "buy"
    return j


# ------------------------------------------------------------------ filling the slots

def fill(ctx: Ctx, jobs: list[Job], slots: float, budget: float = 0.0,
         first: list[Job] | None = None, sold: dict | None = None) -> dict:
    """Put jobs into `slots` for one cycle (each job's own length). `first` (your own builds' needs) go in before the
    earners. Each line: job, n (how many of it), units, corp / jita units, revenue, cost, profit.
    A job using your own slots for its inputs (chain) takes that many more slots."""
    lines, used, spent, left_out = [], 0.0, 0.0, []
    sold = sold if sold is not None else {}          # shared between pools, so an item isn't oversold
    for j in first or []:
        need = j.slot_days() / max(j.days, 1e-9)
        if used + need > slots + 1e-9:
            left_out.append({"job": j, "why": "no slot"})
            continue
        used += need
        spent += j.cost()
        lines.append({"job": j, "n": 1, "units": j.units, "corp": 0.0, "jita": 0.0, "revenue": 0.0,
                      "cost": j.cost(), "profit": 0.0, "own": True, "slots": need})
    ranked = sorted((j for j in jobs if (j.per_slot_day() or 0) > 0 and not j.unpriced),
                    key=lambda j: -j.per_slot_day())
    for j in ranked:
        need = j.slot_days() / max(j.days, 1e-9)
        limit = ctx.sell_limit(j.type_id, j.days)
        cap = ctx.cap(j.type_id)
        jbv, net = ctx.jbv.get(j.type_id) or 0.0, ctx.jita_net(j.type_id) or 0.0
        n, units, corp, jita, rev = 0, 0.0, 0.0, 0.0, 0.0
        while used + need <= slots + 1e-9:
            if budget and spent + j.cost() > budget:
                break
            done = sold.get(j.type_id, 0.0)
            if limit is None:
                if n >= 1:
                    break                                  # volume unknown: one job, no more
            elif done + j.units > max(limit, 0) and not (n == 0 and done == 0 and limit >= j.units * 0.5):
                break
            if cap is None:                                # no cap set: corp takes it at JBV
                c = j.units if jbv else 0.0
            else:
                c = max(0.0, min(j.units, cap - sold.get(("corp", j.type_id), 0.0))) if jbv else 0.0
            x = j.units - c
            if x and not net:
                break
            gain = c * jbv + x * net
            if gain <= j.cost():
                break                                      # past corp's cap it no longer pays
            n += 1
            units += j.units
            corp += c
            jita += x
            rev += gain
            used += need
            spent += j.cost()
            sold[j.type_id] = done + j.units
            sold[("corp", j.type_id)] = sold.get(("corp", j.type_id), 0.0) + c
        if n:
            lines.append({"job": j, "n": n, "units": units, "corp": corp, "jita": jita, "revenue": rev,
                          "cost": n * j.cost(), "profit": rev - n * j.cost(), "own": False, "slots": n * need})
        if used >= slots - 1e-9:
            break
    shop: dict[int, float] = {}
    for ln in lines:
        j = ln["job"]
        takes = j.chain_takes if j.mode == "chain" and j.chain_takes is not None else j.takes
        for t, q in takes.items():
            shop[t] = shop.get(t, 0) + q * ln["n"]
    profit = sum(ln["profit"] for ln in lines)
    return {"lines": lines, "slots_used": used, "slots": slots, "spent": spent, "profit": profit,
            "per_day": sum(ln["profit"] / ln["job"].days for ln in lines if ln["job"].days > 0),
            "left_out": left_out, "sold": sold,
            "shop": {t: int(math.ceil(q)) for t, q in shop.items()},
            "shop_text": "\n".join(f"{ctx.names.get(t, t)} {int(math.ceil(q))}" for t, q in sorted(
                shop.items(), key=lambda kv: ctx.names.get(kv[0], "")))}


# ------------------------------------------------------------------ reactions

def reaction_ids(db: Session) -> tuple[list[int], set[int]]:
    """(reaction products worth listing, every type they touch)."""
    rec = mfg.recipes(db)
    routes = mfg.alchemy_routes(db)
    unrefined = {a.unrefined for a in routes.values()}
    products = [t for t, r in rec.items() if r.activity == "reaction" and t not in unrefined]
    ids = set(products)
    for t in products:
        ids |= set(rec[t].materials)
    for a in routes.values():
        ids |= set(a.recipe.materials) | set(a.reproc) | {a.product}
    return products, ids


def reaction_jobs(db: Session, ctx: Ctx, runs: int, hub: str, mode: str = "auto",
                  unrefined: bool = True) -> list[Job]:
    """Every reaction as one job of `runs`, valued; with the unrefined route beside it."""
    products, _ids = reaction_ids(db)
    memo: dict = {}
    out = []
    for t in products:
        j = make_job(ctx, t, runs, hub)
        if j is None:
            continue
        add_chain(ctx, j, hub, runs, memo)
        out.append(value(ctx, j, mode))
    if unrefined:
        y = float(ctx.s.get("alchemy_yield") or 50)
        for x, a in mfg.alchemy_routes(db).items():
            per_x, by = mfg.alchemy_yield_per_run(a, y)
            if per_x <= 0:
                continue
            credit = sum(q * ctx.price.get(m, 0) for m, q in by.items())
            j = make_job(ctx, x, runs, hub, recipe=a.recipe, units_per_run=per_x, credit_per_run=credit,
                         route="unrefined")
            if j is not None:
                j.name = ctx.names.get(x, str(x))
                out.append(value(ctx, j, "buy"))
    return out


def fuel_ids(db: Session, ids) -> set[int]:
    return {t for t, g in supply.groups_for(db, set(ids)).items() if g == "Fuel Block"}


# ------------------------------------------------------------------ long jobs (window) and finder

def runs_in(ctx: Ctx, recipe: calc.Recipe, hub: str, te: int, days: float) -> int:
    """How many runs one job fits in `days` in this hub."""
    one = calc.planned_time(recipe, 1, te, ctx.facility(hub, recipe))
    return int(days * 86400 // one) if one > 0 else 0


FIND_MAX = 600          # the most items the Finder costs at once (each is a job to price)


def find_choice(text: str) -> list[str]:
    """What the Finder is asked to look at, from its saved text: group names, or a whole
    category as "cat:<name>", joined by "|". (An older save holds one group name.)"""
    return [g for g in (x.strip() for x in str(text or "").split("|")) if g]


def group_products(db: Session, groups: list[str]) -> list[int]:
    """Everything you can manufacture in these groups; an entry "cat:<name>" is a whole category."""
    made, by, cat = _made(db)
    names = {g for g in groups if not g.startswith("cat:")}
    cats = {g[4:] for g in groups if g.startswith("cat:")}
    return [t for t in made if by.get(t) in names or cat.get(t) in cats]


def _made(db: Session) -> tuple[list[int], dict[int, str], dict[int, str]]:
    """(every item you can manufacture, its group name, its category name), from the blueprint data."""
    from app.models import SdeCategory, SdeGroup
    from app.models.manufacturing import SdeType
    rec = mfg.recipes(db)
    made = [t for t, r in rec.items() if r.activity == "manufacturing"]
    types = list(db.scalars(select(SdeType).where(SdeType.type_id.in_(made)))) if made else []
    groups = {g.group_id: g.name for g in db.scalars(select(SdeGroup))}
    cats = {c.category_id: c.name for c in db.scalars(select(SdeCategory))}
    return made, {t.type_id: groups.get(t.group_id, "") for t in types}, {t.type_id: cats.get(t.category_id, "") for t in types}


def product_groups(db: Session) -> list[tuple[str, int, str]]:
    """Every group that has something you can manufacture: (group, how many items, its category)."""
    made, by, cat = _made(db)
    count: dict[str, int] = {}
    of: dict[str, str] = {}
    for t in made:
        g = by.get(t)
        if g:
            count[g] = count.get(g, 0) + 1
            of.setdefault(g, cat.get(t, ""))
    return sorted((g, n, of[g]) for g, n in count.items())


def find_search(db: Session, q: str, limit: int = 12) -> dict:
    """The Finder's search: groups and manufacturable items whose name holds every word
    typed, names that start with it first. -> {groups: [{name, n, cat}], items: [{name, group}]}"""
    from app.models.manufacturing import SdeType
    words = [w for w in str(q or "").lower().split() if w][:5]
    if not words or len("".join(words)) < 2:
        return {"groups": [], "items": []}
    hit = lambda name: all(w in name.lower() for w in words)          # noqa: E731
    first = lambda name: (not name.lower().startswith(words[0]), len(name), name)      # noqa: E731
    groups = [{"name": g, "n": n, "cat": c} for g, n, c in product_groups(db) if hit(g)]
    made, by, _cat = _made(db)
    names = {t.type_id: t.name for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(made)))} if made else {}
    items = [{"name": n, "group": by.get(t, "")} for t, n in names.items() if hit(n) and by.get(t)]
    return {"groups": sorted(groups, key=lambda g: first(g["name"]))[:limit], "n_groups": len(groups),
            "group_items": sum(g["n"] for g in groups),
            "items": sorted(items, key=lambda i: first(i["name"]))[:limit]}


def touch(db: Session, products: list[int]) -> set[int]:
    rec = mfg.recipes(db)
    ids = set(products)
    for t in products:
        ids |= set(rec[t].materials)
    return ids
