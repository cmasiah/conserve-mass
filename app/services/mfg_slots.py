"""Manufacturing › slot plan: spread a build's jobs over the characters' free slots.

- Builders: characters with Slots switched on, minus any you leave out for this build.
- Each job goes to a character who has the blueprint's required skills, in a free slot of
  the right kind (manufacturing or reactions).
- Job time uses that character's own skills (Industry, Advanced Industry, Reactions, the
  Tech II science skills) and time implants ('Beancounter' hardwirings).
- Jobs are placed level by level, deepest in the tree first (reactions, then components,
  then the items on the build list), so what feeds a job is placed before it. A job starts
  when its OWN inputs are made and a slot is free: it does not wait for the rest of the
  level under it. Inside a level the jobs that can start soonest come first, then the
  longest, each in the slot that ends it soonest (a good, simple schedule; not a perfect
  one). Where several end it at the same time, the jobs of one item stay together, with
  whoever has room for the most of them; a job that starts later takes the slot that comes
  free just before it, and leaves the ones free now to jobs that can start now. Faster characters (time implants, better skills) finish long jobs soonest, so they
  get them.
- Home-corp characters come first: someone outside it only gets a job when that finishes
  well ahead of the best home-corp slot.
- One slot per character is kept free (a setting): it only takes a job that's done within
  20 hours, or one no other slot can run.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Character, CharacterSkill, Corporation, EntityName, SdeSkill, SdeType
from app.services import charinfo, industry
from app.services import mfg_calc as calc

CATEGORY = {"manufacturing": "manufacturing", "reaction": "reactions"}
BASE_SKILLS = {"Industry", "Advanced Industry", "Reactions", "Capital Ship Construction",
               "Mass Production", "Advanced Mass Production", "Mass Reactions",
               "Advanced Mass Reactions"}
RESERVE_HOURS = 20                # a kept-free slot still takes a job done by then
OUTSIDER_PENALTY = 4.0            # × job time: how much sooner an out-of-corp slot must finish (a last resort)
# Time hardwirings: Zainou 'Beancounter' Industry BX-801 / 802 / 804 = 1 / 2 / 4% faster
# manufacturing; the Reactions RX- line the same for reactions.
_IMPLANT_RE = re.compile(r"'Beancounter' (Industry|Reactions) [A-Z]{2}-80([124])\b")


def implant_time(names: list[str]) -> dict[str, float]:
    """{activity: time multiplier} from a character's implants."""
    out = {"manufacturing": 1.0, "reaction": 1.0}
    for n in names:
        m = _IMPLANT_RE.search(n or "")
        if m:
            act = "manufacturing" if m[1] == "Industry" else "reaction"
            out[act] *= 1 - int(m[2]) / 100
    return out


@dataclass
class Builder:
    character: Character
    levels: dict[int, int]                  # skill id -> active level
    by_name: dict[str, int]                 # skill name -> active level
    slots: dict[str, int]                   # category -> slots to use
    busy: dict[str, int]                    # category -> slots running jobs now
    implants: dict[str, float]
    lanes: dict[str, list[float]] = field(default_factory=dict)   # category -> free at (s)
    jobs: list[dict] = field(default_factory=list)
    home: bool = False                      # in a home corp: gets jobs first
    capacity: dict[str, int] = field(default_factory=dict)       # category -> slots in all
    reserve: dict[str, int] = field(default_factory=dict)        # category -> slot kept free
    imp_names: list[str] = field(default_factory=list)           # implants worn, by name
    frees: dict[str, list[float]] = field(default_factory=dict)  # category -> busy slots free in (s)

    @property
    def has_implant(self) -> bool:
        return any(v < 1 for v in self.implants.values())

    def relevant_implants(self) -> list[dict]:
        """The time implants that actually speed up the kind of job this character was given."""
        acts = {j["activity"] for j in self.jobs}
        out = []
        for n in self.imp_names:
            m = _IMPLANT_RE.search(n or "")
            act = ("manufacturing" if m[1] == "Industry" else "reaction") if m else None
            if act and act in acts:
                out.append({"name": n, "pct": int(m[2]), "activity": act})
        return out

    def can(self, req: dict[int, int]) -> bool:
        return all(self.levels.get(s, 0) >= lvl for s, lvl in req.items())


@dataclass
class SlotPlan:
    builders: list[Builder]
    left_out: list[Character]
    stages: list[dict]                       # {depth, label, seconds, start, end, jobs}; levels overlap in time
    unassigned: list[dict]                   # jobs nobody can run, with why
    total_seconds: float
    floor_seconds: float                     # longest single job per stage: no slot count beats it
    skill_names: dict[int, str]
    can_do: dict[int, list[int]] = field(default_factory=dict)    # product -> characters able to build it
    nobody: set[int] = field(default_factory=set)   # products no tracked character has the skills for
    left_out_builders: list[Builder] = field(default_factory=list)   # the left-out ones with their slots, for the side window


def requirements(db: Session, blueprints: set[int]) -> dict[tuple[int, str], dict[int, int]]:
    out: dict[tuple[int, str], dict[int, int]] = {}
    if not blueprints:
        return out
    for r in db.scalars(select(SdeSkill).where(SdeSkill.blueprint_type_id.in_(blueprints))):
        out.setdefault((r.blueprint_type_id, r.activity), {})[r.skill_id] = r.level
    return out


def builders(db: Session, left_out: set[int], all_slots: bool) -> tuple[list[Builder], list[Character]]:
    rows = [r for r in industry.character_overview(db) if r.has_skills]
    ids = [r.character.character_id for r in rows]
    skills: dict[int, dict[int, int]] = {}
    for s in db.scalars(select(CharacterSkill).where(CharacterSkill.character_id.in_(ids))) if ids else []:
        skills.setdefault(s.character_id, {})[s.skill_id] = s.active_level or 0
    names = {e.entity_id: e.name for e in db.scalars(
        select(EntityName).where(EntityName.entity_id.in_({k for d in skills.values() for k in d})))}
    home_corps = set(db.scalars(select(Corporation.corporation_id).where(Corporation.is_home.is_(True))))
    # Slots busy now free up when their job ends (a finished job once it's delivered: now).
    frees: dict[int, dict[str, list[float]]] = {}
    if ids and not all_slots:
        from app.db import utcnow
        from app.models import IndustryJob
        from app.services.mfg_supply import JOB_ACTIVITIES, RUNNING
        now = utcnow()
        for j in db.scalars(select(IndustryJob).where(IndustryJob.installer_id.in_(ids), IndustryJob.status.in_(RUNNING),
                                                      IndustryJob.activity_id.in_(list(JOB_ACTIVITIES)))):
            cat = CATEGORY[JOB_ACTIVITIES[j.activity_id]]
            left = max(0.0, (j.end_date - now).total_seconds()) if j.end_date and j.status == "active" else 0.0
            frees.setdefault(j.installer_id, {}).setdefault(cat, []).append(left)
    out, skipped = [], []
    for r in rows:
        ch = r.character
        if ch.character_id in left_out:
            skipped.append(ch)
            continue
        info = charinfo.get(db, ch.character_id)
        imp_names = list(charinfo._names(db, info.get("implants") or []).values())
        lv = skills.get(ch.character_id, {})
        slots = {c: (r.capacity.get(c, 0) if all_slots else r.free(c)) for c in ("manufacturing", "reactions")}
        out.append(Builder(ch, lv, {names.get(k, str(k)): v for k, v in lv.items()}, slots,
                           {c: r.used.get(c, 0) for c in slots}, implant_time(imp_names),
                           home=ch.corporation_id in home_corps,
                           capacity={c: r.capacity.get(c, 0) for c in slots}, imp_names=imp_names,
                           frees={c: sorted(v)[:max(0, r.capacity.get(c, 0) - slots[c])]
                                  for c, v in frees.get(ch.character_id, {}).items() if c in slots}))
    return out, skipped


def _multiplier(b: Builder | None, step: calc.Step, science: list[str]) -> float:
    levels = b.by_name if b else {"Industry": 5, "Advanced Industry": 5, "Reactions": 5,
                                   **{s: 5 for s in science}}
    m = calc.skill_multiplier(step.recipe.activity, levels, science)
    return m * (b.implants.get(step.recipe.activity, 1.0) if b else 1.0)


def ready_after(plan: calc.Plan, jobs_running: dict[int, list], recipes: dict, now) -> dict[int, list[float]]:
    """{product: [seconds from now, one per job in step.jobs order]} before each job can start,
    because a material it needs is still coming out of jobs you already installed (the plan
    counts those units as on hand). Parts arrive as each running job ends; a job can start once
    enough have arrived for it and for the jobs before it (each job rounded as the game does).
    Products that don't wait for anything are left out."""
    arrive: dict[int, list[tuple[float, int]]] = {}
    for m, n in plan.from_jobs.items():
        r = recipes.get(m)
        per = r.units_per_run if r else 1
        arrive[m] = sorted((max(0.0, (j.end_date - now).total_seconds()), (j.runs or 0) * per)
                           for j in jobs_running.get(m, ()) if j.end_date)
    if not arrive:
        return {}
    # What's there without waiting: everything the plan uses of it, less what comes from jobs.
    use = {m: sum(st.materials.get(m, 0) for st in plan.steps) for m in arrive}
    have = {m: max(0, use[m] - plan.from_jobs[m]) for m in arrive}
    taken = dict.fromkeys(arrive, 0)

    def when(m: int, upto: int) -> float:
        got, t = have[m], 0.0
        if got >= upto:
            return 0.0
        for t, units in arrive[m]:
            got += units
            if got >= upto:
                return t
        return t                                  # short even then: the last job is the best guess

    out: dict[int, list[float]] = {}
    for st in plan.steps:
        mats = [m for m in st.recipe.materials if m in arrive]
        if not mats:
            continue
        waits = []
        for runs in st.jobs:
            wait = 0.0
            for m in mats:
                taken[m] += calc.job_quantity(st.recipe.materials[m], runs, st.modifier)
                wait = max(wait, when(m, taken[m]))
            waits.append(wait)
        if any(waits):
            out[st.type_id] = waits
    return out


def plan_slots(db: Session, plan: calc.Plan, names: dict[int, str], left_out: set[int] = frozenset(),
               t2: set[int] = frozenset(), reserve: bool = True,
               prefer: dict[int, list[int]] | None = None,
               ready: dict[int, float] | None = None) -> SlotPlan:
    """prefer: {product: [character ids]} who already hold its materials; they get its jobs first.
    ready: {product: [seconds from now per job]} waits for jobs already running (ready_after)."""
    everyone, _ = builders(db, set(), False)
    bs = [b for b in everyone if b.character.character_id not in left_out]
    skipped = [b.character for b in everyone if b.character.character_id in left_out]
    for b in bs:
        # Keep the last slot free when the character has two or more, counting busy ones.
        b.reserve = {c: n - 1 for c, n in b.slots.items() if reserve and n >= 1 and b.capacity.get(c, n) >= 2}
    bs.sort(key=lambda b: (not b.home, b.character.name))
    reqs = requirements(db, {st.recipe.blueprint_type_id for st in plan.steps})
    skill_ids = {s for r in reqs.values() for s in r}
    skill_names = {t.type_id: t.name for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(skill_ids)))} if skill_ids else {}
    stages: list[dict] = []
    unassigned: list[dict] = []
    total = floor = 0.0
    # Every time below is seconds from now. A slot is free from the start, or from when the
    # job running in it ends; it stays taken until the last job planned into it ends.
    for b in bs:
        b.lanes = {c: [0.0] * n + [max(0.0, f) for f in b.frees.get(c, ())] for c, n in b.slots.items()}
    made_here = {st.type_id for st in plan.steps}
    done_at: dict[int, float] = {}            # item -> when the last job making it ends
    for depth in sorted({st.depth for st in plan.steps}, reverse=True):   # what feeds a job is planned before it
        steps = [st for st in plan.steps if st.depth == depth]
        jobs = []
        for st in steps:
            req = reqs.get((st.recipe.blueprint_type_id, st.recipe.activity), {})
            science = ([skill_names.get(s, "") for s in req if skill_names.get(s, "") not in BASE_SKILLS]
                       if st.type_id in t2 and st.recipe.activity == "manufacturing" else [])
            waits = (ready or {}).get(st.type_id) or []
            # A job starts when ITS OWN inputs are made, not when the whole level under it
            # is: a component that takes no reaction does not wait for the reactions.
            after = max((done_at.get(m, 0.0) for m in st.materials if m in made_here and m != st.type_id), default=0.0)
            for k, runs in enumerate(st.jobs):
                base = calc.job_time(st.recipe.time, runs, st.recipe.activity, st.te, st.facility, 1.0)
                jobs.append({"step": st, "runs": runs, "base": base, "req": req, "science": science,
                             "wait": waits[k] if k < len(waits) else 0.0, "after": after,
                             "name": names.get(st.type_id, f"Type {st.type_id}")})
        jobs.sort(key=lambda j: (max(j["wait"], j["after"]), -j["base"]))      # ready first, then longest first
        todo: dict[int, int] = {}             # item -> its jobs still to place on this level
        for j in jobs:
            todo[j["step"].type_id] = todo.get(j["step"].type_id, 0) + 1
        has: dict[tuple[int, int], int] = {}  # (character, item) -> its jobs placed there
        longest = 0.0
        first = last = None                   # this level's first start and last end
        for j in jobs:
            st = j["step"]
            cat = CATEGORY[st.recipe.activity]
            # Not before its parts are made here, or out of the jobs already running.
            nb = max(j["wait"], j["after"])
            best = None
            opts = []                     # (score, end, builder, lane, seconds, kept-free lane?)
            for b in bs:
                if not b.lanes.get(cat) or not b.can(j["req"]):
                    continue
                secs = j["base"] * _multiplier(b, st, j["science"])
                penalty = 0.0 if b.home else OUTSIDER_PENALTY * secs
                r = b.reserve.get(cat)
                normal = [k for k in range(len(b.lanes[cat])) if k != r]
                if normal:
                    i = min(normal, key=lambda k: (max(b.lanes[cat][k], nb), -b.lanes[cat][k]))
                    end = max(b.lanes[cat][i], nb) + secs
                    opts.append((end + penalty, end, b, i, secs, False))
                if r is not None:
                    end = max(b.lanes[cat][r], nb) + secs
                    opts.append((end + penalty, end, b, r, secs, True))
            usable = [o for o in opts if not o[5] or o[1] <= RESERVE_HOURS * 3600]
            if not any(not o[5] for o in opts):
                usable = opts             # only kept-free slots can run it: use them
            if usable:
                def room(b: Builder) -> int:      # of this item: what it has, and what it could still start then
                    free = sum(1 for k, t in enumerate(b.lanes[cat]) if k != b.reserve.get(cat) and t <= nb)
                    return has.get((b.character.character_id, st.type_id), 0) + min(free, todo[st.type_id])

                def key(o):                       # (to the minute: the same time is a tie)
                    return round(o[0] / 60), -room(o[2]), not o[2].has_implant, o[2].character.name
                holders = set((prefer or {}).get(st.type_id, ()))
                held = [o for o in usable if o[2].character.character_id in holders]
                score, end, b, i, secs, kept = min(held or usable, key=key)
                best = (end, b, i, secs)
                j["kept"] = kept
                who = (b.character.character_id, st.type_id)
                has[who] = has.get(who, 0) + 1
            todo[st.type_id] -= 1
            v_secs = j["base"] * _multiplier(None, st, j["science"])
            if best is None:
                capable = [b for b in bs if b.can(j["req"])]
                missing = sorted({f"{skill_names.get(s, s)} {lvl}" for s, lvl in j["req"].items()
                                  if not any(b.levels.get(s, 0) >= lvl for b in bs)})
                why = (f"needs {', '.join(missing)}" if missing else
                       "no free slots with the skills" if capable or not bs else "no builders")
                unassigned.append({"name": j["name"], "runs": j["runs"], "why": why,
                                   "activity": st.recipe.activity, "type_id": st.type_id})
                continue
            end, b, i, secs = best
            longest = max(longest, secs)
            start = end - secs
            b.lanes[cat][i] = end
            first = start if first is None else min(first, start)
            last = end if last is None else max(last, end)
            done_at[st.type_id] = max(done_at.get(st.type_id, 0.0), end)
            b.jobs.append({"name": j["name"], "type_id": st.type_id, "runs": j["runs"],
                           "seconds": secs, "stage": depth, "start": start, "wait": j["wait"],
                           "end": end, "activity": st.recipe.activity,
                           "faster": 1 - secs / v_secs if v_secs else 0, "kept": j.get("kept", False),
                           "stocked": b.character.character_id in set((prefer or {}).get(st.type_id, ()))})
        length = (last - first) if first is not None else 0.0
        acts = {st.recipe.activity for st in steps}
        label = ("Build list" if depth == 0 else
                 "Reactions" if acts == {"reaction"} else
                 "Components" if acts == {"manufacturing"} else "Components & reactions")
        stages.append({"depth": depth, "label": label, "seconds": length, "jobs": len(jobs),
                       "start": first or 0.0, "end": last or 0.0,       # levels overlap: each has its own span
                       "items": sorted({names.get(st.type_id, str(st.type_id)) for st in steps})})
        total = max(total, last or 0.0)
        floor += longest
    can_do = {st.type_id: [b.character.character_id for b in bs
                           if b.can(reqs.get((st.recipe.blueprint_type_id, st.recipe.activity), {}))
                           and (b.slots.get(CATEGORY[st.recipe.activity]) or b.frees.get(CATEGORY[st.recipe.activity]))]
              for st in plan.steps}
    # Skills only (slots don't count), across every tracked character, even one left out of this build.
    nobody = {st.type_id for st in plan.steps
              if not any(b.can(reqs.get((st.recipe.blueprint_type_id, st.recipe.activity), {}))
                         for b in everyone)} if everyone else set()
    return SlotPlan(bs, skipped, stages, unassigned, total, floor, skill_names, can_do, nobody,
                    [b for b in everyone if b.character.character_id in left_out])
