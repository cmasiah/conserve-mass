"""Industry › Manufacturing: the plan views: the build tree, buy list, finals, build order, job sheet and scale check."""
from app.services import mfg
from app.services.industry import GOLD_SLOTS
from sqlalchemy.orm import Session


def _build_order(res: mfg.Result) -> list[list[dict]]:
    """Stages to start jobs in: stage 1 needs nothing made, each later stage needs
    something from an earlier one (so Safeguards come before what they go into)."""
    steps = {}
    for st in res.plan.steps:
        steps.setdefault(st.type_id, []).append(st)
    stage: dict[int, int] = {}

    def level(t: int, seen: frozenset = frozenset()) -> int:
        if t in stage:
            return stage[t]
        if t in seen:
            return 1
        kids = {m for st in steps[t] for m in st.materials if m in steps}
        stage[t] = 1 + max((level(k, seen | {t}) for k in kids), default=0)
        return stage[t]

    for t in steps:
        level(t)
    out: list[list[dict]] = [[] for _ in range(max(stage.values(), default=0))]
    for t, sts in steps.items():
        needs = sorted({m for st in sts for m in st.materials if m in steps}, key=lambda m: res.names.get(m, ""))
        out[stage[t] - 1].append({
            "type_id": t, "name": res.names.get(t, str(t)), "runs": sum(st.runs for st in sts),
            "jobs": sum(len(st.jobs) for st in sts), "where": sts[0].facility.name,
            "activity": sts[0].recipe.activity, "seconds": max(st.seconds for st in sts),
            "top": any(st.row is not None for st in sts), "needs": [res.names.get(m, str(m)) for m in needs]})
    for lst in out:
        lst.sort(key=lambda x: (x["activity"] != "reaction", x["name"]))
    return out


def _job_spans(sp) -> dict[int, dict]:
    """Per item, from the slot plan: when its first job starts and its last one ends (seconds
    from now), and how many of its jobs found a slot."""
    out: dict[int, dict] = {}
    for b in (sp.builders if sp else []):
        for j in b.jobs:
            e = out.setdefault(j["type_id"], {"start": j["start"], "end": j["end"], "jobs": 0})
            e["start"], e["end"], e["jobs"] = min(e["start"], j["start"]), max(e["end"], j["end"]), e["jobs"] + 1
    return out


def _timed(items: list[dict], spans: dict[int, dict]) -> tuple[list[dict], float]:
    """A wave's items and the wave itself, timed by the slot plan: an item takes from its
    first job starting to its last ending across everyone's slots, and the wave from the
    first of those to the last. An item the slot plan could not place in full keeps its jobs
    run one after another (what `seconds` held before: one slot for the item)."""
    out, lo, hi, rest = [], None, None, 0.0
    for it in items:
        sp = spans.get(it["type_id"])
        if sp and sp["jobs"] >= it["jobs"]:
            out.append({**it, "seconds": sp["end"] - sp["start"], "one_slot": it["seconds"]})
            lo = sp["start"] if lo is None else min(lo, sp["start"])
            hi = sp["end"] if hi is None else max(hi, sp["end"])
        else:
            out.append({**it, "one_slot": it["seconds"]})
            rest = max(rest, it["seconds"])
    return out, max((hi - lo) if lo is not None else 0.0, rest)


def _picks(data: dict, s: dict) -> dict[str, int]:
    """Who you chose for each item: the choices kept from earlier builds, then this build's."""
    return {**(s.get("builder_picks") or {}), **(data.get("assign") or {})}


def _prefer(res: mfg.Result, data: dict, s: dict | None = None) -> dict[int, list[int]]:
    """Who gets each item's jobs first: the characters holding its materials, then whoever
    you picked for it by hand (that wins)."""
    prefer = {t: [c["character_id"] for c in cs] for t, cs in (res.hangar_leads or {}).items()}
    for k, v in _picks(data, s or {}).items():
        prefer[int(k)] = [int(v)]
    return prefer


def _plan_view(res: mfg.Result, sp, order: list[list[dict]], hub_cmp: dict, rec: dict,
               assign: dict | None = None, groups: dict[int, str] | None = None) -> dict:
    """The plan: one row per item (build or buy), the build in waves, and a card per
    character who was given jobs."""
    wave_of = {it["type_id"]: n for n, items in enumerate(order, 1) for it in items}
    who: dict[int, dict[int, dict]] = {}
    for b in (sp.builders if sp else []):
        for j in b.jobs:
            e = who.setdefault(j["type_id"], {}).setdefault(
                b.character.character_id, {"id": b.character.character_id, "name": b.character.name, "home": b.home, "jobs": 0})
            e["jobs"] += 1
            e["stocked"] = e.get("stocked", False) or bool(j.get("stocked"))
    rows: dict[int, dict] = {}
    for st in res.plan.steps:
        r = rows.setdefault(st.type_id, {"type_id": st.type_id, "name": res.names.get(st.type_id, str(st.type_id)),
                                         "runs": 0, "njobs": 0, "seconds": 0.0, "top": False, "buy": False,
                                         "where": st.facility.name, "activity": st.recipe.activity, "qty": 0,
                                         "never": st.type_id in (res.never or set())})
        r["runs"] += st.runs
        r["njobs"] += len(st.jobs)
        r["qty"] += st.units_needed
        r["seconds"] = max(r["seconds"], st.seconds)
        r["top"] = r["top"] or st.row is not None
    why = {u["type_id"]: u["why"] for u in (sp.unassigned if sp else [])}
    leads = res.hangar_leads or {}
    for tid, r in rows.items():
        top = (leads.get(tid) or [None])[0]
        r.update(why=why.get(tid, ""), lead=({"name": top["name"], "hub": top["hub"], "cover": round(top["cover"] * 100),
                                              "auto": tid in (res.auto_in or set())} if top else None))
        picked = (assign or {}).get(str(tid))
        able = set(sp.can_do.get(tid, [])) if sp else set()
        r["picked"] = picked
        r["options"] = [{"id": b.character.character_id, "name": b.character.name, "home": b.home,
                         "on": b.character.character_id in {c["id"] for c in who.get(tid, {}).values()}}
                        for b in (sp.builders if sp else []) if b.character.character_id in able]
        r.update(wave=wave_of.get(tid, 0), chars=sorted(who.get(tid, {}).values(), key=lambda c: (not c["home"], c["name"])),
                 hub=hub_cmp.get(tid))
    for tid, qty in res.plan.buy.items():          # made items that are being bought instead
        if tid in rec and tid not in rows:
            rows[tid] = {"type_id": tid, "name": res.names.get(tid, str(tid)), "runs": 0, "njobs": 0, "seconds": 0.0,
                         "top": False, "buy": True, "where": "", "activity": "manufacturing", "qty": qty, "wave": 99,
                         "chars": [], "hub": None, "never": tid in (res.never or set())}
    waves = []
    spans = _job_spans(sp)
    for n, items in enumerate(order, 1):
        items, seconds = _timed(items, spans)
        waves.append({"n": n, "seconds": seconds,
                      "jobs": sum(it["jobs"] for it in items),
                      "items": [{**it, "chars": rows[it["type_id"]]["chars"]} for it in items]})
    cards = []
    for b in (sp.builders if sp else []):
        if not b.jobs:
            continue
        dots = []
        for cat, label in (("manufacturing", "Manufacturing"), ("reactions", "Reactions")):
            cap = b.capacity.get(cat, 0) or b.slots.get(cat, 0)
            if not cap:
                continue
            act = "manufacturing" if cat == "manufacturing" else "reaction"
            mine = [j for j in b.jobs if j["activity"] == act]
            planned = min(len(mine), b.slots.get(cat, 0))
            busy = min(b.busy.get(cat, 0), cap)
            kept = 1 if (cat in b.reserve and not any(j.get("kept") for j in mine)) else 0
            kinds = (["busy"] * busy + ["used"] * planned)[:cap]
            kinds += ["kept"] * min(kept, cap - len(kinds))
            kinds += ["free"] * (cap - len(kinds))
            dots.append({"label": label, "kinds": kinds, "planned": len(mine), "short": 0 < cap < GOLD_SLOTS})
        cards.append({"id": b.character.character_id, "name": b.character.name, "home": b.home, "jobs": len(b.jobs),
                      "busy_until": max(j["end"] for j in b.jobs), "dots": dots, "implants": b.relevant_implants()})
    total = sp.total_seconds if sp else sum(w["seconds"] for w in waves)
    # Items by their game group. Order never depends on build-or-buy (a row you switch stays
    # where it is): groups A-Z, items A-Z inside them.
    by_group: dict[str, list[dict]] = {}
    for r in rows.values():
        r["group"] = (groups or {}).get(r["type_id"]) or "Other"
        by_group.setdefault(r["group"], []).append(r)
    grouped = []
    for name in sorted(by_group, key=str.lower):
        items = sorted(by_group[name], key=lambda r: r["name"].lower())
        built = [r for r in items if not r["buy"]]
        # Who could take the whole group: each character with the items they can build.
        who_can: dict[int, dict] = {}
        for r in built:
            for o in r.get("options", []):
                e = who_can.setdefault(o["id"], {"id": o["id"], "name": o["name"], "home": o["home"], "ids": []})
                e["ids"].append(r["type_id"])
        grouped.append({"name": name, "rows": items, "n": len(items), "n_buy": len(items) - len(built),
                        "runs": sum(r["runs"] for r in built), "njobs": sum(r["njobs"] for r in built),
                        "ids": [r["type_id"] for r in built],
                        "who": sorted(who_can.values(), key=lambda e: (not e["home"], e["name"]))})
    return {"rows": sorted(rows.values(), key=lambda r: (r["wave"], r["name"])), "groups": grouped,
            "waves": waves, "cards": cards,
            "total": total, "unused": (len(sp.builders) - len(cards)) if sp else 0}


def _job_sheet(res: mfg.Result, sp) -> dict:
    """The manual: for each character, every job to install in the order to start it:
    item, runs, where, how long, and when it can start (after earlier waves finish)."""
    where: dict[int, str] = {}
    njobs: dict[int, int] = {}
    for st in res.plan.steps:
        where[st.type_id] = st.facility.name
        njobs[st.type_id] = njobs.get(st.type_id, 0) + len(st.jobs)
    seen: dict[int, int] = {}
    people = []
    for b in (sp.builders if sp else []):
        if not b.jobs:
            continue
        lines = []
        for j in sorted(b.jobs, key=lambda j: (j["start"], j["name"])):
            seen[j["type_id"]] = seen.get(j["type_id"], 0) + 1
            lines.append({"type_id": j["type_id"], "name": j["name"], "runs": j["runs"],
                          "activity": j["activity"], "where": where.get(j["type_id"], ""),
                          "seconds": j["seconds"], "start": j["start"], "end": j["end"],
                          "nth": seen[j["type_id"]], "of": njobs.get(j["type_id"], 1)})
        people.append({"id": b.character.character_id, "name": b.character.name, "home": b.home,
                       "jobs": lines, "runs": sum(l["runs"] for l in lines)})
    for pe in people:
        text = [pe["name"]]
        for n, l in enumerate(pe["jobs"], 1):
            part = f" (job {l['nth']} of {l['of']})" if l["of"] > 1 else ""
            text.append(f"{n}. {'React' if l['activity'] == 'reaction' else 'Build'} {l['name']}: {l['runs']:,} run"
                        f"{'s' if l['runs'] != 1 else ''}{part} at {l['where']}")
        pe["text"] = "\n".join(text)
    # Items waiting on parts still in production: how many can start first, and when all can.
    waits: dict[int, list[float]] = {}
    names: dict[int, str] = {}
    for b in (sp.builders if sp else []):
        for j in b.jobs:
            if j.get("wait", 0) > 0:
                waits.setdefault(j["type_id"], []).append(j["wait"])
                names[j["type_id"]] = j["name"]
    runs_of: dict[int, int] = {}
    for b in (sp.builders if sp else []):
        for j in b.jobs:
            runs_of[j["type_id"]] = runs_of.get(j["type_id"], 0) + int(j.get("runs") or 0)
    waiting = []
    for t, ws in waits.items():
        of = njobs.get(t, len(ws))
        ws = sorted(ws) + [0.0] * (of - len(ws))           # jobs with nothing to wait for
        ws.sort()
        first = ws[0]
        waiting.append({"type_id": t, "name": names[t], "of": of, "first": first, "runs": runs_of.get(t, 0),
                        "first_n": sum(1 for w in ws if w <= first + 60), "all": ws[-1]})
    waiting.sort(key=lambda w: w["name"])
    return {"people": people, "count": sum(len(pe["jobs"]) for pe in people), "text": "\n\n".join(pe["text"] for pe in people),
            "unassigned": list(sp.unassigned) if sp else [], "waiting": waiting}


COMMON_BUY_SWITCHES = 3        # switched to buy by hand this often = "you usually buy this"


def _buy_list(db: Session, res: mfg.Result, data: dict, sp, s: dict) -> list[dict]:
    """The Buy list: made parts in the build that no character can build, plus the ones you
    keep switching to buy by hand. [{type_id, name, buy, why}] by name."""
    buy = set(data["buy"])
    rec = mfg.recipes(db)
    tops = {st.type_id for st in res.plan.steps if st.row is not None}
    ids = ({st.type_id for st in res.before.steps} | (buy & set(res.all_ids))) - tops
    counts = s.get("buy_counts") or {}
    nobody = sp.nobody if sp is not None else set()
    out = []
    for t in ids:
        if t not in rec:
            continue
        if t in nobody:
            why = "No character can build it"
        elif int(counts.get(str(t)) or 0) >= COMMON_BUY_SWITCHES:
            why = f"You usually buy it (switched {int(counts[str(t)])}×)"
        else:
            continue
        out.append({"type_id": t, "name": res.names.get(t, str(t)), "buy": t in buy, "why": why})
    return sorted(out, key=lambda x: (x["why"][:2] != "No", x["name"]))


def _count_buys(db: Session, ids) -> None:
    """Remember that these items were switched to buy by hand."""
    counts = dict(mfg.settings(db).get("buy_counts") or {})
    for t in ids:
        counts[str(t)] = int(counts.get(str(t)) or 0) + 1
    mfg.save_settings(db, {"buy_counts": counts})


def scale_check(db: Session, data: dict) -> dict:
    """Cost the build as entered and with every quantity doubled, item by item: where does
    two cost less than twice one? Bought materials at their price, made items by their job
    fees, plus spares (made but not used, which count for nothing)."""
    import copy
    one = mfg.compute(db, data, compare_split=False)
    d2 = copy.deepcopy(data)
    for r in d2["rows"]:
        r["units"] = r["units"] * 2
    two = mfg.compute(db, d2, compare_split=False)

    def costs(res: mfg.Result) -> dict[int, float]:
        out: dict[int, float] = {}
        for t, n in res.before.buy.items():
            out[t] = out.get(t, 0) + n * res.price.get(t, 0)
        for st in res.before.steps:
            if st.fee:
                out[st.type_id] = out.get(st.type_id, 0) + st.fee.total
        return out
    c1, c2 = costs(one), costs(two)
    spare1 = {st.type_id: st.excess for st in one.before.steps if st.row is None and st.excess}
    rows = []
    for t in set(c1) | set(c2):
        saved = 2 * c1.get(t, 0) - c2.get(t, 0)
        if abs(saved) < 1:
            continue
        why = ("made in whole runs: one build leaves " + f"{spare1[t]:,}" + " spare") if t in spare1 else \
              ("price changes with the amount bought" if abs(one.price.get(t, 0) - two.price.get(t, 0)) > 1e-6
               else "rounding per job")
        rows.append({"type_id": t, "name": one.names.get(t, str(t)), "one": c1.get(t, 0), "two": c2.get(t, 0),
                     "saved": saved, "why": why})
    rows.sort(key=lambda r: -r["saved"])
    total = 2 * one.total_before - two.total_before
    return {"rows": rows[:25], "more": max(0, len(rows) - 25), "total": total,
            "one": one.total_before, "two": two.total_before,
            "profit1": one.profit, "profit2": two.profit}
