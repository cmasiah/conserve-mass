"""What the Build page is drawn from: the one set of figures every step shares (context),
what each step adds (step_extras), the builds bar, the tree's model, the projects list and
the Ask the Orchard box. The page code (app/web/routes) only reads the form, calls in here
and renders; nothing here knows about a request."""
from __future__ import annotations



from sqlalchemy.orm import Session

from app.db import utcnow
from app.services import industry, mfg, mfg_handover, mfg_slots, planner, sde
from app.services import planner_jobs as pj
from app.services import mfg_calc as calc
from app.services import mfg_supply as supply
from app.services.background import fetch_home_orders, fetch_once as _fetch_once, refresh_jita as _refresh_prices, spawn
from app.services.build_parts import (build_order as _build_order, job_sheet as _job_sheet, job_spans as _job_spans, picks as _picks,
                                      plan_view as _plan_view, prefer as _prefer, shop_sections as _shop_sections, timed as _timed,
                                      typed_amounts)





from sqlalchemy import select

from app.models import IndustryJob
from app.services import industry as industry_svc



PRICE_MAX_AGE_H = 1                        # Jita prices older than this are fetched again
ORCHARD_ASK_KEY = "build:orchard-ask"      # {account id: {"character_id": n, "contract_to": "an alt corp"}}


def draft_data(db: Session):
    row = mfg.draft(db)
    return row, mfg.project_data(row)


def slot_use_of(res: mfg.Result, db: Session) -> dict:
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


def final_start(slots, finals: set[int]) -> float | None:
    """Seconds until the first job of a final product can be installed, with every job before
    it installed the moment a slot and its parts are there. None when no such job is left."""
    return min((j["start"] for b in (slots.builders if slots else []) for j in b.jobs if j["type_id"] in finals), default=None)


def wave_rows(res: mfg.Result, order: list[list[dict]], slots=None) -> list[dict]:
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
            # how the runs are cut into jobs: [[jobs, runs each], ...], the biggest first
            split = [[sum(1 for st in sts for r in st.jobs if r == size), size] for size in sizes]
            rows.append({**it, "split": split, "takes": takes, "big": sizes[0] if sizes else 0,
                         "made": sum(st.runs * st.recipe.units_per_run for st in sts),
                         "fee": sum(st.fee.total for st in sts if st.fee)})        # (for what a wave ties up, on Sell)
        out.append({"n": n, "rows": rows, "seconds": seconds,
                    "jobs": sum(r["jobs"] for r in rows)})
    return out


def gate_of(res: mfg.Result, handover: dict, shop: list[dict]) -> dict:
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


def price_note_of(res: mfg.Result, stale: set[int], deep: set[int], now) -> dict:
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


def context(loop, db: Session, extra: dict | None = None, more=None, lean: bool = False,
              fetch: bool = True, as_build: dict | None = None) -> dict:
    """Everything a page about the build on your list is drawn from: the Build page's steps
    and Home's "Needs you" list. more(db, ctx): adds what only one page needs,
    once the build is costed. lean: the page draws neither the tree's tiles nor the hub
    comparison, so they are not worked out (no "model", "plan_view", "elsewhere" or
    "hub_plans" for it). fetch=False: nothing is asked of Jita or ESI in the background; the
    page shows what is already kept (Home reloads itself, and must not keep prices fetching).
    as_build: cost this committed build instead of the list on screen, exactly as its own
    steps would (its list, its typed amounts, what older builds hold back from it): what
    "All builds" adds up (all_builds)."""
    from app import timing
    lap = timing.laps()                 # where this page's time goes (Server-Timing header)
    s = mfg.settings(db)
    st = sde.status(db)
    row, data = draft_data(db)
    if planner.observe(db):
        db.commit()
    builds = planner.started(db)
    mine = planner.own(db, data)                      # the committed build this list shows, if any
    on_screen = (mine, data)                          # (what the builds bar marks)
    if as_build is not None and not (mine and mine["id"] == as_build["id"]):
        # another build than the one on screen: the very list a click on its chip puts on the steps
        data = {"rows": [], "buy": [], "overrides": {}, **planner.list_of(as_build), "build_id": as_build["id"]}
        mine = as_build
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
           # the same, difference by difference: what Update takes, and (turned round) what Discard puts back
           "mine_changes": planner.changes(db, mine["list"], data) if mine and planner.pending(mine, data) else [],
           "mine_back": planner.changes(db, data, mine["list"]) if mine and planner.pending(mine, data) else [],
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
        data.update(planner.holds(db, data))           # this page only: never saved with the build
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
    ctx["bought_for"] = bought_for(mine, act[mine["id"]]) if mine else None
    ctx["bar"] = builds_bar(db, builds, on_screen[0], on_screen[1], act)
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
            return sl, slot_use_of(res, db), wave_rows(res, _build_order(res), sl), _job_sheet(res, sl)
        slots, ctx["slot_use"], ctx["waves"], ctx["job_sheet"] = mfg.kept_part(kept, "slots", slot_parts)
        ctx["slots"] = slots
        ctx["wave_bars"] = wave_bars(db, res, data, rec, ctx["waves"])
        ctx["final_start"] = final_start(slots, {r["type_id"] for r in data["rows"]})
        lap("slots")
        pct = float(s.get("buy_buffer_pct", 15) or 0)

        def gate_parts():
            grp = supply.groups_for(db, set(res.plan.buy))
            cat_of = {t: (res.price_detail.get(t) or {}).get("category") for t in res.plan.buy}
            worked = {t: mfg.buffered(n, pct, supply.round_rule(cat_of[t], grp.get(t))) for t, n in res.plan.buy.items()}
            buffered = typed_amounts(data, worked)            # an amount typed on the Buy step wins
            shop = _shop_sections(res, buffered, cat_of)
            hand = mfg_handover.plan(db, res, slots)
            return worked, buffered, shop, hand, gate_of(res, hand, shop)
        worked, buffered, shop, hand, ctx["gate"] = mfg.kept_part(kept, "gate", gate_parts)
        ctx["buy_worked"] = worked
        # What the extra % and the rounding really add to each item, against what the build needs.
        ctx["buy_extra"] = {t: {"need": n, "buy": buffered[t], "pct": (buffered[t] - n) / n * 100}
                            for t, n in res.plan.buy.items() if n > 0}
        ctx["buffer_pct"] = pct
        ctx["shopping"] = "\n\n".join(sec["text"] for sec in shop)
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
            # The tree is drawn from one model: what every tile says ("m" on a tile).
            hub_cmp = {c["type_id"]: c for c in cmp_rows}
            view = ctx["plan_view"] = _plan_view(res, slots, _build_order(res), hub_cmp, rec, _picks(data, s))
            model = ctx["model"] = plan_model(db, s, res, data, rec, view, hub_cmp, tree, ctx.get("waves"))
            for t in [x for lv in tree["levels"] for x in lv] + tree["buys"]:
                t["m"] = model["tiles"][t["key"]]
        units: dict[int, int] = {}
        for r in data["rows"]:
            units[r["type_id"]] = units.get(r["type_id"], 0) + r["units"]
        # what the Plan step draws
        ctx.update(units=units, fountain_saves=sum(f["saves"] for f in res.fountain_bought or []),
                   jobs_n=sum(len(x.jobs) for x in res.plan.steps), made_n=len({x.type_id for x in res.plan.steps}))
        # What you moved, and what each move saves: the change if that one item went back.
        ctx["moved"] = []
        cmp = {} if lean else hub_cmp
        for t, sid in (res.build_in or {}).items():
            if t in (res.auto_in or set()):
                continue
            c = cmp.get(t) or {}
            back = c.get("home") if c.get("moved") else None
            at = next((x for x in c.get("options", []) if x["current"]), None) or {}      # what it carries where it is now
            ctx["moved"].append({
                "type_id": t, "name": res.names.get(t, str(t)), "hub": hub_names.get(sid, "?"), "runs": c.get("runs"), "known": bool(back), "done": bool(c.get("done")),
                "jobs": back["delta"] if back else None, "haul": back["haul"] if back else None,
                "m3": at.get("haul_m3", 0), "trips": at.get("haul_trips", 0), "save": back["net"] if back else None})
        ctx["moved"].sort(key=lambda m: (-(m["save"] or 0), m["name"]))
        ctx["hub_names"] = {h.system_id: h.name for h in mfg.hub_systems(db)}
        lap("model")
        from datetime import timedelta
        stale = supply.unpriced(db, res.all_ids, timedelta(hours=PRICE_MAX_AGE_H))
        deep = supply.depth_wanted(db, set(res.before.need) | set(res.plan.buy), s)
        ctx["pricing"] = bool(stale or deep)
        ctx["price_note"] = price_note_of(res, stale, deep, ctx["now"])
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


def bought_for(b: dict, a: dict) -> dict:
    """The Buy step's line on what was bought for the committed build on screen: since when
    purchases count (beside the day it was committed), how much came from the market and by
    contract so far, and what the plan priced those purchases at."""
    try:
        when = planner._opened(b)
    except (KeyError, ValueError):
        when = None
    return {"name": b["name"], "since": when, "at": str(b.get("at") or ""),
            "planned": (b.get("plan") or {}).get("buy") or 0.0,
            "market": (a.get("bought") or 0.0) - (a.get("bought_contract") or 0.0),
            "market_units": (a.get("bought_units") or 0) - (a.get("bought_contract_units") or 0),
            "contract": a.get("bought_contract") or 0.0, "contract_units": a.get("bought_contract_units") or 0}


def holds_text(db: Session, rows: list, limit: int = 2) -> str:
    """A list in a few words: "5 × Charon · 2 × Naglfar · +1 more"."""
    units: dict[int, int] = {}
    for r in rows or []:
        units[int(r["type_id"])] = units.get(int(r["type_id"]), 0) + int(r.get("units") or 0)
    names = mfg.names(db, set(units)) if units else {}
    shown = " · ".join(f"{n:,} × {names.get(t) or t}" for t, n in list(units.items())[:limit])
    return shown + (f" · +{len(units) - limit} more" if len(units) > limit else "")


def list_lines(db: Session, rows: list, limit: int = 12) -> list[list]:
    """A list as hover rows: [product, how many, ""], and one row for what does not fit."""
    units: dict[int, int] = {}
    for r in rows or []:
        units[int(r["type_id"])] = units.get(int(r["type_id"]), 0) + int(r.get("units") or 0)
    names = mfg.names(db, set(units)) if units else {}
    out = [[names.get(t) or str(t), f"{n:,}", ""] for t, n in list(units.items())[:limit]]
    return out + ([["More", str(len(units) - limit), "products"]] if len(units) > limit else [])


def builds_bar(db: Session, builds: list[dict], mine: dict | None, data: dict, act: dict | None = None) -> dict:
    """The switcher over every step: each committed build (the one on screen marked, how far
    it is, what it really cost so far (act: planner.actuals) and whether it has changes
    waiting for Update), and the plan: on screen, set aside, or none."""
    aside = planner.parked(db)
    chips = []
    for b in builds:
        p, here = planner.progress(b), mine is not None and b["id"] == mine["id"]
        work = data if here else b.get("work")            # its list with changes it has not taken yet
        waiting = bool(b.get("work")) or (here and planner.pending(b, data))
        chips.append({"id": b["id"], "name": b["name"], "pct": p["pct"], "done": b["done"], "here": here, "waiting": waiting,
                      "at": b.get("at"), "installed": p["installed"], "runs": p["runs"],
                      "a": (act or {}).get(b["id"]), "held": len(planner.held_by(b)), "plan": b.get("plan") or {},
                      "changes": len(planner.changes(db, b.get("list"), work)) if waiting and b.get("list") and work else 0,
                      "holds": holds_text(db, planner.list_of(b).get("rows"), 3), "lines": list_lines(db, planner.list_of(b).get("rows"))})
    here = mine is None and bool(data["rows"])        # an empty list is not a plan yet: one set aside can come back
    rows = data["rows"] if here else (aside or {}).get("rows") or []
    return {"builds": chips, "plan": {"here": here, "empty": not rows, "holds": holds_text(db, rows), "lines": list_lines(db, rows),
                                      "blank": mine is None and not data["rows"]}}


def plan_model(db: Session, s: dict, res: mfg.Result, data: dict, rec: dict, view: dict, hub_cmp: dict,
                tree: dict | None = None, waves: list[dict] | None = None) -> dict:
    """What the tree is drawn from: every item once (planner.merged_tree), with what each
    one takes of its inputs, where it stands (planner.says: words, bar and hover card), and
    the choices that can be set on it."""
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
    # hubs an item cannot be moved to: the supers' hub takes supers and titans only
    sup_hubs = {h.system_id for h in mfg.hub_systems(db) if h.name in (s.get("super_hubs") or [])}
    groups = supply.groups_for(db, {x["type_id"] for x in every}) if sup_hubs else {}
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
            "qty": t["qty"], "have": t["have"], "used": t["used"], "short": t["short"], "more": t["more"], "ready": t["ready"],
            "spare": (t.get("spare") or {}).get("how"), "spare_isk": (t.get("spare") or {}).get("isk"),
            "coming": int(res.plan.from_jobs.get(tid, 0)) if t["kind"] != "final" else t.get("coming", 0),
            # ...of them, what an older build makes on top of its own need ("How many")
            "lent": min(int(res.plan.from_jobs.get(tid, 0)), int((data.get("_spare") or {}).get(tid, 0))) if t["kind"] != "final" else 0,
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
                      "sup": o["system_id"] in sup_hubs and groups.get(tid) not in mfg.SUPER_GROUPS,
                      "haul": o["haul"], "net": o["net"], "m3": o["haul_m3"], "trips": o["haul_trips"],
                      "idx": ix[0], "no_idx": ix[1] == "missing"}      # no index known: not "0.00%"
                     for o in (hub["options"] if hub else [])
                     for ix in [mfg.cost_index(db, o["system_id"], act)]]}
    times = job_times(db, res, data, tiles, rec)
    below = planner.work_below(tiles)
    wave = {r["type_id"]: w["n"] for w in reversed(waves or []) for r in w["rows"]}        # the first wave an item is in
    for key, t in tiles.items():
        t["wave"] = wave.get(t["id"]) if t["kind"] != "buy" and t["short"] else None
        t["below"] = below.get(key)
        t["run"] = times.get(key)
        t.update(planner.says(t))
    return {"finals": [t["key"] for t in tree["levels"][0]], "tiles": tiles}


def job_times(db: Session, res: mfg.Result, data: dict, tiles: dict[str, dict], rec: dict) -> dict[str, list[list[int]]]:
    """When the jobs a tile waits for started and end: {tile: [[start, end], ...]} in epoch
    seconds, soonest first and only as many jobs as its need takes. The page works out the
    percentage, the countdown and the local time itself, so none of them can go stale."""
    waits = {k: t for k, t in tiles.items() if t["coming"] > 0}
    if not waits:
        return {}
    lent = {int(j) for j in data.get("_reserved_jobs") or {}}          # older builds' jobs
    mine = {int(j) for j in (planner.own(db, data) or {}).get("seen", {})}
    free = {j.job_id for jobs in res.jobs_running.values() for j in jobs}
    by_type: dict[int, list] = {}
    for j in db.scalars(select(IndustryJob).where(IndustryJob.product_type_id.in_({t["id"] for t in waits.values()}),
                                                  IndustryJob.status.in_(supply.RUNNING)).order_by(IndustryJob.end_date)):
        by_type.setdefault(j.product_type_id, []).append(j)
    out = {}
    for key, t in waits.items():
        ids = mine if t["kind"] == "final" else free | lent if t["lent"] else free
        per, got, span = rec[t["id"]].units_per_run if t["id"] in rec else 1, 0, []
        for j in by_type.get(t["id"], ()):
            if j.job_id in ids and got < t["coming"]:
                got += (j.runs or 0) * per
                span.append([int(j.start_date.timestamp()), int(j.end_date.timestamp())])
        if span:
            out[key] = span
    return out


def wave_bars(db: Session, res: mfg.Result, data: dict, rec: dict, waves: list[dict]) -> list[dict]:
    """The WHOLE build's waves, for the gauge on the Build card: each {len (its longest job),
    done, left (shares of its work), n (the wave its open jobs are in now, for the colour), run
    (share in running jobs), spans ([[start, end], ...] of those, so the page moves them itself)}.
    What is in stock, delivered, or no longer needed is done."""
    steps: dict[int, list] = {}
    for st in res.before.steps:
        steps.setdefault(st.type_id, []).append(st)
    level: dict[int, int] = {}

    def deep(t: int, seen: frozenset = frozenset()) -> int:
        if t not in level:
            level[t] = 1 + max((deep(m, seen | {t}) for st in steps[t] for m in st.materials if m in steps and m not in seen and m != t), default=0)
        return level[t]
    left: dict[int, int] = {}
    for st in res.plan.steps:
        left[st.type_id] = left.get(st.type_id, 0) + st.runs
    tops = {int(r["type_id"]) for r in data["rows"]}
    spare = data.get("_spare") or {}
    spans = job_times(db, res, data, {str(t): {"id": t, "coming": n, "kind": "final" if t in tops else "made", "lent": int(spare.get(t, 0) or 0)}
                                      for t, n in res.plan.from_jobs.items() if n > 0}, rec)
    at = {r["type_id"]: w["n"] for w in reversed(waves or []) for r in w["rows"]}
    out: dict[int, dict] = {}
    for t, sts in steps.items():
        w = out.setdefault(deep(t), {"len": 1.0, "all": 0.0, "run": 0.0, "left": 0.0, "n": 0, "spans": []})
        runs, secs = sum(st.runs for st in sts) or 1, sts[0].recipe.time or 1
        todo = min(runs, left.get(t, 0))
        going = min(runs - todo, res.plan.from_jobs.get(t, 0) / (sts[0].recipe.units_per_run or 1)) if str(t) in spans else 0
        w["len"] = max(w["len"], secs * max((r for st in sts for r in st.jobs), default=1))
        w["all"] += runs * secs
        w["left"] += todo * secs
        w["run"] += going * secs
        if todo and at.get(t):
            w["n"] = min(w["n"] or at[t], at[t])
        w["spans"] += spans.get(str(t), [])
    return [{"len": w["len"], "left": w["left"] / w["all"], "run": w["run"] / w["all"], "done": max(0.0, 1 - (w["left"] + w["run"]) / w["all"]),
             "n": w["n"] or 1, "spans": sorted(w["spans"])[:60]} for _k, w in sorted(out.items())]


def own_reaction_runs(db: Session, rec: dict) -> dict[int, int]:
    """Reaction runs your own builds still need: the build on your list plus started builds."""
    need: dict[int, int] = {}
    _row, data = draft_data(db)
    mine = planner.own(db, data)                      # the list on screen is this started build: count it once
    if data["rows"]:
        data.update(planner.holds(db, data))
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


def settings_context(db: Session) -> dict:
    """What the Settings page shows: data freshness, the defaults, how things are priced and
    sold, and every hub with its structures."""
    from app.services import mfg, mfg_calc as calc, mfg_supply as supply, sde
    from app.services.build_parts import price_ctx as _price_ctx
    s = mfg.settings(db)
    hubs = mfg.hub_systems(db)
    ctx = {"s": s, "sde": sde.status(db), "public": mfg.public_status(db), "now": utcnow(), "calc": calc,
           "families": mfg.MFG_FAMILIES, "rfamilies": mfg.REACTION_FAMILIES, "hubs": hubs}
    ctx.update(_price_ctx(db, mfg.project_data(mfg.draft(db))))
    ctx["home_market_name"] = supply.home_market(db, s)[1]
    db.commit()
    rows = [{"system": h, "structures": mfg.structures(db, h.system_id), "candidates": mfg.candidates(db, h.system_id),
             "index": {a: mfg.cost_index(db, h.system_id, a) for a in ("manufacturing", "reaction")}} for h in hubs]
    ctx["hub_rows"] = rows
    ctx["kinds"] = {r.structure_id: mfg.structure_kind(db, r) for h in rows for r in h["structures"]}
    ctx["structure_families"] = {r.structure_id: mfg.families(r) for h in rows for r in h["structures"]}
    return ctx


def saved_projects(db: Session) -> list:
    from app.models import MfgProject
    from app.services import owner
    return list(db.scalars(select(MfgProject).where(MfgProject.is_draft.is_(False), MfgProject.owner_id == owner.current())
                           .order_by(MfgProject.updated_at.desc())))


def projects_view(db: Session, data: dict, projects: list) -> dict:
    """What the Projects drawer shows: the list as it stands (what it holds, the saved project
    it came from, and whether it has changed since), and every saved project with what it
    holds. {current: {...}, rows: [...]}."""
    from app.services import mfg
    from app.services.build_parts import same_build
    saved = [(p, mfg.project_data(p)) for p in projects]
    ids = {r["type_id"] for r in data.get("rows") or []} | {r["type_id"] for _p, d in saved for r in d.get("rows") or []}
    names = mfg.names(db, ids) if ids else {}

    def holds(rows: list) -> list[tuple[str, int]]:
        units: dict[int, int] = {}
        for r in rows or []:
            units[r["type_id"]] = units.get(r["type_id"], 0) + int(r.get("units") or 0)
        return [(names.get(t) or str(t), n) for t, n in units.items()]

    def words(lines: list[tuple[str, int]]) -> str:
        shown = " · ".join(f"{n:,} × {name}" for name, n in lines[:4])
        return shown + (f" · +{len(lines) - 4} more" if len(lines) > 4 else "")
    src = next(((p, d) for p, d in saved if p.id == data.get("project_id")), None)
    changed = bool(src) and not same_build(data, src[1])

    def delta(lines: list[tuple[str, int]], same: bool) -> list[list[str]]:
        """What updating a project with the list changes in it, product by product (hover rows)."""
        was, to = dict(lines), dict(now)
        out = [[n, f"{was.get(n, 0):,} → {to.get(n, 0):,}", ""] for n in dict.fromkeys([*was, *to]) if was.get(n, 0) != to.get(n, 0)]
        return out[:14] or ([] if same else [["Choices", "differ", ""]])
    now = holds(data.get("rows"))
    rows = [{"id": p.id, "name": p.name, "saved": p.updated_at, "lines": holds(d.get("rows")),
             "holds": words(holds(d.get("rows"))) or "Empty", "current": bool(src) and p.id == src[0].id,
             "same": same_build(data, d), "delta": delta(holds(d.get("rows")), same_build(data, d))} for p, d in saved]
    from app.services import planner
    return {"current": {"lines": now, "empty": not now, "source": {"id": src[0].id, "name": src[0].name} if src else None,
                        "changed": changed, "unsaved": bool(now) and (src is None or changed),
                        # what differs from the project it came from, difference by difference
                        "changes": planner.changes(db, src[1], data) if changed else []},
            "rows": rows}


def step_extras(db: Session, ctx: dict, step: str) -> None:
    """What one step shows that the others do not: only worked out on that step."""
    from app.services import mfg
    ctx["projects"] = saved_projects(db)
    res, data = ctx.get("res"), ctx.get("data") or {}
    ctx["proj"] = projects_view(db, data, ctx["projects"])     # the Projects pop-up opens from the builds bar on every step
    if not res:
        return
    if step == "plan":
        ctx["advice"] = mfg.build_or_buy(db, res, data)
    if step == "blueprints":
        ctx["orchard_ask"] = orchard_ask(db)
    if step in ("plan", "blueprints"):   # the copies and invention to run first, and how long they take
        from app.services import science_plan
        ctx["science"] = science_plan.plan(db, res)                           # who asks, and where the copies go
    if step == "buy":
        ids = {t for t, n in res.plan.buy.items() if n > 0}
        ids |= {o["compressed"] for o in res.gas if o.get("use")} if res.gas else set()
        ctx["quotes"] = supply.quotes(db, ctx["s"], ids)
        ctx["other_hubs"] = mfg.other_hubs(db, res)                    # from what was last asked for: no fetch here
    if step == "build":
        cards = {c["id"]: c for c in (ctx.get("plan_view") or {}).get("cards") or []}
        ctx["people"] = [dict(p, card=cards.get(p["id"])) for p in needs_you(db)["people"]]
        ctx["left_out"] = set(data.get("slot_off") or [])
        ctx["who_groups"] = [g for g in (ctx.get("plan_view") or {}).get("groups") or [] if g["who"]]
    if step == "sell":
        from app.services import planner
        ctx["tied"] = planner.tied_up(res, ctx.get("waves") or [], ctx["ladder"]["profit"])
    if step == "sell" and ctx.get("whatif"):
        from app.services.build_parts import scale_check
        ctx["what_ifs"] = mfg.what_ifs(db, data)       # four costings: only when asked for
        ctx["scale"] = scale_check(db, data)           # and the build twice over: what two save over 2 x one


def needs_you(db: Session) -> dict:
    """Jobs and slots across every character: what is ready to deliver, what ends next, and
    who has a free slot. {ready, running, next_end, people: [{name, id, slots: {category:
    (used, capacity)}, free}], free: {category: n}}."""
    now = utcnow()
    jobs = db.scalars(select(IndustryJob)).all()

    def ended(j):
        end = j.end_date if j.end_date.tzinfo else j.end_date.replace(tzinfo=now.tzinfo)
        return j.status == "ready" or end <= now
    ready = [j for j in jobs if ended(j)]
    running = [j for j in jobs if not ended(j)]
    people, free = [], {}
    for r in industry_svc.character_overview(db):
        if not r.has_skills:
            continue
        slots = {c: (r.used.get(c, 0), n) for c, n in r.capacity.items() if n}
        for c in slots:
            free[c] = free.get(c, 0) + r.free(c)
        people.append({"name": r.character.name, "id": r.character.character_id, "slots": slots,
                       "free": sum(r.free(c) for c in slots)})
    people.sort(key=lambda x: (-x["free"], x["name"]))
    return {"ready": len(ready), "running": len(running),
            "next_end": min((j.end_date for j in running), default=None), "people": people, "free": free}


def my_characters(db: Session) -> list:
    """This account's characters, its main first, then by name."""
    from app.models import Account, Character
    from app.services import owner
    acct = db.get(Account, owner.current()) if owner.current() else None
    main = acct.main_character_id if acct else None
    chars = list(db.scalars(select(Character).where(Character.account_id == owner.current())))
    return sorted(chars, key=lambda c: (c.character_id != main, (c.name or "").lower()))


def orchard_askers(db: Session) -> tuple[list, str, int]:
    """(this account's characters that may ask the Orchard, the Orchard corporation's name,
    how many of the account's characters are left out). Only members of the corporation the
    Orchard is for can place a request, exactly as on its own website; where the copies are
    contracted to is typed separately. With no corporation chosen yet, nobody is left out."""
    from app.services import orchard
    corp_id, corp_name = orchard.corp(db)
    mine = my_characters(db)
    ok = [c for c in mine if corp_id is None or c.corporation_id == corp_id]
    return ok, corp_name, len(mine) - len(ok)


def orchard_ask(db: Session) -> dict:
    """What the "Ask the Orchard" pop-up shows: the characters this account can ask as (those
    in the Orchard's corporation), the one it asked as last time (None until it has chosen
    one), the alt corp the copies went to last time, and the Orchard website's address (''
    when the site is not set up)."""
    from app.config import get_settings
    from app.models import Account
    from app.services import owner
    from app.services.jump import _get_json
    acct = db.get(Account, owner.current()) if owner.current() else None
    main = acct.main_character_id if acct else None
    chars, corp_name, left_out = orchard_askers(db)
    saved = (_get_json(db, ORCHARD_ASK_KEY, {}) or {}).get(owner.current()) or {}
    picked = next((c for c in chars if c.character_id == saved.get("character_id")), None)
    if picked is None and len(chars) == 1:
        picked = chars[0]                  # only one can ask: nothing to choose
    cfg = get_settings()
    return {"chars": [{"id": c.character_id, "name": c.name, "main": c.character_id == main} for c in chars],
            "picked": {"id": picked.character_id, "name": picked.name} if picked else None,
            "contract_to": str(saved.get("contract_to") or ""),
            "corp": corp_name, "left_out": left_out,
            "site": cfg.orchard_root if cfg.orchard_ready else ""}


def end_build(db: Session, bid: str, keep: bool) -> str | None:
    """Finish a committed build (keep: it moves to the past builds) or drop it (you backed out:
    nothing is kept of it). Its name, or None when there is no such build. When it was the
    build on screen, the steps do not go on showing it: finished, the plan set aside comes back
    (else an empty list, your choices kept); dropped, its list is a plan again (or a saved
    project, when a plan is already set aside, which then comes back)."""
    import json

    from app.models import MfgProject
    from app.services import owner
    from app.services.build_parts import BUILD_KEYS
    row, data = draft_data(db)
    on_screen = data.get("build_id") == bid
    ended = next((b for b in planner.started(db) if b["id"] == bid), None)
    if ended is None or not planner.finish(db, bid, keep=keep):
        return None
    aside = planner.parked(db)
    if on_screen and not keep and aside is None:
        mfg.save_project_data(row, planner.clean(data))
    elif on_screen:
        if not keep:
            now = utcnow()
            db.add(MfgProject(name=f"{ended['name']} (dropped)"[:120], owner_id=owner.current(),
                              data=json.dumps(planner.clean(data)), created_at=now, updated_at=now))
        new = aside
        planner.park(db, None)
        if new is None:
            new = {k: v for k, v in planner.clean(data).items() if k not in BUILD_KEYS}
            new.update(rows=[], buy=[], overrides={})
        mfg.save_project_data(row, new)
    return ended["name"]


def all_builds(loop, db: Session, fetch: bool = True) -> dict:
    """"All builds": what every running committed build has to buy, haul and get blueprints
    for, ADDED UP. Each build is costed exactly as on its own steps (context(as_build=...):
    the same list, typed amounts, extra %, holds), and the figures are summed line by line, so
    the shopping list is what copying each build's list in turn and pasting them together
    gives. -> the page's context, with "all": {builds, buy, bps, haul}."""
    ctx = context(loop, db, lean=True, fetch=fetch)           # the bar, settings and the list on screen
    builds = planner.started(db)
    here = ctx.get("mine")
    per = [(b, ctx if here and here["id"] == b["id"] else context(loop, db, lean=True, fetch=False, as_build=b)) for b in builds]
    n = len(per)
    ids: dict[str, int] = {}                                   # item name -> type id (for the icons)
    sections: dict[str, dict] = {}
    bps: dict[int, dict] = {}
    hauls: dict[str, dict[tuple, dict]] = {"hauls": {}, "moves": {}, "later": {}}
    no_haul: list[dict] = []
    for i, (b, c) in enumerate(per):
        res, gate = c.get("res"), c.get("gate")
        if not res or not gate:
            continue
        ids.update({name: t for t, name in res.names.items()})
        for sec in gate["shop"]:                               # the very lines its "Copy list" copies
            s2 = sections.setdefault(sec["key"], {"key": sec["key"], "label": sec["label"], "isk": 0.0, "rows": {}})
            s2["isk"] += sec["isk"]
            for line in sec["text"].splitlines():
                name, _sp, qty = line.rpartition(" ")
                if name and qty.isdigit():
                    s2["rows"].setdefault(name, [0] * n)[i] += int(qty)
        for d in res.coverage:
            if d.get("short_runs") and d["activity"] == "manufacturing":
                r = bps.setdefault(d["blueprint_type_id"], {"type_id": d["products"][0], "name": res.names.get(d["products"][0], ""),
                                                            "runs": [0] * n, "copies": [0] * n})
                r["runs"][i] += d["short_runs"]
                r["copies"][i] += d.get("short_jobs") or 0
        for kind in ("hauls", "moves", "later"):
            for h in gate[kind]:
                key = ((h.get("system"), h.get("from_label"), h.get("to_label"), h.get("site_label")) if kind == "moves"
                       else (h.get("ship"), h.get("label"), h.get("to_label"), h.get("how")))
                m = hauls[kind].get(key)
                if m is None:
                    m = hauls[kind][key] = {**h, "items": [], "builds": [], "m3": 0.0, "value": 0.0, "fuel_isk": 0.0}
                elif m.get("leg"):
                    m["leg"] = None                            # trips and pilot are one build's: not said for several
                m["builds"].append(i + 1)
                m["m3"] += h.get("m3") or 0.0
                m["value"] += h.get("value") or 0.0
                m["fuel_isk"] += h.get("fuel_isk") or 0.0
                for it in h["items"]:
                    same = next((x for x in m["items"] if x["type_id"] == it["type_id"]), None)
                    if same is None:
                        m["items"].append({**it, "for": list(it.get("for") or [])})
                    else:
                        same["qty"] += it["qty"]
                        same["value"] = (same.get("value") or 0) + (it.get("value") or 0)
                        same["m3"] = (same.get("m3") or 0) + (it.get("m3") or 0)
                        same["for"] += [f for f in it.get("for") or [] if f not in same["for"]]
        no_haul += [dict(x, builds=[i + 1]) for x in res.no_haul or []]
    stock: dict[int, int] = {}
    for _b, c in per:
        for t, have in (c["res"].stock if c.get("res") else {}).items():
            stock[t] = max(stock.get(t, 0), have)              # (one and the same hangar for every build)
    order = {"fountain": -1, **{k: j for j, (k, _l) in enumerate(supply.CATEGORIES)}}
    buy_secs = []
    for sec in sorted(sections.values(), key=lambda x: order.get(x["key"], 99)):
        rows = [{"name": name, "type_id": ids.get(name), "per": per_b, "total": sum(per_b), "have": stock.get(ids.get(name), 0)} for name, per_b in sorted(sec["rows"].items())]
        buy_secs.append({**sec, "rows": rows, "n": len(rows), "text": "\n".join(f"{r['name']} {r['total']}" for r in rows)})
    bought = {r["type_id"] for sec in buy_secs for r in sec["rows"] if r["type_id"]}
    from app.services import market as market_svc
    if fetch and market_svc.queue_home_depth(db, bought, ctx["s"]):       # the other builds' items in the home market too
        spawn(loop, market_svc.refresh_home_depth_due)
    bp_rows = sorted(({**r, "run_total": sum(r["runs"]), "copy_total": sum(r["copies"])} for r in bps.values()), key=lambda r: r["name"])
    ctx["all"] = {
        "builds": [{"n": i + 1, "id": b["id"], "name": b["name"]} for i, (b, _c) in enumerate(per)],
        "buy": {"sections": buy_secs, "n": sum(s2["n"] for s2 in buy_secs), "isk": sum(s2["isk"] for s2 in buy_secs),
                "quotes": supply.quotes(db, ctx["s"], bought), "text": "\n\n".join(s2["text"] for s2 in buy_secs)},
        "bps": {"rows": bp_rows, "copies": sum(r["copy_total"] for r in bp_rows),
                "ask": "".join(f"{r['name']}\t{r['run_total']}\n" for r in bp_rows)},
        "haul": {k: list(v.values()) for k, v in hauls.items()}, "no_haul": no_haul}
    for chip in ctx["bar"]["builds"]:                          # nothing on the bar is "on screen" but All builds
        chip["here"] = False
    ctx["bar"]["plan"]["here"], ctx["bar"]["all"] = False, True
    ctx["mine"], ctx["mine_diff"], ctx["all_view"] = None, None, True
    ctx["orchard_ask"] = orchard_ask(db)
    ctx["projects"] = saved_projects(db)
    ctx["proj"] = projects_view(db, ctx.get("data") or {}, ctx["projects"])
    return ctx
