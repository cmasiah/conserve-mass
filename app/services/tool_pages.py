"""The three tools beside the Build page, each as the figures its page is drawn from:
Reactions (which reactions to run in your slots), Window (long jobs for a hub that opens
once a month) and Finder (what else is worth building). The page code renders what these
return."""


from sqlalchemy.orm import Session

from app.services import mfg, planner, sde
from app.services import planner_jobs as pj
from app.services import mfg_calc as calc
from app.services import mfg_supply as supply
from app.services.background import refresh_jita as _refresh_prices, spawn as _spawn

from app.services.build_page import (PRICE_MAX_AGE_H, draft_data as _draft, own_reaction_runs as _own_reaction_runs,  # noqa: F401 (tests reach some here)
                                     wave_rows as _waves)



def line_view(ctx, ln: dict, fuel: set[int]) -> dict:
    j = ln["job"]
    return {**ln, "name": j.name, "type_id": j.type_id, "runs": j.runs, "days": j.days, "mode": j.mode,
            "route": j.route, "kinds": j.kinds(fuel), "per_slot_day": j.per_slot_day(), "where": j.where,
            "takes": [[ctx.names.get(t, str(t)), f"{q * ln['n']:,.0f}", ""] for t, q in sorted(
                (j.chain_takes if j.mode == "chain" and j.chain_takes else j.takes).items(),
                key=lambda kv: -kv[1] * ctx.price.get(kv[0], 0))[:8]]}


def reactions(loop, db: Session) -> dict:
    st = sde.status(db)
    ps = pj.settings(db)
    s = mfg.settings(db)
    hubs = [h.name for h in mfg.hub_systems(db) if h.name not in (s.get("super_hubs") or [])]
    hub = ps.get("rx_hub") if ps.get("rx_hub") in hubs else s["reaction_hub"]
    ctx_page = {"tab": "reactions", "ps": ps, "s": s, "sde": st, "hub": hub, "hubs": hubs}
    if not st.get("blueprints"):
        return ctx_page
    if planner.observe(db):
        db.commit()                 # saved at once: the write lock is not held while the page is worked out
    products, ids = pj.reaction_ids(db)
    ctx = pj.context(db, ids)
    fuel = pj.fuel_ids(db, ids)
    jobs = pj.reaction_jobs(db, ctx, int(ps["rx_runs"]), hub, ps["rx_mode"])
    own = _own_reaction_runs(db, ctx.rec)
    first = []
    for t, runs in own.items():
        for r in calc.split_runs(runs, int(ps["rx_runs"])):
            j = pj.make_job(ctx, t, r, hub)
            if j is not None:
                first.append(pj.value(ctx, j, "buy"))
    budget = float(ps["rx_budget"] or 0)
    main = pj.fill(ctx, [j for j in jobs if j.route == ""], float(ps["rx_slots"]), budget, first=first)
    other_jobs = [j for j in pj.reaction_jobs(db, ctx, int(ps["rx_runs_other"]), hub, "buy")
                  if j.kinds(fuel) <= int(ps["rx_max_inputs"])]
    left = max(0.0, budget - main["spent"]) if budget else 0.0
    other = pj.fill(ctx, other_jobs, float(ps["rx_slots_other"]), left, sold=main["sold"]) \
        if ps["rx_slots_other"] and not (budget and left <= 0) else None
    rows = []
    for j in sorted(jobs, key=lambda j: -(j.per_slot_day() or -1e18)):
        rows.append({"job": j, "name": j.name, "type_id": j.type_id, "route": j.route, "kinds": j.kinds(fuel),
                     "cost": j.cost(), "each": j.each, "where": j.where, "profit": j.profit(), "margin": j.margin(),
                     "psd": j.per_slot_day(), "psd_buy": j.per_slot_day("buy"),
                     "psd_chain": j.per_slot_day("chain") if j.chain_isk is not None else None,
                     "mode": j.mode, "vol": j.vol_day, "cap": ctx.cap(j.type_id), "days": j.days,
                     "units": j.units, "unpriced": len(j.unpriced),
                     "limit": ctx.sell_limit(j.type_id, j.days)})
    # The same main slots in every other hub with a reaction structure set: is moving worth it?
    compare = []
    for h in hubs:
        fac = ctx.facility(h, ctx.rec[products[0]]) if products else None
        if fac is None or fac.structure == "NPC":
            continue
        p = main if h == hub else pj.fill(ctx, [j for j in pj.reaction_jobs(db, ctx, int(ps["rx_runs"]), h, ps["rx_mode"], False)],
                                          float(ps["rx_slots"]), budget)
        compare.append({"hub": h, "profit": p["profit"], "index": fac.cost_index, "here": h == hub,
                        "delta": p["profit"] - main["profit"]})
    ctx_page["compare"] = compare if len(compare) > 1 else []
    pools = [("Main slots", main, int(ps["rx_runs"]))] + ([("Hand-over slots", other, int(ps["rx_runs_other"]))] if other else [])
    ctx_page.update({
        "rows": rows, "pools": [{"label": l, "runs": r, "plan": p, "lines": [line_view(ctx, ln, fuel) for ln in p["lines"]],
                                 "jobs_text": "\n".join(f"{ln['job'].name}: {ln['n']} × {ln['job'].runs:,} runs"
                                                        for ln in p["lines"])}
                                for l, p, r in pools],
        "profit": main["profit"] + (other["profit"] if other else 0.0),
        "per_day": main["per_day"] + (other["per_day"] if other else 0.0),
        "spent": main["spent"] + (other["spent"] if other else 0.0),
        "used": main["slots_used"] + (other["slots_used"] if other else 0.0),
        "slots": float(ps["rx_slots"]) + float(ps["rx_slots_other"] or 0),
        "own_n": len(first), "names": ctx.names,
        # what your own builds need reacted: these jobs take the first slots, before anything made to sell
        "own_rows": sorted(({"type_id": t, "name": ctx.names.get(t, str(t)), "runs": r,
                             "jobs": len(calc.split_runs(r, int(ps["rx_runs"])))} for t, r in own.items()),
                           key=lambda x: -x["runs"])})
    from datetime import timedelta
    stale = supply.unpriced(db, ids, timedelta(hours=PRICE_MAX_AGE_H))
    want = pj.volumes_wanted(db, products)
    ctx_page["pricing"] = bool(stale)
    ctx_page["vol_wait"] = len(want)
    db.commit()
    _refresh_prices(loop, stale)
    if want:
        _spawn(loop, lambda: pj.ensure_volumes(want))
    return ctx_page


def cand_rows(ctx, jobs: list, extra=None) -> list[dict]:
    rows = []
    for j in sorted(jobs, key=lambda j: -(j.per_slot_day() or -1e18)):
        t = ctx.types.get(j.type_id)
        m3 = ((t.packaged_volume or t.volume or 0) if t else 0)
        sell = ctx.jsell.get(j.type_id) or 0
        ship = supply.ship_cost(ctx.export, m3, sell) if sell else 0.0
        made_day = j.units / j.days if j.days > 0 else 0.0
        r = {"job": j, "name": j.name, "type_id": j.type_id, "runs": j.runs, "units": j.units, "days": j.days,
             "cost": j.cost(), "cost_each": j.cost() / j.units if j.units else None, "each": j.each, "where": j.where,
             "profit": j.profit(), "profit_each": (j.profit() / j.units) if j.profit() is not None and j.units else None,
             "margin": j.margin(), "psd": j.per_slot_day(), "vol": j.vol_day, "cap": ctx.cap(j.type_id),
             "unpriced": len(j.unpriced), "m3": m3, "ship_pct": (ship / sell * 100) if sell else None,
             "bulky": bool(sell and ship / sell > 0.05), "made_day": made_day,
             "thin": j.vol_day is not None and made_day > j.vol_day * 0.10,
             "limit": ctx.sell_limit(j.type_id, j.days),
             "takes": [[ctx.names.get(m, str(m)), f"{q:,}", ""] for m, q in sorted(
                 j.takes.items(), key=lambda kv: -kv[1] * ctx.price.get(kv[0], 0))[:8]]}
        if extra:
            r.update(extra(j))
        rows.append(r)
    return rows


def window_hub(db: Session, s: dict, ps: dict) -> str:
    names = [h.name for h in mfg.hub_systems(db)]
    for want in (ps.get("win_hub"), *(s.get("planning_hubs") or []), "L-A5XP", s["build_hub"]):
        if want and want in names:
            return want
    return names[0] if names else s["build_hub"]


def window(loop, db: Session) -> dict:
    st = sde.status(db)
    ps = pj.settings(db)
    s = mfg.settings(db)
    hub = window_hub(db, s, ps)
    page = {"tab": "window", "ps": ps, "s": s, "sde": st, "hub": hub,
            "hubs": [h.name for h in mfg.hub_systems(db) if h.name not in (s.get("super_hubs") or [])]}
    if not st.get("blueprints"):
        return page
    page["groups"] = pj.product_groups(db)
    products = pj.group_products(db, list(ps["win_groups"]))
    ids = pj.touch(db, products)
    ctx = pj.context(db, ids)
    days, me, te = float(ps["win_days"]), int(ps["win_me"]), int(ps["win_te"])
    jobs = []
    for t in products:
        runs = pj.runs_in(ctx, ctx.rec[t], hub, te, days)
        j = pj.make_job(ctx, t, max(1, runs), hub, me, te)
        if j is not None and j.days <= days + 1e-6:
            jobs.append(pj.value(ctx, j, "buy"))
    plan = pj.fill(ctx, jobs, float(ps["win_slots"]), float(ps["win_budget"] or 0))
    page.update({"rows": cand_rows(ctx, jobs), "plan": plan,
                 "lines": [{**ln, "name": ln["job"].name, "type_id": ln["job"].type_id, "runs": ln["job"].runs,
                            "days": ln["job"].days, "per_slot_day": ln["job"].per_slot_day(),
                            "takes": [[ctx.names.get(m, str(m)), f"{q * ln['n']:,}", ""] for m, q in sorted(
                                ln["job"].takes.items(), key=lambda kv: -kv[1] * ctx.price.get(kv[0], 0))[:8]]}
                           for ln in plan["lines"]],
                 "fac": ctx.facility(hub, ctx.rec[products[0]]) if products else None})
    from datetime import timedelta
    stale = supply.unpriced(db, ids, timedelta(hours=PRICE_MAX_AGE_H))
    want = pj.volumes_wanted(db, products)
    page["pricing"], page["vol_wait"] = bool(stale), len(want)
    db.commit()
    _refresh_prices(loop, stale)
    if want:
        _spawn(loop, lambda: pj.ensure_volumes(want))
    return page


def finder(loop, db: Session) -> dict:
    st = sde.status(db)
    ps = pj.settings(db)
    s = mfg.settings(db)
    hub = s["build_hub"]
    chosen = pj.find_choice(ps.get("find_group"))
    page = {"tab": "finder", "ps": ps, "s": s, "sde": st, "hub": hub, "rows": [], "group": "|".join(chosen), "chosen": chosen,
            "total": 0, "max": pj.FIND_MAX}
    if not st.get("blueprints"):
        return page
    page["groups"] = pj.product_groups(db)
    group = page["group"]
    stale: set[int] = set()
    want: list[int] = []
    if group:
        products = pj.group_products(db, chosen)
        page["total"] = len(products)
        products = products[:pj.FIND_MAX]             # a whole category of modules is thousands of jobs to price
        ids = pj.touch(db, products)
        ctx = pj.context(db, ids)
        jobs = []
        for t in products:
            t2 = mfg.is_t2(ctx.types.get(t))
            me, te = (2, 4) if t2 else (int(ps["find_me"]), int(ps["find_te"]))
            runs = max(1, pj.runs_in(ctx, ctx.rec[t], hub, te, 1.0))
            j = pj.make_job(ctx, t, runs, hub, me, te)
            if j is not None:
                cap0 = ctx.cap(t)
                j = pj.value(ctx, j, "buy")
                if cap0 is None:                       # the finder asks what the market pays
                    net = ctx.jita_net(t)
                    j.each, j.where = (net, "Jita") if net else (j.each, j.where)
                jobs.append(j)
        page["rows"] = cand_rows(ctx, jobs, lambda j: {"t2": mfg.is_t2(ctx.types.get(j.type_id))})
        from datetime import timedelta
        stale = supply.unpriced(db, ids, timedelta(hours=PRICE_MAX_AGE_H))
        want = pj.volumes_wanted(db, products)
    page["pricing"], page["vol_wait"] = bool(stale), len(want)
    db.commit()
    _refresh_prices(loop, stale)
    if want:
        _spawn(loop, lambda: pj.ensure_volumes(want))
    return page
