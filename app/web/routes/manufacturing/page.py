"""Industry › Manufacturing: the Manufacturing page itself, and its small read-only helpers."""
from app.db import get_db
from app.db import utcnow
from app.models import MfgProject
from app.services import mfg
from app.services import mfg_calc as calc
from app.services import mfg_explain
from app.services import mfg_handover
from app.services import mfg_supply as supply
from app.services import mfg_window
from app.services import owner
from app.services import sde
from app.web.templating import render
from fastapi import Depends
from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
import asyncio
import json
from time import perf_counter
from fastapi import APIRouter
from app.web.routes.manufacturing._common import PRICE_MAX_AGE, _fetch_once, _refresh_prices, fetch_home_orders, fetching
from app.web.routes.manufacturing.money import _money, _money_market, _money_production, _price_ctx, _price_list, _shop_sections, _small_jobs
from app.web.routes.manufacturing.plan import _build_order, _buy_list, _buy_rows, _finals, _job_sheet, _picks, _plan_view, _prefer, _tree, scale_check

router = APIRouter()


class _Laps:
    """Where the time of drawing the page went, as a Server-Timing header (the browser's
    network panel shows it per step), so a slow page says which step was slow."""

    def __init__(self) -> None:
        self.t = perf_counter()
        self.laps: list[tuple[str, float]] = []

    def __call__(self, name: str) -> None:
        now = perf_counter()
        self.laps.append((name, (now - self.t) * 1000))
        self.t = now

    def onto(self, response):
        response.headers["Server-Timing"] = ", ".join(f"{n};dur={ms:.1f}" for n, ms in self.laps)
        return response


INDEX_ACTS = ("manufacturing", "reaction", "researching_material_efficiency",
              "researching_time_efficiency", "copying", "invention")


def _ring(age_s: float | None, period_s: float) -> dict | None:
    """A freshness ring: how far through its refresh period the data is."""
    if age_s is None:
        return None
    frac = max(0.0, age_s / period_s)
    # gold: 0 until 55 min into the hour, then shifts to 1 by the hour
    gold = min(1.0, max(0.0, (frac - 55 / 60) / (5 / 60)))
    return {"age": age_s, "pct": min(frac, 1.0) * 100, "gold": gold,
            "state": "ok" if frac <= 1.1 else "warn" if frac <= 3 else "bad"}


def _freshness(db: Session, public: dict, now) -> dict:
    from datetime import datetime
    out = {}
    at = public.get("at")
    if at:
        try:
            t = datetime.fromisoformat(at)
            out["esi"] = _ring((now - (t if t.tzinfo else t.replace(tzinfo=now.tzinfo))).total_seconds(), 3600)
        except ValueError:
            pass
    lo, hi = supply.assets_synced(db)
    if hi is not None:
        hi = hi if hi.tzinfo else hi.replace(tzinfo=now.tzinfo)
        out["stock"] = _ring((now - hi).total_seconds(), 3600)
        if lo is not None:
            lo = lo if lo.tzinfo else lo.replace(tzinfo=now.tzinfo)
            out["stock"]["oldest"] = (now - lo).total_seconds()
    return out

@router.get("")
async def page(request: Request, tab: str = "build", db: Session = Depends(get_db)):
    # All the database work and the rendering run in a worker thread so the page never
    # stalls the event loop (other requests and background jobs keep moving).
    loop = asyncio.get_running_loop()
    return await run_in_threadpool(_page, loop, request, tab, db)


def _page(loop: asyncio.AbstractEventLoop, request: Request, tab: str, db: Session):
    tab = tab if tab in ("build", "settings", "prices") else "build"
    lap = _Laps()
    s = mfg.settings(db)
    st = sde.status(db)
    ctx = {"tab": tab, "s": s, "sde": st, "public": mfg.public_status(db), "now": utcnow(),
           "calc": calc, "families": mfg.MFG_FAMILIES, "rfamilies": mfg.REACTION_FAMILIES}
    hubs = mfg.hub_systems(db)
    ctx["hubs"] = hubs
    ctx["hub_index"] = {h.system_id: {a: mfg.cost_index(db, h.system_id, a)[0] for a in INDEX_ACTS}
                        for h in hubs}
    ctx["fresh"] = _freshness(db, ctx["public"], ctx["now"])
    if tab == "settings":
        ctx.update(_price_ctx(db, mfg.project_data(mfg.draft(db))))
        ctx["home_market_name"] = supply.home_market(db, s)[1]
        ctx["buy_sources"] = supply.BUY_SOURCES
        db.commit()
        ctx["hub_rows"] = [{"system": h, "structures": mfg.structures(db, h.system_id),
                            "candidates": mfg.candidates(db, h.system_id),
                            "index": {a: mfg.cost_index(db, h.system_id, a)
                                      for a in ("manufacturing", "reaction")}}
                           for h in hubs]
        ctx["kinds"] = {r.structure_id: mfg.structure_kind(db, r) for h in ctx["hub_rows"]
                        for r in h["structures"]}
        ctx["structure_families"] = {r.structure_id: mfg.families(r) for h in ctx["hub_rows"]
                                     for r in h["structures"]}
        lap("data")
        out = render(request, "manufacturing.html", **ctx)
        lap("render")
        return lap.onto(out)
    if tab == "prices":
        ctx.update(_price_list(db, s))
        db.commit()
        lap("data")
        out = render(request, "manufacturing.html", **ctx)
        lap("render")
        return lap.onto(out)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    ctx["data"] = data
    ctx["projects"] = list(db.scalars(select(MfgProject).where(MfgProject.is_draft.is_(False), MfgProject.owner_id == owner.current())
                                      .order_by(MfgProject.updated_at.desc())))
    ctx["stockpiles"] = supply.stockpiles(db)
    ctx["stock_choice"] = supply.stock_choice(data)
    from app.models import MfgTask
    if supply.close_arrived_tasks(db):
        db.flush()
    stale: set[int] = set()
    deep: set[int] = set()
    lap("start")
    if data["rows"] and st.get("blueprints"):
        res = mfg.compute(db, data)
        ctx["res"] = res
        lap("compute")
        ctx["row_names"] = mfg.names(db, {r["type_id"] for r in data["rows"]})
        ctx["tree"] = _tree(db, res, data)
        ctx["chain_blocks"] = []
        ctx["finals"] = _finals(res, data, ctx["row_names"], mfg.recipes(db), ctx["tree"], s, ctx["chain_blocks"])
        ctx["build_order"] = _build_order(res)
        lap("tree")
        ctx.update(_price_ctx(db, data))
        ctx["buy_rows"] = _buy_rows(db, res)
        ctx["sell_history"] = supply.histories(db, "sell", res.sell, 8)
        ctx["bpc_history"] = supply.histories(db, "bpc", {st.type_id for st in res.before.steps
                                                          if not st.bpo and st.recipe.activity == "manufacturing"}, 8)
        skip = set(data.get("price_skip") or [])
        ctx["price_ask"] = next((r["type_id"] for r in data["rows"]
                                 if r.get("kind") == "capital" and r["type_id"] not in skip
                                 and res.sell.get(r["type_id"]) and res.sell[r["type_id"]]["note"] is None), None)
        ctx["money"] = _money(res, data)
        ctx["cost_x"] = mfg_explain.explain(res, data)
        units: dict[int, int] = {}
        for r in data["rows"]:
            units[r["type_id"]] = units.get(r["type_id"], 0) + r["units"]
        ctx["export_total"] = sum(n * ((res.sell.get(t) or {}).get("export") or 0) for t, n in units.items())
        pct = float(s.get("buy_buffer_pct", 15) or 0)
        ctx["buffer_pct"] = pct
        grp = supply.groups_for(db, set(res.plan.buy))
        cat_of = {t: (res.price_detail.get(t) or {}).get("category") for t in res.plan.buy}
        ctx["buffered"] = {t: mfg.buffered(n, pct, supply.round_rule(cat_of[t], grp.get(t)))
                           for t, n in res.plan.buy.items()}
        ctx["buffer_isk"] = sum((ctx["buffered"][t] - n) * res.price.get(t, 0) for t, n in res.plan.buy.items())
        ctx["shop_sections"] = _shop_sections(res, ctx["buffered"], cat_of)
        ctx["shopping"] = "\n\n".join(sec["text"] for sec in ctx["shop_sections"])
        # The bare minimum: exactly what the build uses, no extra, no rounding.
        ctx["shopping_exact"] = "\n".join(f"{res.names.get(t, t)} {n}" for t, n in sorted(
            res.plan.buy.items(), key=lambda kv: res.names.get(kv[0], "")) if n > 0)
        ctx["sale_channels"] = supply.SALE_CHANNELS
        ctx["home_name"] = supply.home_market(db, s)[1]
        lap("money")
        from app.services import mfg_slots
        ctx["slots"] = mfg_slots.plan_slots(
            db, res.plan, res.names, set(data.get("slot_off") or []),
            {st.type_id for st in res.plan.steps if mfg.is_t2(res.types.get(st.type_id))},
            reserve=bool(s.get("slot_reserve", True)),
            prefer=_prefer(res, data, s),
            ready=mfg_slots.ready_after(res.plan, res.jobs_running, mfg.recipes(db), utcnow()))
        if res.split_cmp and res.split_cmp["changed"]:
            base = res.split_cmp["base"]
            ctx["split_base_slots"] = mfg_slots.plan_slots(
                db, base.plan, base.names, set(data.get("slot_off") or []),
                {st.type_id for st in base.plan.steps if mfg.is_t2(base.types.get(st.type_id))},
                reserve=bool(s.get("slot_reserve", True)), prefer=_prefer(base, data, s),
                ready=mfg_slots.ready_after(base.plan, base.jobs_running, mfg.recipes(db), utcnow()))
        lap("slots")
        ctx["buy_list"] = _buy_list(db, res, data, ctx["slots"], s)
        ctx["handover"] = mfg_handover.plan(db, res, ctx["slots"])
        for m in ctx["handover"]["moves"]:
            m["how"] = mfg_handover.how(m)
        _money_market(db, ctx["money"])
        ctx["bp_small"] = _small_jobs(res, int(s.get("reaction_runs") or 250),
                                    {r["type_id"] for r in data["rows"] if r.get("kind") == "capital" and not r.get("bpo")})
        lap("handover")
        flows = mfg.hub_flows(db, res, data)
        cmp_rows = mfg.hub_compare(db, res, data, flows)
        ctx["hub_plans"] = mfg.hub_plans(db, res, data, cmp_rows, flows)
        ctx["hub_cmp"] = {c["type_id"]: c for c in cmp_rows}
        ctx["plan_view"] = _plan_view(res, ctx["slots"], ctx["build_order"], ctx["hub_cmp"], mfg.recipes(db),
                                      _picks(data, s),
                                      supply.groups_for(db, set(res.plan.buy) | {st.type_id for st in res.plan.steps}))
        ctx["job_sheet"] = _job_sheet(res, ctx["slots"])
        hub_names = {h.system_id: h.name for h in mfg.hub_systems(db)}
        ctx["where_moved"] = [{"type_id": t, "name": res.names.get(t, str(t)), "hub": hub_names.get(sid, "?")}
                              for t, sid in (res.build_in or {}).items()]
        ctx["sprint"] = []
        where = []
        for c in cmp_rows:
            if not (c["best"] or c["plan"] or c["moved"] or c["eaten"]):
                continue
            home = c.get("home")
            # Savings are after the jump fuel for carrying the inputs there and the result back.
            r = {"type_id": c["type_id"], "name": c["name"], "runs": c["runs"], "made": c["made"],
                 "now": c["best"], "now_save": -c["best"]["net"] if c["best"] else 0.0, "plan": c["plan"],
                 "eaten": c["eaten"] if not c["moved"] else None,
                 "moved": hub_names.get(c["moved"]) if c["moved"] else None,
                 "home_name": home["name"] if home else "",
                 "moved_save": max(0.0, home["net"]) if (c["moved"] and home) else 0.0,
                 "moved_cost": max(0.0, -home["net"]) if (c["moved"] and home) else 0.0}
            if c["plan"]:
                per_run = c["made"] / c["runs"] if c["runs"] else 1
                units = c["plan"]["runs_30d"] * per_run
                r["plan_each"] = -c["plan"]["delta"] / c["made"]
                r["plan_units"] = int(units)
                r["plan_job"] = r["plan_each"] * units
                r["plan_capital"] = c["plan"]["cost"] / c["made"] * units
            where.append(r)
        where.sort(key=lambda r: (not r["moved"], -max(r["now_save"], r.get("plan_job", 0))))
        ctx["where_rows"] = where[:12] + [r for r in where[12:] if r["moved"]]
        ctx["where_tot"] = {"now": sum(r["now_save"] for r in where), "moved": sum(r["moved_save"] for r in where), "plan_job": sum(r.get("plan_job", 0) for r in where),
                            "plan_capital": sum(r.get("plan_capital", 0) for r in where),
                            "plan_hub": next((r["plan"]["name"] for r in where if r["plan"]), None)}
        ctx["money_prod"] = _money_production(res, ctx["slots"], data)
        lap("hubs")
        # Window build (a hub open only in a short window, e.g. L-A5XP).
        plan_hubs = [h for h in mfg.hub_systems(db) if h.name in (s.get("planning_hubs") or [])]
        win_hub = (res.window or {}).get("hub") or (plan_hubs[0].system_id if plan_hubs else None)
        ctx["window_hubs"] = sorted([h for h in mfg.hub_systems(db) if h.name not in (s.get("super_hubs") or [])], key=lambda h: (h.name not in (s.get("planning_hubs") or []), h.name))
        ctx["window_hub"] = win_hub
        ctx["window_cands"] = mfg_window.candidates(res, cmp_rows, win_hub) if win_hub else []
        ctx["window"] = mfg_window.plan(res, ctx["slots"], ctx.get("handover"), cmp_rows,
                                        hub_names.get(win_hub, "the window hub"),
                                        ctx.get("home_label") or "home", coverage=res.coverage) if res.window else None
        stale = supply.unpriced(db, res.all_ids, PRICE_MAX_AGE)
        gas_both = {x for o in res.gas for x in (o["raw"], o["compressed"])}       # compared: both need their book
        deep = supply.depth_wanted(db, set(res.before.need) | set(res.plan.buy) | gas_both, s)
        deep |= supply.books_wanted(db, {t for t, v in res.sell.items()             # products sold on the market
                                         if v.get("channel") not in ("contract", "jbv")})
        ctx["pricing"] = bool(stale or deep)
        if res.build_site:
            info = supply.site_info(db, {res.build_site}).get(res.build_site, {})
            ctx["home_label"] = info.get("name") or "the build structure"
            ctx["home_system"] = info.get("system", "")
            if res.react_site:
                ctx["react_label"] = supply.site_info(db, {res.react_site})[res.react_site]["name"]
    lap("window")
    res = ctx.get("res")
    if res is not None:
        from app.services import mfg_tasks
        proj = next((p for p in ctx["projects"] if p.id == data.get("project_id")), None)
        scope_ = (proj.id if proj else None, proj.name if proj else mfg_tasks.UNSAVED)
        mfg_tasks.prune(db)
        buy = [{"type_id": t, "name": res.names.get(t, str(t)), "qty": ctx["buffered"][t]}
               for t, n in sorted(res.plan.buy.items(), key=lambda kv: res.names.get(kv[0], "")) if n > 0]
        bp_missing = [d for d in res.coverage if d["status"] not in ("original", "covered")]
        bp_names = mfg.names(db, {d["blueprint_type_id"] for d in bp_missing})
        bps = [{"type_id": d["blueprint_type_id"], "name": bp_names.get(d["blueprint_type_id"], str(d["blueprint_type_id"])),
                "qty": d["short_runs"]} for d in bp_missing]
        mfg_tasks.sync_plan_tasks(db, scope_, buy,
                                  res.material_cost + (ctx.get("buffer_isk") or 0), bps)
        held_at: dict[int, dict[int, int]] = {}
        for (_w, site_id), d in supply.stock_by_site(db).items():
            acc = held_at.setdefault(site_id, {})
            for k, v in d.items():
                acc[k] = acc.get(k, 0) + v
        mfg_tasks.sync_move_tasks(db, scope_, [h for h in res.hauls if not h.get("suggest")],
                                  (ctx.get("handover") or {}).get("moves") or [], held_at)
        db.flush()
    # Tasks belong to the build on screen: another project's (or an emptied list's) stay out of sight.
    from sqlalchemy import and_, or_
    from app.services import mfg_tasks as _mt
    pid = next((p.id for p in ctx["projects"] if p.id == data.get("project_id")), None)
    # Yours for this build, plus the corp-wide restock tasks (no project).
    tasks = list(db.scalars(select(MfgTask).where(or_(
        and_(*_mt.scope(pid)) if data["rows"] else False, MfgTask.project == ""))
        .order_by(MfgTask.status.desc(), MfgTask.created_at.desc())))
    ctx["tasks_open"] = sorted((t for t in tasks if t.status == "open"), key=_mt.rank)   # in the order they're done
    ctx["task_how"] = {t.id: json.loads(t.baseline or "{}").get("how", "") for t in tasks}
    ctx["tasks_done"] = [t for t in tasks if t.status == "done"][:10]
    ctx["task_items"] = {t.id: json.loads(t.items or "[]") for t in tasks}
    ctx["local_ship"] = supply.local_ship
    db.commit()
    lap("tasks")
    _refresh_prices(loop, stale)
    if data["rows"] and st.get("blueprints") and ctx.get("res") is not None and deep:
        _fetch_once(loop, "depth", deep, lambda mine: supply.ensure_depth(mine))
    if data["rows"] and ctx.get("res") is not None:
        from app.services import market as market_svc
        fetch_home_orders(loop, db, ctx["res"], s)
    out = render(request, "manufacturing.html", **ctx)
    lap("render")
    return lap.onto(out)

@router.get("/scale-check")
def scale_check_view(request: Request, db: Session = Depends(get_db)):
    data = mfg.project_data(mfg.draft(db))
    from app.web.templating import templates          # not render(): it would eat a flash
    sc = scale_check(db, data) if data["rows"] else None
    return templates.TemplateResponse(request, "partials/mfg_scale.html", {"sc": sc})


@router.get("/pricing")
def pricing():
    """Whether prices the page asked for are still on their way (it redraws once they are in)."""
    return JSONResponse({"busy": fetching()})


@router.get("/freshness")
def freshness(db: Session = Depends(get_db)):
    """The ESI & Stockpile bar: age of the staler of the two, so the bar can cycle on its own."""
    f = _freshness(db, mfg.public_status(db), utcnow())
    worst = max((r for r in (f.get("esi"), f.get("stock")) if r), key=lambda r: r["age"], default=None)
    return JSONResponse({"age": int(worst["age"]) if worst else None,
                         "state": worst["state"] if worst else "none"})
