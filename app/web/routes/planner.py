"""Industry › Planner: the new take on planning a build, beside Manufacturing (which stays
as it is). Both pages work on the same build and the same engine (mfg.compute), so a build
costs the same in either; only this page holds back what your started builds still need.

    /industry/planner              Build: the order on your list, as money, one tree and waves
    /industry/planner/plan         Plan: is it worth building, and the tree you work from
    /industry/planner/reactions    Reactions: which reactions to run in your slots
    /industry/planner/window       Window: long jobs for a hub that opens once a month
    /industry/planner/finder       Finder: what else is worth building
"""
import asyncio
import json
from contextvars import ContextVar

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.security import require_csrf, require_user
from app.services import industry, mfg, mfg_handover, mfg_slots, planner, sde
from app.services import planner_jobs as pj
from app.services import mfg_calc as calc
from app.services import mfg_supply as supply
from app.web.routes.manufacturing._common import BUILD_KEYS, _fetch_once, _int, _refresh_prices, _spawn, _units, bind_owner, fetch_home_orders, too_big, typed_amounts
from app.web.routes.manufacturing.money import _shop_sections
from app.web.routes.manufacturing.plan import _build_order, _job_sheet, _job_spans, _picks, _plan_view, _prefer, _timed
from app.web.templating import flash, render

BASE = "/industry/planner"
_CAME: ContextVar[str] = ContextVar("planner_came", default="")


async def _remember_referer(request: Request) -> None:
    """Where this request came from, for _back (async, so it runs in the route's own task)."""
    _CAME.set(request.headers.get("referer") or "")


router = APIRouter(prefix=BASE, dependencies=[Depends(require_user), Depends(bind_owner), Depends(_remember_referer)])
PRICE_MAX_AGE_H = 1


def _back(tab: str = "", request: Request | None = None) -> RedirectResponse:
    """Back to a Planner page. A save made from the Plan tab goes back to the Plan tab, and
    one made from a step of the build workspace goes back to that step."""
    referer = (request.headers.get("referer") if request is not None else None) or _CAME.get()
    from app.web.routes.workspace import step_of
    if step_of(referer):
        return RedirectResponse(step_of(referer), status_code=303)
    if request is not None and not tab:
        came = referer.split("?")[0].split("#")[0].rstrip("/")
        if came.endswith(BASE + "/plan"):
            tab = "plan"
    return RedirectResponse(BASE + (f"/{tab}" if tab else ""), status_code=303)


def _draft(db: Session):
    row = mfg.draft(db)
    return row, mfg.project_data(row)


# ------------------------------------------------------------------ the Build page

@router.get("")
async def build_page(request: Request, db: Session = Depends(get_db, scope="function")):
    loop = asyncio.get_running_loop()
    return await run_in_threadpool(_build_page, loop, request, db)


def _slot_use(res: mfg.Result, db: Session) -> dict:
    """Jobs the build still needs against the slots your characters have free right now."""
    need = {"manufacturing": 0, "reaction": 0}
    for st in res.plan.steps:
        need[st.recipe.activity] = need.get(st.recipe.activity, 0) + len(st.jobs)
    free = {"manufacturing": 0, "reactions": 0}
    for c in industry.character_overview(db):
        for cat in free:
            free[cat] += c.free(cat)
    jobs = need["manufacturing"] + need["reaction"]
    return {"jobs": jobs, "free": free["manufacturing"] + free["reactions"],
            "mfg": need["manufacturing"], "mfg_free": free["manufacturing"],
            "rx": need["reaction"], "rx_free": free["reactions"],
            "short": max(0, need["manufacturing"] - free["manufacturing"]) + max(0, need["reaction"] - free["reactions"])}


def _waves(res: mfg.Result, order: list[list[dict]], slots=None) -> list[dict]:
    """The build order as waves, each job with exactly what the game will take for it. How
    long an item and a wave take comes from the slot plan (jobs spread over everyone's
    slots), the same plan the finish date comes from."""
    spans = _job_spans(slots)
    steps: dict[int, list] = {}
    for st in res.plan.steps:
        steps.setdefault(st.type_id, []).append(st)
    out = []
    for n, items in enumerate(order, 1):
        rows = []
        items, seconds = _timed(items, spans)
        for it in items:
            sts = steps.get(it["type_id"]) or []
            sizes = sorted({r for st in sts for r in st.jobs}, reverse=True)
            takes = []
            if sts:
                st = sts[0]
                big = sizes[0] if sizes else 0
                takes = [[res.names.get(m, str(m)), f"{q:,}", ""] for m, q in sorted(
                    calc.job_materials(st.recipe.materials, [big], st.modifier).items(),
                    key=lambda kv: -kv[1] * res.price.get(kv[0], 0))[:8]]
            jobs_text = " + ".join(f"{sum(1 for st in sts for r in st.jobs if r == size)}×{size:,}" for size in sizes)
            rows.append({**it, "sizes": jobs_text, "takes": takes, "big": sizes[0] if sizes else 0,
                         "made": sum(st.runs * st.recipe.units_per_run for st in sts),
                         "fee": sum(st.fee.total for st in sts if st.fee)})
        out.append({"n": n, "rows": rows, "seconds": seconds,
                    "jobs": sum(r["jobs"] for r in rows)})
    return out


def _gate(res: mfg.Result, handover: dict, shop: list[dict]) -> dict:
    """What has to happen before the first job: buy, haul, hand over, get blueprints."""
    hauls = [h for h in res.hauls if not h.get("suggest") and h.get("stage") != "after"]
    later = [h for h in res.hauls if not h.get("suggest") and h.get("stage") == "after"]
    moves = [dict(m, how=mfg_handover.how(m)) for m in (handover or {}).get("moves") or [] if m.get("kind") != "deliver"]
    bps = [d for d in res.coverage if d["status"] not in ("original", "covered")]
    buy_n = sum(1 for n in res.plan.buy.values() if n > 0)
    legs = res.haul_legs or []
    return {"hauls": hauls, "later": later, "moves": moves, "bps": bps, "buy_n": buy_n,
            "fuel": [g for g in legs if g["stage"] != "after" and g["trips"]],
            "fuel_later": [g for g in legs if g["stage"] == "after" and g["trips"]],
            "ready": not (hauls or moves or bps or buy_n), "shop": shop}


def _price_note(res: mfg.Result, stale: set[int], deep: set[int], now) -> dict:
    """What the Build page says about the prices it worked with. at / label: when the oldest
    Jita price it used was read ("3d", "5h", "12m"; None when it has none). old: that is more
    than an hour ago, so the figures stand on old prices. stale: prices older than an hour
    or missing, asked for again in the background. deep: order books being read."""
    at = res.prices_at
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=now.tzinfo)
    secs = max(0, int((now - at).total_seconds())) if at is not None else None
    label = None if secs is None else (f"{secs // 86400}d" if secs >= 86400 else
                                       f"{secs // 3600}h" if secs >= 3600 else f"{max(1, secs // 60)}m")
    return {"at": at, "label": label, "old": secs is not None and secs > PRICE_MAX_AGE_H * 3600,
            "stale": len(stale), "deep": len(deep)}


def _build_page(loop, request: Request, db: Session, template: str = "planner_build.html", extra: dict | None = None,
                more=None, lean: bool = False):
    """The Build tab, and (with another template) the build workspace: one set of figures for
    both (build_ctx)."""
    return render(request, template, **build_ctx(loop, request, db, extra, more, lean))


def build_ctx(loop, request: Request, db: Session, extra: dict | None = None, more=None, lean: bool = False,
              fetch: bool = True) -> dict:
    """Everything a page about the build on your list is drawn from: the Build tab, the build
    workspace, and Home's "Needs you" list. more(db, ctx): adds what only one page needs,
    once the build is costed. lean: the page draws neither the tree's tiles nor the hub
    comparison, so they are not worked out (no "model", "plan_view", "elsewhere" or
    "hub_plans" for it). fetch=False: nothing is asked of Jita or ESI in the background; the
    page shows what is already kept (Home reloads itself, and must not keep prices fetching)."""
    from app.web import timing
    lap = timing.laps()                 # where this page's time goes (Server-Timing header)
    s = mfg.settings(db)
    st = sde.status(db)
    row, data = _draft(db)
    if planner.observe(db):
        db.commit()
    builds = planner.started(db)
    mine = planner.own(db, data)                      # the committed build this list shows, if any
    if mine is not None and not mine.get("list") and data["rows"]:
        planner.adopt(db, mine["id"], data)           # (committed before builds kept their list)
        builds = planner.started(db)
        mine = planner.own(db, data)
    held = planner.held_for(db, data)                 # what the other started builds hold back from it
    past = planner.past(db)
    from app.services import build_buys, build_sales
    sale_names = mfg.names(db, {int(t) for b in builds + past for t in ((b.get("plan") or {}).get("sell_units") or {})})
    buy_names = mfg.names(db, {int(t) for b in builds + past for t in ((b.get("plan") or {}).get("buy_units") or {})})
    ctx = {"tab": "build", "s": s, "sde": st, "data": data, "now": utcnow(),
           "sale_names": sale_names, "mine": mine,
           # what the list on screen holds that its build has not taken yet (not tracked until Update)
           "mine_diff": (planner.difference(mine, data, mfg.names(db, {int(r["type_id"]) for r in data["rows"]}
                                                                    | {int(i["type_id"]) for i in mine.get("items") or []}))
                         if mine and planner.pending(mine, data) else None),
           "held_n": len(held), "names": mfg.names(db, {r["type_id"] for r in data["rows"]}),
           "targets": planner.targets_view(db, pj.settings(db)["targets"]) if st.get("blueprints") else [],
           "fee": planner.fee_check(db) if st.get("blueprints") else {"jobs": 0},
           "recipes": {r["type_id"]: mfg.recipes(db).get(r["type_id"]) for r in data["rows"]},
           "stockpiles": supply.stockpiles(db), "stock_choice": supply.stock_choice(data)}
    stale: set[int] = set()
    deep: set[int] = set()
    lap("started")
    res = None
    if data["rows"] and st.get("blueprints"):
        data["_reserved"] = held                       # this page only: never saved with the build
        res = mfg.compute(db, data, compare_split=False)
        lap("costing")
    # What each build really cost so far, beside its plan (a plan that is not committed is not tracked).
    act = planner.actuals(db, builds + past)
    ctx["started"] = [{**b, "p": planner.progress(b), "held": len(planner.held_by(b)), "a": act[b["id"]]} for b in builds]
    ctx["past"] = [{**b, "p": planner.progress(b), "a": act[b["id"]]} for b in past]
    # sales by contract, or typed in: where each landed, and where it can be moved
    ctx["sales"] = build_sales.rows_for(db, builds + past, act, sale_names)
    # materials bought by contract (a corp mate's minerals): what was paid, against Jita buy
    ctx["buys"] = build_buys.rows_for(db, builds + past, act, buy_names)
    # the purchases of the committed build on screen, and since when they count
    ctx["bought_for"] = _bought_for(mine, act[mine["id"]]) if mine else None
    ctx["bar"] = _builds_bar(db, builds, mine, data)
    lap("actuals")
    if res is not None:
        rec = mfg.recipes(db)
        ctx["res"] = res
        ctx["ladder"] = planner.ladder(res, data)
        tree = ctx["tree"] = planner.merged_tree(res, data, rec)
        lap("tree")
        # The heavy parts below rest on the costed build and the database alone, and every step
        # of the Build page asks for the same ones: each is kept as the costing is (mfg.kept_part).
        kept = mfg.build_key(db, data)

        def slot_parts():
            sl = mfg_slots.plan_slots(
                db, res.plan, res.names, set(data.get("slot_off") or []),
                {x.type_id for x in res.plan.steps if mfg.is_t2(res.types.get(x.type_id))},
                reserve=bool(s.get("slot_reserve", True)), prefer=_prefer(res, data, s),
                ready=mfg_slots.ready_after(res.plan, res.jobs_running, rec, utcnow()))
            return sl, _slot_use(res, db), _waves(res, _build_order(res), sl), _job_sheet(res, sl)
        slots, ctx["slot_use"], ctx["waves"], ctx["job_sheet"] = mfg.kept_part(kept, "slots", slot_parts)
        ctx["slots"] = slots
        lap("slots")
        pct = float(s.get("buy_buffer_pct", 15) or 0)

        def gate_parts():
            grp = supply.groups_for(db, set(res.plan.buy))
            cat_of = {t: (res.price_detail.get(t) or {}).get("category") for t in res.plan.buy}
            worked = {t: mfg.buffered(n, pct, supply.round_rule(cat_of[t], grp.get(t))) for t, n in res.plan.buy.items()}
            buffered = typed_amounts(data, worked)            # an amount typed on the Buy step wins
            shop = _shop_sections(res, buffered, cat_of)
            hand = mfg_handover.plan(db, res, slots)
            return worked, buffered, shop, hand, _gate(res, hand, shop)
        worked, buffered, shop, hand, ctx["gate"] = mfg.kept_part(kept, "gate", gate_parts)
        ctx["buy_worked"] = worked
        # What the extra % and the rounding really add to each item, against what the build needs.
        ctx["buy_extra"] = {t: {"need": n, "buy": buffered[t], "pct": (buffered[t] - n) / n * 100}
                            for t, n in res.plan.buy.items() if n > 0}
        ctx["buffer_pct"] = pct
        ctx["shopping"] = "\n\n".join(sec["text"] for sec in shop)
        # what the task list is kept in step with (the workspace's Overview ticks them off)
        ctx["_tasks"] = (buffered, sum((buffered[t] - n) * res.price.get(t, 0) for t, n in res.plan.buy.items()),
                         [dict(m, how=mfg_handover.how(m)) for m in hand["moves"]])
        ctx["sell"] = res.sell
        lap("gate")
        hub_names = {h.system_id: h.name for h in mfg.hub_systems(db)}
        if not lean:
            # Each made item priced in every hub, and the tiles of the tree: the Plan, Buy and
            # Build steps draw them. A page that does not is spared the work (about a third
            # of a big build's page).
            def hub_parts():
                flows = mfg.hub_flows(db, res, data)
                rows = mfg.hub_compare(db, res, data, flows)
                # Cheaper in another hub once the jump fuel to carry things there and back is paid;
                # then the ones cheaper on fees alone whose haul eats the saving (shown, greyed).
                elsewhere = sorted(
                    [{"type_id": c["type_id"], "name": c["name"], "runs": c["runs"], "hub": o["name"],
                      "system_id": o["system_id"], "jobs": -o["delta"], "fee_here": c["fee"], "fee_there": o["fee"],
                      "mats": o["mat_delta"], "haul": o["haul"], "m3": o["haul_m3"], "trips": o["haul_trips"],
                      "save": -o["net"], "worth": bool(c["best"])}
                     for c in rows if not c["moved"] for o in [c["best"] or c["eaten"]] if o],
                    key=lambda r: (not r["worth"], -r["save"]))[:12]
                return rows, elsewhere, mfg.hub_plans(db, res, data, rows, flows)
            cmp_rows, ctx["elsewhere"], ctx["hub_plans"] = mfg.kept_part(kept, "hubs", hub_parts)
            lap("hubs")
            # The tree's tiles say exactly what the Plan tab's say: one model for both ("m" on a tile).
            hub_cmp = {c["type_id"]: c for c in cmp_rows}
            view = ctx["plan_view"] = _plan_view(res, slots, _build_order(res), hub_cmp, rec, _picks(data, s))
            model = ctx["model"] = _plan_model(db, s, res, data, rec, view, hub_cmp, tree)
            for t in [x for lv in tree["levels"] for x in lv] + tree["buys"]:
                t["m"] = model["tiles"][t["key"]]
        units: dict[int, int] = {}
        for r in data["rows"]:
            units[r["type_id"]] = units.get(r["type_id"], 0) + r["units"]
        # what the Plan step of the workspace draws (the same things the Plan tab does)
        ctx.update(units=units, fountain_saves=sum(f["saves"] for f in res.fountain_bought or []),
                   jobs_n=sum(len(x.jobs) for x in res.plan.steps), made_n=len({x.type_id for x in res.plan.steps}))
        ctx["moved"] = [{"type_id": t, "name": res.names.get(t, str(t)), "hub": hub_names.get(sid, "?")}
                        for t, sid in (res.build_in or {}).items() if t not in (res.auto_in or set())]
        ctx["hub_names"] = {h.system_id: h.name for h in mfg.hub_systems(db)}
        lap("model")
        from datetime import timedelta
        stale = supply.unpriced(db, res.all_ids, timedelta(hours=PRICE_MAX_AGE_H))
        deep = supply.depth_wanted(db, set(res.before.need) | set(res.plan.buy), s)
        ctx["pricing"] = bool(stale or deep)
        ctx["price_note"] = _price_note(res, stale, deep, ctx["now"])
        if fetch:
            fetch_home_orders(loop, db, res, s)
    db.commit()
    if fetch:
        _refresh_prices(loop, stale)
        if deep:
            _fetch_once(loop, "depth", deep, lambda mine: supply.ensure_depth(mine))
    ctx.update(extra or {})
    lap("prices")
    if more is not None:
        more(db, ctx)
    lap("step")
    return ctx


def _bought_for(b: dict, a: dict) -> dict:
    """The Buy step's line on what was bought for the committed build on screen: since when
    purchases count, and how much came from the market and by contract so far."""
    try:
        when = planner._opened(b)
    except (KeyError, ValueError):
        when = None
    return {"name": b["name"], "since": when,
            "market": (a.get("bought") or 0.0) - (a.get("bought_contract") or 0.0),
            "market_units": (a.get("bought_units") or 0) - (a.get("bought_contract_units") or 0),
            "contract": a.get("bought_contract") or 0.0, "contract_units": a.get("bought_contract_units") or 0}


def _holds(db: Session, rows: list, limit: int = 2) -> str:
    """A list in a few words: "5 × Charon · 2 × Naglfar · +1 more"."""
    units: dict[int, int] = {}
    for r in rows or []:
        units[int(r["type_id"])] = units.get(int(r["type_id"]), 0) + int(r.get("units") or 0)
    names = mfg.names(db, set(units)) if units else {}
    shown = " · ".join(f"{n:,} × {names.get(t) or t}" for t, n in list(units.items())[:limit])
    return shown + (f" · +{len(units) - limit} more" if len(units) > limit else "")


def _builds_bar(db: Session, builds: list[dict], mine: dict | None, data: dict) -> dict:
    """The switcher over every step: each committed build (the one on screen marked, and
    whether it has changes waiting for Update), and the plan: on screen, set aside, or none."""
    aside = planner.parked(db)
    chips = [{"id": b["id"], "name": b["name"], "pct": planner.progress(b)["pct"], "done": b["done"],
              "here": mine is not None and b["id"] == mine["id"],
              "waiting": bool(b.get("work")) or (mine is not None and b["id"] == mine["id"] and planner.pending(b, data)),
              "holds": _holds(db, planner.list_of(b).get("rows"), 3)} for b in builds]
    here = mine is None and bool(data["rows"])        # an empty list is not a plan yet: one set aside can come back
    rows = data["rows"] if here else (aside or {}).get("rows") or []
    return {"builds": chips, "plan": {"here": here, "empty": not rows, "holds": _holds(db, rows),
                                      "blank": mine is None and not data["rows"]}}


# ------------------------------------------------------------------ the Plan page

@router.get("/plan")
async def plan_page(request: Request, db: Session = Depends(get_db, scope="function")):
    loop = asyncio.get_running_loop()
    return await run_in_threadpool(_plan_page, loop, request, db)


def _plan_model(db: Session, s: dict, res: mfg.Result, data: dict, rec: dict, view: dict, hub_cmp: dict,
                tree: dict | None = None) -> dict:
    """What the trees are drawn from: every item once (planner.merged_tree), with what
    each one takes of its inputs, where it stands (planner.says: the same words, bar and
    hover card on the Plan tab and the Build tab), and the choices that can be set on it."""
    tree = tree or planner.merged_tree(res, data, rec)
    takes: dict[str, dict[str, int]] = {}
    for st in res.before.steps:
        acc = takes.setdefault(f"f{st.type_id}" if st.row is not None else str(st.type_id), {})
        for m, n in st.materials.items():
            acc[str(m)] = acc.get(str(m), 0) + n
    rows = {r["type_id"]: r for r in view["rows"]}
    never = res.never or set()
    every = [x for lv in tree["levels"] for x in lv] + tree["buys"]
    cats = supply.categories_for(db, {x["type_id"] for x in every})
    tiles: dict[str, dict] = {}
    for t in every:
        tid, r = t["type_id"], rows.get(t["type_id"]) or {}
        det = res.price_detail.get(tid) or {}
        hub = hub_cmp.get(tid) if t["kind"] != "buy" else None
        side, ship = supply.source_for(s, cats.get(tid), tid)
        act = "reaction" if t["activity"] == "reaction" else "manufacturing"
        away = next((o for o in (hub["options"] if hub else []) if o["current"] and not o["default"]), None)
        tiles[t["key"]] = {
            "key": t["key"], "id": tid, "name": t["name"], "kind": t["kind"], "act": t["activity"],
            "qty": t["qty"], "have": t["have"], "used": t["used"], "short": t["short"], "more": t["more"],
            "spare": (t.get("spare") or {}).get("how"), "spare_isk": (t.get("spare") or {}).get("isk"),
            "coming": int(res.plan.from_jobs.get(tid, 0)) if t["kind"] != "final" else 0,
            "ins": [str(x) for x in t["ins"]], "takes": takes.get(t["key"], {}),
            "share": {str(k): v for k, v in t["share"].items()},
            "price": t["price"], "src": t["src"], "fixed": bool(det.get("fixed")),
            "source": side + ("+ship" if ship else ""),
            "own": str(tid) in (s.get("item_sources") or {}),      # you set its price source yourself
            "home_auto": bool(det.get("home_auto")),               # bought in Fountain by itself: cheaper for all of it
            # the home (Fountain) market for this item: cheapest order, units listed, and what
            # its orders under your price would save on the amount you buy
            "fountain": ({"top": det["fountain"]["top"], "listed": det["fountain"]["listed"],
                          "units": det["fountain"]["units"], "saves": det["fountain"]["saves"]}
                         if det.get("fountain") else None),
            "chan": (res.sell.get(tid) or {}).get("channel") if t["kind"] == "final" else None,
            "moved": bool(hub and hub.get("moved")) and tid not in (res.auto_in or set()),
            "at": away["name"] if away else "",          # built away from the usual hub: where
            "made": tid in rec, "never": tid in never, "set_buy": t["set_buy"],
            "where": r.get("where", ""), "who": [c["name"] for c in r.get("chars", [])],
            "picked": r.get("picked"),
            "who_opts": [{"id": o["id"], "name": o["name"], "on": o["on"]} for o in r.get("options", [])],
            # delta: job fee and materials against where it's built now; haul: the change in the
            # build's jump fuel (null: can't be priced); net: both. m3 / trips: what moving it carries.
            "hubs": [{"id": o["system_id"], "name": o["name"], "delta": o["delta"], "cur": o["current"],
                      "home": o["default"], "ok": o["structure"], "plan": o["planning"],
                      "haul": o["haul"], "net": o["net"], "m3": o["haul_m3"], "trips": o["haul_trips"],
                      "idx": ix[0], "no_idx": ix[1] == "missing"}      # no index known: not "0.00%"
                     for o in (hub["options"] if hub else [])
                     for ix in [mfg.cost_index(db, o["system_id"], act)]]}
        tiles[t["key"]].update(planner.says(tiles[t["key"]]))
    return {"finals": [t["key"] for t in tree["levels"][0]], "tiles": tiles}


def _plan_page(loop, request: Request, db: Session):
    s = mfg.settings(db)
    st = sde.status(db)
    row, data = _draft(db)
    held = planner.held_for(db, data)
    ctx = {"tab": "plan", "s": s, "sde": st, "data": data, "now": utcnow(),
           "names": mfg.names(db, {r["type_id"] for r in data["rows"]}),
           "recipes": {r["type_id"]: mfg.recipes(db).get(r["type_id"]) for r in data["rows"]},
           "stockpiles": supply.stockpiles(db), "stock_choice": supply.stock_choice(data)}
    stale: set[int] = set()
    deep: set[int] = set()
    if data["rows"] and st.get("blueprints"):
        data["_reserved"] = held                       # this page only: never saved with the build
        res = mfg.compute(db, data, compare_split=False)
        rec = mfg.recipes(db)
        slots = mfg_slots.plan_slots(
            db, res.plan, res.names, set(data.get("slot_off") or []),
            {x.type_id for x in res.plan.steps if mfg.is_t2(res.types.get(x.type_id))},
            reserve=bool(s.get("slot_reserve", True)), prefer=_prefer(res, data, s),
            ready=mfg_slots.ready_after(res.plan, res.jobs_running, rec, utcnow()))
        hub_cmp = {c["type_id"]: c for c in mfg.hub_compare(db, res, data)}
        view = _plan_view(res, slots, _build_order(res), hub_cmp, rec, _picks(data, s))
        units: dict[int, int] = {}
        for r in data["rows"]:
            units[r["type_id"]] = units.get(r["type_id"], 0) + r["units"]
        ctx.update(res=res, ladder=planner.ladder(res, data), sell=res.sell, slots=slots, units=units,
                   fountain_saves=sum(f["saves"] for f in res.fountain_bought or []),
                   model=_plan_model(db, s, res, data, rec, view, hub_cmp),
                   jobs_n=sum(len(x.jobs) for x in res.plan.steps), made_n=len({x.type_id for x in res.plan.steps}))
        from datetime import timedelta
        stale = supply.unpriced(db, res.all_ids, timedelta(hours=PRICE_MAX_AGE_H))
        deep = supply.depth_wanted(db, set(res.before.need) | set(res.plan.buy), s)
        ctx["pricing"] = bool(stale or deep)
        fetch_home_orders(loop, db, res, s)
    db.commit()
    _refresh_prices(loop, stale)
    if deep:
        _fetch_once(loop, "depth", deep, lambda mine: supply.ensure_depth(mine))
    return render(request, "planner_plan.html", **ctx)


@router.get("/item")
def item(type_id: int, db: Session = Depends(get_db, scope="function")):
    """What the add box needs to know about an item: its defaults, and for a reaction what a
    run makes and how long it takes."""
    from fastapi.responses import JSONResponse
    rec = mfg.recipes(db).get(type_id)
    if rec is None:
        raise HTTPException(404)
    _row, data = _draft(db)
    d = mfg.defaults_for(db, type_id, data)
    db.commit()
    s = mfg.settings(db)
    hub = {h.name: h for h in mfg.hub_systems(db)}.get(s["reaction_hub"] if rec.activity == "reaction" else s["build_hub"])
    fac = mfg.facility(db, hub, rec.activity, rec.family)
    one = calc.planned_time(rec, 1, d["te"], fac)
    return JSONResponse({**d, "activity": rec.activity, "per_run": rec.units_per_run, "seconds": rec.time,
                         "run_seconds": one, "per_job": s["reaction_runs"]})


@router.post("/add")
async def add(request: Request, db: Session = Depends(get_db, scope="function")):
    """Add an item. Reactions are entered in runs (the way reactor cycles are counted); the
    units they make are worked out here."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    type_id = _int(form.get("type_id"))
    rec = mfg.recipes(db).get(type_id or 0)
    if rec is None:
        flash(request, "Pick an item from the list first.", "error")
        return _back(request=request)
    row, data = _draft(db)
    n = _units(form.get("units")) or 1
    units = n * rec.units_per_run if rec.activity == "reaction" else n
    mfg.new_row(db, data, type_id, units, _int(form.get("me")), _int(form.get("te")), None,
                form.get("bpo") == "1")
    if too_big(request, db, data):
        return _back(request=request)
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request=request)


@router.post("/row/{i}")
async def edit_row(request: Request, i: int, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row, data = _draft(db)
    if not 0 <= i < len(data["rows"]):
        raise HTTPException(404)
    r = data["rows"][i]
    rec = mfg.recipes(db).get(r["type_id"])
    if form.get("delete"):
        data["rows"].pop(i)
    else:
        if "units" in form and _units(form.get("units")):
            n = _units(form.get("units"))
            r["units"] = n * rec.units_per_run if rec is not None and rec.activity == "reaction" else n
        if "me" in form:
            r["me"] = max(0, min(_int(form.get("me"), r["me"]), 10))
        if "te" in form:
            r["te"] = mfg.even_te(_int(form.get("te"), r["te"]))
        if "bpo" in form and r.get("kind") != "reaction":
            r["bpo"] = form.get("bpo") == "1"
        if r.get("kind") == "capital":
            data["capital_me"], data["capital_te"] = r["me"], r["te"]
        r["runs_per_job"] = mfg.row_runs(r) if not r.get("bpo") else None
    if too_big(request, db, data):
        return _back(request=request)
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request=request)


@router.post("/start")
async def start_build(request: Request, db: Session = Depends(get_db, scope="function")):
    """Mark the build on screen as started: what it still needs is held back from later plans."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row, data = _draft(db)
    if not data["rows"]:
        return _back()
    planner.observe(db)
    mine = planner.own(db, data)
    if mine is not None:                              # one click too many: it is committed already
        flash(request, f"This list is already committed as “{mine['name']}”.")
        return _back()
    data["_reserved"] = planner.reserved(db)          # a new build holds nothing yet: every committed build counts
    res = mfg.compute(db, data, compare_split=False)
    data.pop("_reserved", None)
    b = planner.start(db, str(form.get("name", "")), res, data)
    data["build_id"] = b["id"]                        # the list stays on screen, as this build
    if form.get("clear") == "1":                      # straight on to the next order: the build keeps its list
        data = {k: v for k, v in data.items() if k not in BUILD_KEYS}
        data.update(rows=[], buy=[], overrides={})
    mfg.save_project_data(row, data)
    db.commit()
    flash(request, f"“{b['name']}” is committed: its jobs, purchases and sales are tracked from now.")
    return _back()


def _step_for(request: Request, key: str) -> str:
    """The step a build (or the plan) was last looked at on in this browser, else Plan."""
    from app.web.routes.workspace import BASE as WORK, KEYS
    step = (request.session.get("build_steps") or {}).get(key)
    return f"{WORK}/{step if step in KEYS else 'plan'}"


def _current(db: Session):
    """The list on screen, the committed build it shows (if any), and that list costed."""
    row, data = _draft(db)
    mine = planner.own(db, data)
    res = None
    if data["rows"]:
        costed = dict(data, _reserved=planner.held_for(db, data))
        res = mfg.compute(db, costed, compare_split=False)
    return row, data, mine, res


@router.post("/update")
async def update_build(request: Request, db: Session = Depends(get_db, scope="function")):
    """The committed build on screen takes the list as it is now (items added, removed, or a
    choice changed): until then those changes are not tracked."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    planner.observe(db)
    row, data, mine, res = _current(db)
    if mine is None or res is None:
        return _back()
    b = planner.update(db, mine["id"], res, data)
    db.commit()
    if b is not None:
        flash(request, f"“{b['name']}” now tracks the whole list.")
    return _back()


@router.post("/revert")
async def revert_build(request: Request, db: Session = Depends(get_db, scope="function")):
    """Drop the changes waiting for Update: the list goes back to what the build was committed with."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row, data = _draft(db)
    mine = planner.own(db, data)
    if mine is None or not mine.get("list"):
        return _back()
    mfg.save_project_data(row, {**mine["list"], "build_id": mine["id"]})
    planner.stash(db, mfg.project_data(row))          # its working copy goes too
    db.commit()
    return _back()


@router.post("/switch")
async def switch_build(request: Request, db: Session = Depends(get_db, scope="function")):
    """Put another build on the steps: a committed build (to=its id), or the plan (to=plan:
    the one set aside, else an empty list). What was on screen is kept: a committed build
    keeps its own list, with any changes waiting for Update; a plan is set aside."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    to = str(form.get("to", ""))
    row, data = _draft(db)
    mine = planner.own(db, data)
    target = next((b for b in planner.started(db) if b["id"] == to), None)
    aside = planner.parked(db)
    if (target is None and to != "plan") or (target is not None and mine is not None and target["id"] == mine["id"]) \
            or (to == "plan" and mine is None and (data["rows"] or aside is None)):
        return _back()
    if not planner.stash(db, data) and data["rows"]:  # a plan: set it aside (an empty list sets nothing aside)
        if aside is not None:                         # one is set aside already: it is kept as a project, not lost
            from app.models import MfgProject
            from app.services import owner
            now = utcnow()
            db.add(MfgProject(name=f"Plan (kept {now:%d %b %H:%M})"[:120], owner_id=owner.current(),
                              data=json.dumps(aside), created_at=now, updated_at=now))
        planner.park(db, data)
    if target is not None:
        new = {**planner.list_of(target), "build_id": target["id"]}
    else:
        new = planner.parked(db)
        planner.park(db, None)
        if new is None:                               # a fresh plan: your choices carry over, the list does not
            new = {k: v for k, v in data.items() if k not in BUILD_KEYS and not str(k).startswith("_")}
            new.update(rows=[], buy=[], overrides={})
    mfg.save_project_data(row, new)
    db.commit()
    return RedirectResponse(_step_for(request, target["id"] if target else "plan"), status_code=303)


@router.post("/began")
async def set_began(request: Request, db: Session = Depends(get_db, scope="function")):
    """The day purchases start to count for the committed build on screen (the day you took
    the job): the commit by default; this moves it."""
    from datetime import datetime, timezone
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    try:
        day = datetime.strptime(str(form.get("date", "")).strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        flash(request, "Type the day as 2026-12-20.")
        return _back()
    row, data, mine, res = _current(db)
    if mine is None:
        return _back()
    planner.set_began(db, mine["id"], min(day, utcnow()), res)
    db.commit()
    return _back()


@router.post("/started/{bid}/finish")
async def finish_build(request: Request, bid: str, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    if not planner.finish(db, bid):
        raise HTTPException(404)
    db.commit()
    return _back()


# ------------------------------------------------------------------ sales off the market

@router.post("/sales/add")
async def add_sale(request: Request, db: Session = Depends(get_db, scope="function")):
    """A sale the app never saw: an item one of your builds makes, the units and what was paid."""
    from app.services import build_sales
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    type_id, units, price = _int(form.get("type_id")), _int(form.get("units")) or 1, _f(form.get("price"))
    mine = {int(t) for b in planner.started(db) + planner.past(db) for t in ((b.get("plan") or {}).get("sell_units") or {})}
    if type_id not in mine or price <= 0:
        flash(request, "Pick an item one of your builds makes and type what it sold for.", "error")
        return _back()
    build = str(form.get("build", "") or "")
    build_sales.add(db, type_id, units, price, build_id=build if build not in ("", "auto") else None)
    db.commit()
    return _back()


@router.post("/sales/{sid}")
async def change_sale(request: Request, sid: int, db: Session = Depends(get_db, scope="function")):
    """Move a sale to another build (or back to automatic, or off every build), or retype its
    price. An empty price puts the contract's own figure back."""
    from app.services import build_sales
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    build = form.get("build")
    if build is not None:
        build = str(build)
        mine = {b["id"] for b in planner.started(db) + planner.past(db)}
        if build not in ("auto", build_sales.NOT_A_SALE) and build not in mine:
            raise HTTPException(404)
    typed = form.get("price")
    blank = typed is not None and not str(typed).strip()
    if not build_sales.change(db, sid, build=build, price=None if typed is None or blank else _f(typed),
                              reset_price=blank):
        raise HTTPException(404)
    db.commit()
    return _back()


@router.post("/sales/{sid}/remove")
async def remove_sale(request: Request, sid: int, db: Session = Depends(get_db, scope="function")):
    from app.services import build_sales
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    if not build_sales.remove(db, sid):
        raise HTTPException(404)
    db.commit()
    return _back()


# ------------------------------------------------------------------ Reactions

def _f(v, default=0.0) -> float:
    from app.utils import parse_amount
    try:
        x = parse_amount(str(v)) if str(v).strip() else None
    except Exception:  # noqa: BLE001
        x = None
    return float(x) if x is not None else default


def _own_reaction_runs(db: Session, rec: dict) -> dict[int, int]:
    """Reaction runs your own builds still need: the build on your list plus started builds."""
    need: dict[int, int] = {}
    _row, data = _draft(db)
    mine = planner.own(db, data)                      # the list on screen is this started build: count it once
    if data["rows"]:
        data["_reserved"] = planner.held_for(db, data)
        res = mfg.compute(db, data, compare_split=False)
        for st in res.plan.steps:
            if st.recipe.activity == "reaction" and st.row is None:
                need[st.type_id] = need.get(st.type_id, 0) + st.runs
    for t in planner.targets_view(db, pj.settings(db)["targets"]):      # stock you keep on hand
        if t["reaction"] and t["runs"]:
            need[t["type_id"]] = need.get(t["type_id"], 0) + t["runs"]
    for b in planner.started(db):
        if mine is not None and b["id"] == mine["id"]:
            continue
        have = planner.installed(b)
        for t, d in b["steps"].items():
            r = rec.get(int(t))
            left = d["runs"] - have.get(t, 0)
            if r is not None and r.activity == "reaction" and left > 0 and not b["done"]:
                need[int(t)] = need.get(int(t), 0) + left
    return need


@router.post("/targets/build")
async def build_targets(request: Request, db: Session = Depends(get_db, scope="function")):
    """Stock to keep: put what is short of it on the build list, one line per item you can
    make (reactions in whole runs). What you cannot make stays for the buy list."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row, data = _draft(db)
    rec = mfg.recipes(db)
    listed = {r["type_id"] for r in data["rows"]}
    added = 0
    for t in planner.targets_view(db, pj.settings(db)["targets"]):
        if not t["short"] or t["type_id"] not in rec or t["type_id"] in listed:
            continue
        units = t["runs"] * t["per_run"] if t["reaction"] else t["short"]
        mfg.new_row(db, data, t["type_id"], units)
        added += 1
    if added and not too_big(request, db, data):
        mfg.save_project_data(row, data)
        db.commit()
        flash(request, f"Added {added} item{'s' if added != 1 else ''} you are short of to the build list.")
    elif not added:
        flash(request, "Nothing you can make is short of what you keep.")
    return _back(request=request)


@router.post("/targets")
async def set_targets(request: Request, db: Session = Depends(get_db, scope="function")):
    """Items to keep on hand. A pasted list ("Item name 20" per line) is added to what is there;
    one item with keep 0 is dropped."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    targets = dict(pj.settings(db)["targets"])
    if form.get("type_id"):
        tid, keep = _int(form.get("type_id")), int(_f(form.get("keep")))
        if not tid:
            raise HTTPException(400)
        if keep > 0:
            targets[str(tid)] = keep
        else:
            targets.pop(str(tid), None)
    else:
        got, bad = planner.parse_targets(db, str(form.get("text", "")))
        targets.update({str(t): n for t, n in got.items()})
        if bad:
            flash(request, "Not a buildable item with a number: " + "; ".join(bad[:5]), "error")
    pj.save_settings(db, {"targets": {t: n for t, n in targets.items() if n > 0}})
    db.commit()
    return _back()


def _line_view(ctx, ln: dict, fuel: set[int]) -> dict:
    j = ln["job"]
    return {**ln, "name": j.name, "type_id": j.type_id, "runs": j.runs, "days": j.days, "mode": j.mode,
            "route": j.route, "kinds": j.kinds(fuel), "per_slot_day": j.per_slot_day(), "where": j.where,
            "takes": [[ctx.names.get(t, str(t)), f"{q * ln['n']:,.0f}", ""] for t, q in sorted(
                (j.chain_takes if j.mode == "chain" and j.chain_takes else j.takes).items(),
                key=lambda kv: -kv[1] * ctx.price.get(kv[0], 0))[:8]]}


@router.get("/reactions")
async def reactions_page(request: Request, db: Session = Depends(get_db, scope="function")):
    loop = asyncio.get_running_loop()
    return await run_in_threadpool(_reactions_page, loop, request, db)


def _reactions_page(loop, request: Request, db: Session):
    st = sde.status(db)
    ps = pj.settings(db)
    s = mfg.settings(db)
    hubs = [h.name for h in mfg.hub_systems(db) if h.name not in (s.get("super_hubs") or [])]
    hub = ps.get("rx_hub") if ps.get("rx_hub") in hubs else s["reaction_hub"]
    ctx_page = {"tab": "reactions", "ps": ps, "s": s, "sde": st, "hub": hub, "hubs": hubs}
    if not st.get("blueprints"):
        return render(request, "planner_reactions.html", **ctx_page)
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
        "rows": rows, "pools": [{"label": l, "runs": r, "plan": p, "lines": [_line_view(ctx, ln, fuel) for ln in p["lines"]],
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
    return render(request, "planner_reactions.html", **ctx_page)


@router.post("/settings")
async def save_planner_settings(request: Request, db: Session = Depends(get_db, scope="function")):
    """Only the fields a form sends are changed."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    vals: dict = {}
    for k in ("rx_slots", "rx_runs", "rx_slots_other", "rx_runs_other", "rx_max_inputs", "win_slots", "win_me", "win_te",
              "find_me", "find_te"):
        if k in form and _int(form.get(k)) is not None:
            vals[k] = max(0, min(_int(form.get(k)), 100_000))
    for k in ("rx_budget", "win_budget"):
        if k in form:
            vals[k] = max(0.0, _f(form.get(k)))
    for k, lo, hi in (("vol_share", 0.1, 100.0), ("win_days", 1.0, 60.0)):
        if k in form and _f(form.get(k), -1) > 0:
            vals[k] = max(lo, min(_f(form.get(k)), hi))
    if form.get("rx_mode") in ("auto", "buy", "chain"):
        vals["rx_mode"] = form.get("rx_mode")
    if "win_groups" in form:
        vals["win_groups"] = [g for g in form.getlist("win_groups") if g][:40]
    if "find_group" in form:
        vals["find_group"] = str(form.get("find_group"))[:80]
    if "win_hub" in form:
        vals["win_hub"] = str(form.get("win_hub"))[:40]
    if "rx_hub" in form:
        vals["rx_hub"] = str(form.get("rx_hub"))[:40]
    for k in ("rx_runs", "rx_runs_other"):
        if k in vals:
            vals[k] = max(1, vals[k])
    pj.save_settings(db, vals)
    db.commit()
    return _back(str(form.get("back", "")) if form.get("back") in ("reactions", "window", "finder") else "")


@router.post("/cap")
async def set_cap(request: Request, db: Session = Depends(get_db, scope="function")):
    """How many of an item corp takes per cycle at JBV (blank: no cap set)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    tid = _int(form.get("type_id"))
    if not tid:
        raise HTTPException(400)
    caps = dict(pj.settings(db)["caps"])
    raw = str(form.get("units", "")).strip()
    if raw == "":
        caps.pop(str(tid), None)
    else:
        caps[str(tid)] = max(0, int(_f(raw)))
    pj.save_settings(db, {"caps": caps})
    db.commit()
    return _back(str(form.get("back", "")) if form.get("back") in ("reactions", "window", "finder") else "")


# ------------------------------------------------------------------ Window and Finder

def _cand_rows(ctx, jobs: list, extra=None) -> list[dict]:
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


@router.get("/window")
async def window_page(request: Request, db: Session = Depends(get_db, scope="function")):
    loop = asyncio.get_running_loop()
    return await run_in_threadpool(_window_page, loop, request, db)


def _window_hub(db: Session, s: dict, ps: dict) -> str:
    names = [h.name for h in mfg.hub_systems(db)]
    for want in (ps.get("win_hub"), *(s.get("planning_hubs") or []), "L-A5XP", s["build_hub"]):
        if want and want in names:
            return want
    return names[0] if names else s["build_hub"]


def _window_page(loop, request: Request, db: Session):
    st = sde.status(db)
    ps = pj.settings(db)
    s = mfg.settings(db)
    hub = _window_hub(db, s, ps)
    page = {"tab": "window", "ps": ps, "s": s, "sde": st, "hub": hub,
            "hubs": [h.name for h in mfg.hub_systems(db) if h.name not in (s.get("super_hubs") or [])]}
    if not st.get("blueprints"):
        return render(request, "planner_window.html", **page)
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
    page.update({"rows": _cand_rows(ctx, jobs), "plan": plan,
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
    return render(request, "planner_window.html", **page)


@router.get("/finder")
async def finder_page(request: Request, db: Session = Depends(get_db, scope="function")):
    loop = asyncio.get_running_loop()
    return await run_in_threadpool(_finder_page, loop, request, db)


def _finder_page(loop, request: Request, db: Session):
    st = sde.status(db)
    ps = pj.settings(db)
    s = mfg.settings(db)
    hub = s["build_hub"]
    page = {"tab": "finder", "ps": ps, "s": s, "sde": st, "hub": hub, "rows": [], "group": ps.get("find_group") or ""}
    if not st.get("blueprints"):
        return render(request, "planner_finder.html", **page)
    page["groups"] = pj.product_groups(db)
    group = page["group"]
    stale: set[int] = set()
    want: list[int] = []
    if group:
        products = pj.group_products(db, [group])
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
        page["rows"] = _cand_rows(ctx, jobs, lambda j: {"t2": mfg.is_t2(ctx.types.get(j.type_id))})
        from datetime import timedelta
        stale = supply.unpriced(db, ids, timedelta(hours=PRICE_MAX_AGE_H))
        want = pj.volumes_wanted(db, products)
    page["pricing"], page["vol_wait"] = bool(stale), len(want)
    db.commit()
    _refresh_prices(loop, stale)
    if want:
        _spawn(loop, lambda: pj.ensure_volumes(want))
    return render(request, "planner_finder.html", **page)
