"""The pieces the Build page is drawn from, worked out from a costed build (mfg.Result): the
build order and its job sheet, the tree view, the shopping list, the price list, the scale
check, and the small rules about a build list (same list, typed amounts, never-build names).
Nothing here knows about a request or a page."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import MfgProject
from app.services import mfg, owner, sde
from app.services import mfg_supply as supply
from app.services.industry import GOLD_SLOTS


# What a new build starts without; everything else (stock choice, hubs, hauling,
# capital ME/TE...) carries over.
BUILD_KEYS = ("rows", "buy", "overrides", "project_id", "price_skip", "slot_off",
              "tasks", "assign", "no_haul", "make_total", "buy_qty", "began", "build_id", "spare_sell")


def build_order(res: mfg.Result) -> list[list[dict]]:
    """Stages to start jobs in: stage 1 can start now, each later stage needs something
    from an earlier one (so Safeguards come before what they go into). An item whose made
    inputs are already in stock waits for nothing: when some of an input is in stock and
    more is being made for the rest of the build, the stock goes to the items it covers in
    full, the smallest first, and those start in stage 1. An input that is still in a running
    job is not there yet either: what takes it is never in stage 1 beside things that can
    start, and says what it waits for ("waits")."""
    steps = {}
    for st in res.plan.steps:
        steps.setdefault(st.type_id, []).append(st)
    stage: dict[int, int] = {}
    running = {m: n for m, n in (res.plan.from_jobs or {}).items() if n > 0}
    # what each item takes of things this build also makes or has in a job, and the stock there is of those
    takes = {t: {} for t in steps}
    for t, sts in steps.items():
        for st in sts:
            for m, q in st.materials.items():
                if m in steps or running.get(m):
                    takes[t][m] = takes[t].get(m, 0) + q
    left = {m: n for m, n in (res.plan.from_stock or {}).items() if n > 0 and (m in steps or running.get(m))}
    covered: dict[int, set[int]] = {t: set() for t in steps}       # the made inputs an item has in stock
    for t in sorted((t for t in steps if takes[t]), key=lambda t: (sum(takes[t].values()), res.names.get(t, ""))):
        if all(left.get(m, 0) >= q for m, q in takes[t].items()):
            for m, q in takes[t].items():
                left[m] -= q
            covered[t] = set(takes[t])

    def level(t: int, seen: frozenset = frozenset()) -> int:
        if t in stage:
            return stage[t]
        if t in seen:
            return 1
        kids = set(takes[t]) - covered[t]
        stage[t] = 1 + max((level(k, seen | {t}) if k in steps else 1 for k in kids), default=0)
        return stage[t]

    for t in steps:
        level(t)
    out: list[list[dict]] = [[] for _ in range(max(stage.values(), default=0))]
    for t, sts in steps.items():
        needs = sorted(set(takes[t]) - covered[t], key=lambda m: res.names.get(m, ""))
        out[stage[t] - 1].append({
            "type_id": t, "name": res.names.get(t, str(t)), "runs": sum(st.runs for st in sts),
            "jobs": sum(len(st.jobs) for st in sts), "where": sts[0].facility.name,
            "activity": sts[0].recipe.activity, "seconds": max(st.seconds for st in sts),
            "waits": [(res.names.get(m, str(m)), running[m]) for m in needs if running.get(m)],
            "top": any(st.row is not None for st in sts), "needs": [res.names.get(m, str(m)) for m in needs]})
    for lst in out:
        lst.sort(key=lambda x: (x["activity"] != "reaction", x["name"]))
    return [lst for lst in out if lst]


def job_spans(sp) -> dict[int, dict]:
    """Per item, from the slot plan: when its first job starts and its last one ends (seconds
    from now), and how many of its jobs found a slot."""
    out: dict[int, dict] = {}
    for b in (sp.builders if sp else []):
        for j in b.jobs:
            e = out.setdefault(j["type_id"], {"start": j["start"], "end": j["end"], "jobs": 0})
            e["start"], e["end"], e["jobs"] = min(e["start"], j["start"]), max(e["end"], j["end"]), e["jobs"] + 1
    return out


def timed(items: list[dict], spans: dict[int, dict]) -> tuple[list[dict], float]:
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


def picks(data: dict, s: dict) -> dict[str, int]:
    """Who you chose for each item: the choices kept from earlier builds, then this build's."""
    return {**(s.get("builder_picks") or {}), **(data.get("assign") or {})}


def prefer(res: mfg.Result, data: dict, s: dict | None = None) -> dict[int, list[int]]:
    """Who gets each item's jobs first: the characters holding its materials, then whoever
    you picked for it by hand (that wins)."""
    prefer = {t: [c["character_id"] for c in cs] for t, cs in (res.hangar_leads or {}).items()}
    for k, v in picks(data, s or {}).items():
        prefer[int(k)] = [int(v)]
    return prefer


def plan_view(res: mfg.Result, sp, order: list[list[dict]], hub_cmp: dict, rec: dict,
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
    spans = job_spans(sp)
    for n, items in enumerate(order, 1):
        items, seconds = timed(items, spans)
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
                      "busy_now": [[label, len(b.frees[cat]), max(b.frees[cat])] for cat, label in (("manufacturing", "Building now"), ("reactions", "Reacting now")) if b.frees.get(cat)],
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


def job_sheet(res: mfg.Result, sp) -> dict:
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


def price_list(db: Session, s: dict) -> dict:
    """The Prices tab: every price the current build uses and where it came from, and
    every price set by hand."""
    from app.models import MarketPrice
    data = mfg.project_data(mfg.draft(db))
    out: dict = {"used": [], "selling": [], "hand": []}
    st = sde.status(db)
    if data["rows"] and st.get("blueprints"):
        res = mfg.compute(db, data, compare_split=False)
        rec = mfg.recipes(db)
        none = set(res.unpriced_mats or [])           # no price at all: listed, so it can be seen and given one
        ids = {t for t in set(res.before.need) | set(res.plan.buy) | set(data["buy"]) if t in res.price} | none
        mk = {m.type_id: m for m in db.scalars(select(MarketPrice).where(MarketPrice.type_id.in_(ids)))} if ids else {}
        labels = dict(supply.CATEGORIES)
        for t in ids:
            d = res.price_detail.get(t) or {}
            m = mk.get(t)
            out["used"].append({"type_id": t, "name": res.names.get(t, str(t)), "made": t in rec,
                                "category": labels.get(d.get("category"), "Everything else"),
                                "short": "No price" if t in none else d.get("short", ""),
                                "source": ("No Jita price, no CCP average and no fixed price: counted as 0"
                                           if t in none else d.get("source", "")),
                                "none": t in none,
                                # no market price was found: CCP's average, or nothing, stands in
                                "fallback": "no " in (d.get("source") or "") or "CCP" in (d.get("source") or ""),
                                "base": d.get("base"), "ship": d.get("ship") or 0, "price": res.price.get(t) or 0.0,
                                "jbv": m.jita_buy if m else None, "jsv": m.jita_sell if m else None,
                                "updated": m.updated_at if m else None,
                                "qty": max(res.before.need.get(t, 0), res.plan.buy.get(t, 0))})
        out["used"].sort(key=lambda r: (r["category"], r["name"]))
        out["selling"] = [{"type_id": t, "name": res.names.get(t, str(t)), **v} for t, v in res.sell.items()]
    for kind in ("sell", "bpc"):
        notes = supply.latest_notes(db, kind)
        names = mfg.names(db, set(notes))
        hist = supply.histories(db, kind, {t for t, n in notes.items() if n.value > 0}, 6)
        for t, n in notes.items():
            if n.value > 0:
                out["hand"].append({"kind": kind, "type_id": t, "name": names.get(t, str(t)), "note": n,
                                    "history": hist[t]})
    out["hand"].sort(key=lambda r: (r["kind"], r["name"]))
    return out

def shop_sections(res: mfg.Result, buffered: dict[int, int], cat_of: dict[int, str | None]) -> list[dict]:
    """The shopping list split by material category (Minerals, Datacores, ...), each
    section its own 'Name Quantity' block for multibuy / Janice. What is bought in the
    home (Fountain) market comes first as its own section, since it is bought somewhere
    else: all of an item it covers (as far as it is listed), or the cheaper part of one."""
    order = {k: i for i, (k, _l) in enumerate(supply.CATEGORIES)}
    labels = dict(supply.CATEGORIES)
    groups: dict[str, list[int]] = {}
    there: dict[int, int] = {}                           # units bought in the home market
    for t, n in res.plan.buy.items():
        if n <= 0:
            continue
        d = res.price_detail.get(t) or {}
        sp = d.get("split")
        if sp:
            listed = (d.get("fountain") or {}).get("listed", sp["units"])
            there[t] = min(buffered[t], listed) if not sp["rest"] else min(sp["units"], buffered[t])
        if buffered[t] - there.get(t, 0) > 0:
            groups.setdefault(cat_of.get(t) or "other", []).append(t)
    out = []
    if there:
        ids = sorted(there, key=lambda t: res.names.get(t, ""))
        out.append({"key": "fountain", "label": "Fountain market", "n": len(ids),
                    "isk": sum(there[t] * res.price_detail[t]["split"]["avg"] for t in ids),
                    "text": "\n".join(f"{res.names.get(t, t)} {there[t]}" for t in ids)})
    for cat in sorted(groups, key=lambda c: order.get(c, 99)):
        ids = sorted(groups[cat], key=lambda t: res.names.get(t, ""))
        rest = {t: buffered[t] - there.get(t, 0) for t in ids}
        out.append({"key": cat, "label": labels.get(cat, "Everything else"), "n": len(ids),
                    "isk": sum(rest[t] * (res.price_detail.get(t, {}).get("split", {}).get("rest_price") or res.price.get(t, 0)) for t in ids),
                    "text": "\n".join(f"{res.names.get(t, t)} {rest[t]}" for t in ids)})
    return out


def price_ctx(db: Session, data: dict) -> dict:
    """What the price settings (Settings tab and the Build page drawer) need."""
    rec = mfg.recipes(db)
    bought = {t for t in mfg.tree_types(rec, data["rows"]) if t not in rec or t in set(data["buy"])}
    counts: dict[str, int] = {}
    for c in supply.categories_for(db, bought).values():
        counts[c] = counts.get(c, 0) + 1
    s = mfg.settings(db)
    srcs = s.get("item_sources") or {}
    src_names = mfg.names(db, {int(k) for k in srcs if str(k).isdigit()})
    return {"categories": supply.CATEGORIES, "source_choices": supply.SOURCE_CHOICES,
            "cat_defaults": supply.CATEGORY_DEFAULTS, "cat_counts": counts, "max_markets": supply.MAX_MARKETS,
            "never_lines": "\n".join(rule_label(db, e) for e in s.get("never_build") or []),
            "never_hits": never_matches(db, s.get("never_build") or []),
            "fixed_lines": "\n".join(f"{rule_label(db, e)} {isk_text(v)}" for e, v in (s.get("fixed_buy") or {}).items()),
            "item_src_rows": sorted(((int(k), src_names.get(int(k), k), v) for k, v in srcs.items() if str(k).isdigit()),
                                    key=lambda x: str(x[1]))}


def isk_text(v: float) -> str:
    for div, suf in ((1e9, "b"), (1e6, "m"), (1e3, "k")):
        if v >= div:
            return f"{v / div:g}{suf}"
    return f"{v:g}"


def same_build(a: dict, b: dict) -> bool:
    """Whether two builds hold the same thing: the list and every choice made on it
    (mfg.same_list)."""
    return mfg.same_list(a, b)


def keep_unsaved(db: Session, draft: MfgProject) -> str | None:
    """Before the list is replaced or emptied: when it holds something no saved project has
    (never saved, or changed since), save it as a project of its own, so opening another
    project or starting a new build cannot lose work. Returns the kept project's name. The
    list of a committed build goes back to that build instead (with any changes waiting for
    Update), so nothing is kept beside it."""
    from app.db import utcnow
    data = mfg.project_data(draft)
    if not data.get("rows"):
        return None
    from app.services import planner
    if planner.stash(db, data):               # a committed build keeps its own list: nothing to save beside it
        return None
    src = own_project(db, data.get("project_id"))
    if src is not None and src.is_draft:
        src = None
    if src is not None and same_build(data, mfg.project_data(src)):
        return None
    now = utcnow()
    name = f"{src.name if src is not None else 'Unsaved list'} (kept {now:%d %b %H:%M})"[:120]
    db.add(MfgProject(name=name, owner_id=owner.current(), data=draft.data, created_at=now, updated_at=now))
    db.flush()
    return name


def typed_amounts(data: dict, buffered: dict[int, int]) -> dict[int, int]:
    """The shopping list's amounts, with the ones typed by hand on the Buy step put over
    the worked-out ones (extra % and rounding). Only items still on the list count."""
    out = dict(buffered)
    for t, q in (data.get("buy_qty") or {}).items():
        if str(t).isdigit() and int(t) in out and int(q) > 0:
            out[int(t)] = int(q)
    return out


def resolve_rule(db: Session, name: str) -> str | None:
    """An item or group name (any case) -> a rule entry: the group name, or "t<type id>"."""
    from app.models import SdeGroup, SdeType
    n = " ".join(name.split())
    if not n:
        return None
    tries = [n.lower()] + ([n.lower()[:-1]] if len(n) > 3 and n.lower().endswith("s") else [])
    for low in tries:                       # "Fuel Blocks" finds the "Fuel Block" group
        g = db.scalar(select(SdeGroup.name).where(func.lower(SdeGroup.name) == low))
        if g:
            return g
        t = db.scalar(select(SdeType.type_id).where(func.lower(SdeType.name) == low))
        if t:
            return f"t{t}"
    return None


def never_matches(db: Session, entries) -> list[dict]:
    """Per Never-build entry: its label and how many buildable items it covers."""
    hits = supply.rule_matches(list(entries or []), mfg.recipe_labels(db))
    for h in hits:
        h["label"] = rule_label(db, h["entry"])
    return hits


def rule_label(db: Session, entry: str) -> str:
    if entry.startswith("t") and entry[1:].isdigit():
        return mfg.names(db, {int(entry[1:])}).get(int(entry[1:]), entry)
    return entry


def own_project(db: Session, pid) -> MfgProject | None:
    """A saved project, only if it's yours."""
    p = db.get(MfgProject, int(pid)) if pid else None
    return p if p is not None and p.owner_id == owner.current() else None


def set_source(db: Session, data: dict, type_id: int, src: str) -> None:
    """Price one item a set way (JBV, market depth, depth + shipping) in one go, where the
    per-item button steps through them. A made item is switched to buy; the price choice is
    kept for the item (every build), build-or-buy is this build's."""
    s = mfg.settings(db)
    srcs = dict(s.get("item_sources") or {})
    if src == "auto":                   # back to its category's price, and Fountain when that is cheaper
        srcs.pop(str(type_id), None)
        mfg.save_settings(db, {"item_sources": srcs})
        return
    srcs[str(type_id)] = src
    if type_id in mfg.recipes(db):
        group = supply.groups_for(db, {type_id}).get(type_id, "")
        never = supply.rule_hit(s.get("never_build") or [], type_id, group,
                                mfg.names(db, {type_id}).get(type_id, ""))
        buy = set(data["buy"])
        if not never and type_id not in buy:
            buy.add(type_id)
            data["buy"] = sorted(buy)
    mfg.save_settings(db, {"item_sources": srcs})


def cycle_source(db: Session, data: dict, type_id: int, price_only: bool = False) -> None:
    """The per-item button on the production tree: Build → Buy at JBV → Buy by market
    depth → Buy by depth + shipping → Build. Raw materials cycle the three buy prices.
    The price choice is kept for the item (every build); build-or-buy is this build's."""
    s = mfg.settings(db)
    srcs = dict(s.get("item_sources") or {})
    made = type_id in mfg.recipes(db)
    group = supply.groups_for(db, {type_id}).get(type_id, "")
    never = supply.rule_hit(s.get("never_build") or [], type_id, group,
                            mfg.names(db, {type_id}).get(type_id, ""))
    buy = set(data["buy"])
    cat = supply.categories_for(db, {type_id}).get(type_id)
    cur = srcs.get(str(type_id)) or supply.source_for(s, cat)[0] + ("+ship" if supply.source_for(s, cat)[1] else "")
    states = ([] if (not made or never or price_only) else [None]) + list(supply.ITEM_CYCLE)
    if made and not never and type_id not in buy and not price_only:
        i = 0
    else:
        i = states.index(cur) if cur in states else (len(states) - 1)
    nxt = states[(i + 1) % len(states)]
    if nxt is None:
        buy.discard(type_id)
    else:
        srcs[str(type_id)] = nxt
        if made and not never:
            buy.add(type_id)
    data["buy"] = sorted(buy)
    mfg.save_settings(db, {"item_sources": srcs})
