"""The arithmetic of EVE industry, exactly as the game does it. Pure functions, no database.

Materials, per JOB (not per run):
    required = max(runs, ceil(round(runs * base * modifier, 2)))
    modifier = (1 - ME/100) * (1 - structure ME) * (1 - rig ME * security multiplier)
Rounding happens per job, so splitting runs across jobs (copy run limits) can cost more,
and some run counts waste less than others (see breakpoints()).

Reactions have no ME and no structure material bonus; only reactor rigs.

Job fee:
    EIV = sum(base quantity * runs * adjusted price)        (ME 0, no bonuses)
    fee = EIV * (cost index * (1 - structure cost bonus) + facility tax + SCC surcharge)

Time:
    base time * runs * (1 - TE/100) * (1 - structure TE) * (1 - rig TE * security) * skills

Sources: CCP / the "Formulas of EVE industry" sheet for the material rounding; rig and
structure numbers from the game's own item data.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

# Structure role bonuses: material, time, job cost.
STRUCTURES = {
    "Raitaru": ("engineering", 0.01, 0.15, 0.03),
    "Azbel": ("engineering", 0.01, 0.20, 0.04),
    "Sotiyo": ("engineering", 0.01, 0.30, 0.05),
    "Athanor": ("refinery", 0.0, 0.0, 0.0),
    "Tatara": ("refinery", 0.0, 0.25, 0.0),
}
# Research rigs (time, cost) by tier, before the security multiplier.
RESEARCH_RIGS = {"none": (0.0, 0.0), "t1": (0.20, 0.10), "t2": (0.24, 0.12)}
# Rig bonus by tier: (material, time), before the security multiplier.
RIGS = {"none": (0.0, 0.0), "t1": (0.02, 0.20), "t2": (0.024, 0.24)}
# Security multipliers: engineering rigs and reactor rigs differ.
MFG_SEC = {"high": 1.0, "low": 1.9, "null": 2.1}
REACTION_SEC = {"high": 0.0, "low": 1.0, "null": 1.1}

SCC_SURCHARGE = 4.0          # %, manufacturing and reactions
MAX_ME, MAX_TE = 10, 20


def security_band(security: float | None, system_id: int | None = None) -> str:
    """high (0.45+, shows as 0.5+), low (above 0.0), null (0.0 and below, and w-space)."""
    if system_id and system_id >= 31_000_000:
        return "null"
    if security is None:
        return "null"
    if security >= 0.45:
        return "high"
    return "low" if security > 0.0 else "null"


@dataclass
class Facility:
    """Where a job runs and what it gets from the structure and its rigs."""
    structure: str = "Sotiyo"          # Raitaru / Azbel / Sotiyo / Athanor / Tatara / NPC
    band: str = "null"                 # high / low / null
    me_rig: str = "t2"
    te_rig: str = "t2"
    rigged: bool = True                # the rigs cover this product family
    tax: float = 0.0                   # facility tax, %
    cost_index: float = 0.0            # system cost index for the activity (0.0523 = 5.23%)
    scc: float = SCC_SURCHARGE         # %
    name: str = ""
    system: str = ""                   # solar system name, for explanations
    index_src: str = ""                # esi / override / missing

    def role(self) -> tuple[str, float, float, float]:
        return STRUCTURES.get(self.structure, ("npc", 0.0, 0.0, 0.0))

    def rig_me(self, activity: str) -> float:
        if not self.rigged:
            return 0.0
        sec = (MFG_SEC if activity == "manufacturing" else REACTION_SEC)[self.band]
        return RIGS.get(self.me_rig, RIGS["none"])[0] * sec

    def rig_te(self, activity: str) -> float:
        if not self.rigged:
            return 0.0
        sec = (MFG_SEC if activity == "manufacturing" else REACTION_SEC)[self.band]
        return RIGS.get(self.te_rig, RIGS["none"])[1] * sec


def material_modifier(activity: str, me: int, fac: Facility) -> float:
    if activity == "reaction":
        return 1 - fac.rig_me("reaction")
    _kind, struct_me, _te, _cost = fac.role()
    return (1 - me / 100) * (1 - struct_me) * (1 - fac.rig_me("manufacturing"))


def job_quantity(base: int, runs: int, modifier: float) -> int:
    """One material for one job: what the game takes out of your hangar."""
    if runs <= 0 or base <= 0:
        return 0
    return max(runs, math.ceil(round(runs * base * modifier, 2)))


def split_runs(runs: int, per_job: int | None) -> list[int]:
    """Jobs needed for `runs`: full jobs of per_job runs (a copy's runs, or your
    reaction run limit), then the rest."""
    if runs <= 0:
        return []
    if not per_job or per_job <= 0 or runs <= per_job:
        return [runs]
    full, rest = divmod(runs, per_job)
    return [per_job] * full + ([rest] if rest else [])


def split_balanced(runs: int, n: int) -> list[int]:
    """`runs` spread over n jobs as evenly as possible (250 over 5 -> 50 each)."""
    n = max(1, min(n, runs))
    base, extra = divmod(runs, n)
    return [base + 1] * extra + [base] * (n - extra)


def job_materials(materials: dict[int, int], jobs: list[int], modifier: float) -> dict[int, int]:
    """Total of each material over these jobs (each job rounded on its own)."""
    out: dict[int, int] = {}
    for tid, base in materials.items():
        out[tid] = sum(job_quantity(base, r, modifier) for r in jobs)
    return out


def eiv(materials: dict[int, int], runs: int, adjusted: dict[int, float]) -> float:
    """Estimated item value: base quantities (ME 0) times CCP's adjusted prices."""
    return sum(base * runs * (adjusted.get(tid) or 0.0) for tid, base in materials.items())


@dataclass
class JobFee:
    eiv: float
    cost_index: float
    gross: float           # EIV * index
    structure_bonus: float  # gross reduction from the structure role
    facility_tax: float
    scc: float
    total: float


def job_fee(value: float, fac: Facility) -> JobFee:
    _kind, _me, _te, cost_bonus = fac.role()
    gross = value * fac.cost_index
    bonus = gross * cost_bonus
    tax = value * fac.tax / 100
    scc = value * fac.scc / 100
    return JobFee(value, fac.cost_index, gross, bonus, tax, scc, gross - bonus + tax + scc)


def job_time(base_seconds: int, runs: int, activity: str, te: int, fac: Facility,
             skill_multiplier: float = 1.0) -> float:
    if activity == "reaction":
        _k, _me, struct_te, _c = fac.role()
        return base_seconds * runs * (1 - struct_te) * (1 - fac.rig_te("reaction")) * skill_multiplier
    _k, _me, struct_te, _c = fac.role()
    return (base_seconds * runs * (1 - te / 100) * (1 - struct_te)
            * (1 - fac.rig_te("manufacturing")) * skill_multiplier)


# The pilot a plan assumes when it has no character to go by: every industry skill at 5.
PLAN_SKILLS = {"Industry": 5, "Advanced Industry": 5, "Reactions": 5}
PLAN_SCIENCE_LEVEL = 5


def planned_time(recipe: "Recipe", runs: int, te: int, fac: Facility, levels: dict[str, int] | None = None) -> float:
    """How long one job of `runs` runs for the pilot the plan assumes (PLAN_SKILLS, or the
    levels given). The one place a job's planned length is worked out: the split into
    jobs, the lengths shown, the hub comparison and the job planners all use it. A Tech II
    job also gets its science skills (recipe.science of them, at 5). TE only counts for
    manufacturing. The slot plan times each job again for the character who runs it."""
    mult = skill_multiplier(recipe.activity, PLAN_SKILLS if levels is None else levels)
    if recipe.activity == "manufacturing":
        mult *= (1 - 0.01 * PLAN_SCIENCE_LEVEL) ** recipe.science
    return job_time(recipe.time, runs, recipe.activity, te if recipe.activity == "manufacturing" else 0, fac, mult)


def skill_multiplier(activity: str, levels: dict[str, int], science: list[str] | None = None) -> float:
    """Character skills on job time. Manufacturing: Industry 4%/level, Advanced Industry
    3%/level, and for Tech II each required science skill 1%/level. Reactions: 4%/level."""
    if activity == "reaction":
        return 1 - 0.04 * levels.get("Reactions", 0)
    m = (1 - 0.04 * levels.get("Industry", 0)) * (1 - 0.03 * levels.get("Advanced Industry", 0))
    for s in science or []:
        m *= 1 - 0.01 * levels.get(s, 0)
    return m


# ------------------------------------------------------------------ breakpoints

@dataclass
class Breakpoint:
    runs: int                    # what you asked for
    better: int                  # a run count that wastes less per unit
    per_unit_now: float          # material cost per unit of output
    per_unit_better: float
    extra_cost: float            # added material cost for the extra runs
    extra_runs: int
    marginal_pct: float          # cost of the extra runs vs a normal run, %
    note: str = ""


def material_cost(materials: dict[int, int], jobs: list[int], modifier: float,
                  price: dict[int, float]) -> float:
    q = job_materials(materials, jobs, modifier)
    return sum(n * (price.get(t) or 0.0) for t, n in q.items())


def rounding_waste(materials: dict[int, int], jobs: list[int], modifier: float,
                   price: dict[int, float]) -> float:
    """ISK lost to rounding up: what the jobs take minus the exact fractional amounts."""
    waste = 0.0
    for tid, base in materials.items():
        for r in jobs:
            exact = r * base * modifier
            got = job_quantity(base, r, modifier)
            waste += max(0.0, got - exact) * (price.get(tid) or 0.0)
    return waste


def breakpoints(materials: dict[int, int], runs: int, per_job: int | None, modifier: float,
                price: dict[int, float], look_ahead: int | None = None,
                min_saving_pct: float = 0.1, max_marginal_pct: float = 100.0) -> Breakpoint | None:
    """Would a few more runs cost less per unit? E.g. 19 runs round each material up, but
    the 20th run fits in that rounding almost for free. Returns the best nearby run count
    that lowers the material cost per unit by at least min_saving_pct, and whose extra
    runs cost at most max_marginal_pct of a normal run, or None. The build list's own items
    take any saving (you choose those quantities); items made along the way only flag
    real bargains, since their extra output would just sit in stock."""
    if runs <= 0 or not materials:
        return None
    look_ahead = look_ahead or max(3, min(50, runs // 5 + 2))
    now_cost = material_cost(materials, split_runs(runs, per_job), modifier, price)
    if now_cost <= 0:
        return None
    now = now_cost / runs
    best = None
    for r in range(runs + 1, runs + look_ahead + 1):
        cost = material_cost(materials, split_runs(r, per_job), modifier, price)
        per = cost / r
        saving = (now - per) / now * 100
        marginal = (cost - now_cost) / (r - runs) / now * 100
        if saving >= min_saving_pct and marginal <= max_marginal_pct \
                and (best is None or per < best[1] - 1e-9):
            best = (r, per, cost)
    if best is None:
        return None
    r, per, cost = best
    extra = cost - now_cost
    marginal = extra / (r - runs) / now * 100 if now else 0
    return Breakpoint(runs, r, now, per, extra, r - runs, marginal,
                      f"{r} runs instead of {runs}: the extra {r - runs} run{'s' if r - runs != 1 else ''} "
                      f"cost {marginal:.0f}% of a normal run (rounding already paid for most of it), "
                      f"so each unit is {(now - per) / now * 100:.2f}% cheaper.")


# ------------------------------------------------------------------ build tree

@dataclass
class Recipe:
    """How a type is made: blueprint, activity, units per run, base materials per run."""
    blueprint_type_id: int
    activity: str                    # manufacturing | reaction
    units_per_run: int
    materials: dict[int, int]
    time: int = 0                    # seconds per run
    max_runs: int = 1                # runs per copy (maxProductionLimit)
    family: str = ""                 # rig family the product falls in
    science: int = 0                 # Tech II: the science skills the job asks for (each cuts 1% of its time a level)


@dataclass
class Settings:
    """Per type: ME/TE, copy or original, runs per job. Defaults for everything else."""
    me: int = MAX_ME
    te: int = MAX_TE
    bpo: bool = False
    runs_per_job: int | None = None   # None: a copy's max runs (BPC) / unlimited (BPO)


@dataclass
class Step:
    """One item made in the plan: all its jobs together."""
    type_id: int
    recipe: Recipe
    units_needed: int
    runs: int
    jobs: list[int]
    me: int
    te: int
    bpo: bool
    modifier: float
    materials: dict[int, int]        # totals over all jobs
    facility: Facility
    excess: int                      # made beyond what's needed
    eiv: float = 0.0
    fee: JobFee | None = None
    seconds: float = 0.0
    waste_isk: float = 0.0
    breakpoint: Breakpoint | None = None
    row: int | None = None           # the build-list row it came from (top-level items)
    depth: int = 0


@dataclass
class Plan:
    steps: list[Step] = field(default_factory=list)
    buy: dict[int, int] = field(default_factory=dict)        # raw / bought materials, to buy
    uses: dict[int, set[int]] = field(default_factory=dict)  # type -> types it goes into
    need: dict[int, int] = field(default_factory=dict)       # bought materials before stock
    from_stock: dict[int, int] = field(default_factory=dict) # taken from the stockpile
    from_jobs: dict[int, int] = field(default_factory=dict)  # covered by jobs already running
    demand: dict[int, int] = field(default_factory=dict)     # made items: needed before stock (with any extra asked for)
    more: dict[int, int] = field(default_factory=dict)       # made items: units made on top of what the build needs, kept as stock
    more_done: dict[int, int] = field(default_factory=dict)  # of those, already turned out by the build's own jobs
    row_started: dict[int, int] = field(default_factory=dict)  # build-list items: units the build's own jobs made or are making



def plan(rows: list[dict], recipes: dict[int, Recipe], settings: dict[int, Settings],
         facility_for, adjusted: dict[int, float], price: dict[int, float],
         buy: set[int] = frozenset(), default: Settings | None = None,
         reaction_runs: int = 250, skills: dict[str, int] | None = None,
         stock: dict[int, int] | None = None, in_production: dict[int, int] | None = None,
         split_days: dict[str, float] | None = None, row_buy: set[int] | None = None,
         make_total: dict[int, int] | None = None, rows_started: dict[int, tuple[int, int]] | None = None,
         parts_done: dict[int, tuple[int, int]] | None = None) -> Plan:
    """Expand the build list into steps, all the way down.

    rows: [{"type_id", "units", "me", "te", "bpo", "runs_per_job"}] (the build list; each
    row is its own step). Intermediate items are added up over everything that needs
    them, then made in one step, so rounding is paid once. Items in `buy`, and anything
    without a recipe, are bought. row_buy: the build-list rows that are bought instead of made
    (default: the same as `buy`); the caller narrows it to the rows you set to Buy yourself, so
    a rule such as Never build only decides what happens to an item as a part of something else.
    facility_for(recipe) -> Facility.
    stock / in_production: units already on hand / coming out of running jobs. They cover
    intermediates and bought materials (stock first, then jobs), never the build-list rows
    themselves; whatever they cover isn't made or bought.
    make_total: {part: units to make in all}. A part the build needs fewer of than that is
    made up to that number in the same job; the rest is kept as stock (Plan.more, and the
    step's excess). A number at or under what the build needs changes nothing. Running jobs
    count toward the whole number; stock only toward what the build itself needs.
    rows_started: {build-list item: (units its build's own jobs have made or are making, how
    many of those are still in a job)}. A committed build's product is not asked for again
    once its job is in: those units leave the row (Plan.row_started), the ones still in a job
    show as running (Plan.from_jobs).
    parts_done: {part: (units its build's own jobs already turned out, units made on top of the
    whole build's need)}. A committed build that made its forty does not make the spare of
    them again: what is delivered comes off the number asked for in all (Plan.more_done).
    """
    default = default or Settings()
    levels = skills if skills is not None else PLAN_SKILLS
    out = Plan()
    demand: dict[int, int] = {}
    depth: dict[int, int] = {}
    left = {t: n for t, n in (stock or {}).items() if n > 0}
    coming = {t: n for t, n in (in_production or {}).items() if n > 0}

    def cover(tid: int, n: int) -> int:
        """Take what's on hand / in production off n; returns what's still needed."""
        take = min(left.get(tid, 0), n)
        if take:
            left[tid] -= take
            out.from_stock[tid] = out.from_stock.get(tid, 0) + take
            n -= take
        take = min(coming.get(tid, 0), n)
        if take:
            coming[tid] -= take
            out.from_jobs[tid] = out.from_jobs.get(tid, 0) + take
            n -= take
        return n

    def make(type_id, recipe, units, s: Settings, row=None, level=0):
        runs = math.ceil(units / recipe.units_per_run) if units > 0 else 0
        if recipe.activity == "reaction":
            per_job = s.runs_per_job or reaction_runs
        elif s.bpo:
            per_job = s.runs_per_job
        else:
            per_job = s.runs_per_job or recipe.max_runs
        jobs = split_runs(runs, per_job)
        fac = facility_for(recipe)
        # Split over days: no job may run longer than the limit set for this kind of job; the
        # runs are spread evenly over as many jobs as that takes (more jobs, so more slots).
        limit = float((split_days or {}).get(recipe.activity) or 0) * 86400
        if limit > 0 and runs > 1:
            one = planned_time(recipe, 1, s.te, fac, levels)
            need = math.ceil(runs * one / limit) if one > 0 else 1
            if need > len(jobs):
                jobs = split_balanced(runs, need)
        mod = material_modifier(recipe.activity, s.me, fac)
        mats = job_materials(recipe.materials, jobs, mod)
        value = eiv(recipe.materials, runs, adjusted)
        fac_fee = job_fee(value, fac)
        step = Step(type_id, recipe, units, runs, jobs, s.me if recipe.activity == "manufacturing" else 0,
                    s.te if recipe.activity == "manufacturing" else 0, s.bpo, mod, mats, fac,
                    runs * recipe.units_per_run - units, value, fac_fee,
                    sum(planned_time(recipe, r, s.te, fac, levels) for r in jobs),
                    rounding_waste(recipe.materials, jobs, mod, price),
                    breakpoints(recipe.materials, runs, per_job, mod, price,
                                max_marginal_pct=100.0 if row is not None else 50.0), row, level)
        out.steps.append(step)
        for tid, n in mats.items():
            out.uses.setdefault(tid, set()).add(type_id)
            depth[tid] = max(depth.get(tid, 0), level + 1)
            if tid in recipes and tid not in buy:
                demand[tid] = demand.get(tid, 0) + n
            else:
                out.need[tid] = out.need.get(tid, 0) + n

    # The build list.
    started = {int(t): [int(a), int(b)] for t, (a, b) in (rows_started or {}).items()}
    for i, r in enumerate(rows):
        recipe = recipes.get(r["type_id"])
        if recipe is None or r["type_id"] in (buy if row_buy is None else row_buy):
            out.need[r["type_id"]] = out.need.get(r["type_id"], 0) + r["units"]
            continue
        units = r["units"]
        got = started.get(r["type_id"])
        if got and got[0] > 0:                           # the build's own jobs for this product are already in
            take = min(units, got[0])
            live = min(take, got[1])
            got[0], got[1] = got[0] - take, got[1] - live
            out.row_started[r["type_id"]] = out.row_started.get(r["type_id"], 0) + take
            if live:
                out.from_jobs[r["type_id"]] = out.from_jobs.get(r["type_id"], 0) + live
            units -= take
            if units <= 0:
                continue
        make(r["type_id"], recipe, units,
             Settings(r.get("me", default.me), r.get("te", default.te), r.get("bpo", False),
                      r.get("runs_per_job")), row=i)

    # Everything under it, parents before children: an item is made once every item that
    # uses it has been planned (so its demand is complete).
    order = _topological(recipes, set(demand), buy)
    done: set[int] = set()
    for tid in order:
        if tid in done or tid not in demand:
            continue
        done.add(tid)
        extra = max(0, int((make_total or {}).get(tid, 0)) - demand[tid])
        ready = (parts_done or {}).get(tid)
        if ready:
            extra = min(extra, ready[1])                 # (hulls already installed took their parts: that is no extra)
        out.demand[tid] = demand[tid] + extra
        in_stock = min(left.get(tid, 0), demand[tid])
        units = cover(tid, demand[tid])                  # stock covers the build's own need; the extra is made on top
        if ready and extra:                              # less what its own jobs have already delivered
            still = max(0, int(make_total[tid]) - ready[0] - (demand[tid] - in_stock))
            out.more_done[tid] = max(0, extra - still)
            extra = min(extra, still)
        if extra or out.more_done.get(tid):
            out.more[tid] = extra + out.more_done.get(tid, 0)
        if extra:
            # ... but a job already making it IS the making: what it turns out beyond the
            # build's need counts toward the extra, so a job for the whole number leaves nothing to install.
            running = min(coming.get(tid, 0), extra)
            if running:
                coming[tid] -= running
                out.from_jobs[tid] = out.from_jobs.get(tid, 0) + running
            units += extra - running
        if units > 0:
            before = len(out.steps)
            make(tid, recipes[tid], units, settings.get(tid, default), level=depth.get(tid, 1))
            if extra and len(out.steps) > before:
                out.steps[-1].excess += extra             # spare units, valued like any other spare
    for tid, n in out.need.items():
        rest = cover(tid, n)
        if rest > 0:
            out.buy[tid] = rest
    return out


def count_jobs(rows: list[dict], recipes: dict[int, Recipe], settings: dict[int, Settings],
               buy: set[int] = frozenset(), reaction_runs: int = 250,
               row_buy: set[int] | None = None) -> tuple[int, dict[int, int]]:
    """How many jobs this build list comes to, without planning it: (total, {item: jobs}).
    The same walk as plan() with plain arithmetic (no stock, no per-job rounding, no split
    over days), so it costs next to nothing however large the quantities are. Used to refuse
    a build far too large to plan before it is planned."""
    jobs: dict[int, int] = {}
    demand: dict[int, int] = {}

    def make(type_id: int, recipe: Recipe, units: int, s: Settings | None) -> None:
        runs = math.ceil(units / recipe.units_per_run) if units > 0 else 0
        if recipe.activity == "reaction":
            per_job = (s.runs_per_job if s else None) or reaction_runs
        elif s is not None and s.bpo:
            per_job = s.runs_per_job
        else:
            per_job = (s.runs_per_job if s else None) or recipe.max_runs
        n = math.ceil(runs / per_job) if per_job and per_job > 0 else (1 if runs else 0)
        jobs[type_id] = jobs.get(type_id, 0) + n
        for tid, base in recipe.materials.items():
            if tid in recipes and tid not in buy:
                demand[tid] = demand.get(tid, 0) + base * runs

    for r in rows:
        recipe = recipes.get(r["type_id"])
        if recipe is None or r["type_id"] in (buy if row_buy is None else row_buy):
            continue
        make(r["type_id"], recipe, r["units"], Settings(r.get("me", 0), r.get("te", 0), r.get("bpo", False),
                                                        r.get("runs_per_job")))
    done: set[int] = set()
    for tid in _topological(recipes, set(demand), buy):
        if tid in done or tid not in demand:
            continue
        done.add(tid)
        make(tid, recipes[tid], demand[tid], settings.get(tid))
    return sum(jobs.values()), jobs


def _topological(recipes: dict[int, Recipe], start: set[int], buy) -> list[int]:
    """Types reachable from `start` through recipes, each before all its materials."""
    seen: set[int] = set()
    post: list[int] = []

    def visit(t):
        if t in seen:
            return
        seen.add(t)
        rec = recipes.get(t)
        if rec and t not in buy:
            for m in rec.materials:
                if m in recipes and m not in buy:
                    visit(m)
        post.append(t)
    for t in sorted(start):
        visit(t)
    return list(reversed(post))
