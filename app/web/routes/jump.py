"""Hauling › Jump Planner: routes, courier lanes, JF pilots, cyno points."""
import asyncio

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.esi import client as esi
from app.models import Asset, Character, CynoPoint, JumpPilot, MapSystem
from app.security import require_csrf, require_user
from app.services import jf_fleet
from app.services import jump as svc
from app.web.templating import flash, render

router = APIRouter(prefix="/jump", dependencies=[Depends(require_user)])
_tasks: set = set()   # keep background imports alive


def _back(tab: str, **extra) -> RedirectResponse:
    q = "&".join(f"{k}={v}" for k, v in extra.items() if v not in (None, ""))
    return RedirectResponse(f"/jump?tab={tab}" + (f"&{q}" if q else ""), status_code=303)


@router.get("")
async def planner(request: Request, tab: str = "route", pilot: int = 0, frm: str = "",
                  to: str = "", cynos: int = 0, trip: str = "", leg: str = "",
                  db: Session = Depends(get_db)):
    status = svc.map_status(db)
    if status["systems"] and tab in ("route", "haul", "cynos"):
        db.commit()
        await svc.ensure_incursions()
    if tab in ("route", "haul", "pilots"):
        db.commit()
        await jf_fleet.refresh_live([jp.character_id for jp in db.scalars(select(JumpPilot))])
    profs = svc.profiles(db)
    ready = [p for p in profs if p.ready]
    chosen = next((p for p in ready if p.character_id == pilot), ready[0] if ready else None)
    live = {p.character_id: jf_fleet.live(db, p.character_id) for p in profs}
    if tab == "route" and not frm and not to and chosen and (live.get(chosen.character_id) or {}).get("system"):
        frm = live[chosen.character_id]["system"]      # start where the JF is; editable
    trip = trip if trip in svc.TRIPS else ("empty" if leg == "empty" else "loaded")
    ctx = {"tab": tab, "status": status, "trip": trip, "trips": svc.TRIPS, "legs": [],
           "steps": [], "map": None, "gates_status": svc.gates_status(db), "schematic_status": svc.schematic_status(db), "profiles": profs, "ready": ready, "chosen": chosen,
           "frm": frm, "to": to, "cynos": cynos, "route": None, "lanes": [], "prices": {},
           "cyno_points": [], "bonus": svc.bonuses(db), "bonus_labels": svc.BONUS_LABELS,
           "now": utcnow(), "haul": None, "haul_form": {}, "live": live,
           "module_source": svc._get_json(db, "jump:module_source", {}),
           "bonus_units": svc.BONUS_UNITS, "isotopes": svc.ISOTOPES,
           "system_names": (db.scalars(select(MapSystem.name).order_by(MapSystem.name)).all()
                            if tab in ("route", "cynos", "haul") and status["systems"] else [])}
    if tab == "route" and (frm or to):
        if not status["systems"]:
            flash(request, "Download the star map first (button at the top): the planner needs it "
                           "to know where systems are.", "error")
        elif not chosen:
            flash(request, "Set up a JF pilot first (Pilots & ships tab).", "error")
        elif not (frm and to):
            flash(request, "Pick both a From and a To system.", "error")
    if tab == "route" and frm and to and chosen and status["systems"]:
        a, b = svc.find_system(db, frm), svc.find_system(db, to)
        if a is None or b is None:
            flash(request, f"Unknown system: {to if a else frm}", "error")
        else:
            ctx["frm"], ctx["to"] = a.name, b.name
            _title, out_fit, back_fit = svc.TRIPS[trip]
            legs = [(f"{a.name} → {b.name}", out_fit,
                     await svc.plan_trip_leg(db, a, b, chosen.for_leg(out_fit), bool(cynos)))]
            if back_fit:
                legs.append((f"{b.name} → {a.name}", back_fit,
                             await svc.plan_trip_leg(db, b, a, chosen.for_leg(back_fit),
                                                     bool(cynos))))
            ctx["legs"] = legs
            ctx["route"] = legs[0][2]
            cyno_ids = set(db.scalars(select(CynoPoint.system_id)))
            ctx["steps"] = svc.trip_steps(legs, cyno_ids)
            ctx["map"] = svc.map_data(db, legs, chosen.range_ly)
    if tab == "lanes" and status["systems"]:
        ctx["lanes"] = svc.lanes(db, chosen, only_cynos=bool(cynos))
    if tab in ("route", "lanes") and chosen:
        ctx["prices"] = await svc.isotope_prices(db)
    if tab == "cynos":
        jam = svc.jammed(db)
        mine = svc._get_json(db, svc.JAMMED_KEY, {}) or {}
        names = {m.system_id: m for m in db.scalars(select(MapSystem).where(MapSystem.system_id.in_(list(jam))))} if jam else {}
        ctx["jammed_rows"] = sorted(((sid, names.get(sid), why, str(sid) in mine) for sid, why in jam.items()),
                                    key=lambda r: (not r[3], r[1].name if r[1] else ""))
        ctx["incursions_at"] = (svc._get_json(db, svc.INCURSIONS_KEY, {}) or {}).get("at")
        rows = db.execute(select(CynoPoint, MapSystem).join(
            MapSystem, MapSystem.system_id == CynoPoint.system_id, isouter=True)).all()
        ctx["cyno_points"] = sorted(rows, key=lambda r: (r[1].name if r[1] else ""))
    if tab == "pilots":
        have = {p.character_id for p in profs}
        ctx["candidates"] = [c for c in db.scalars(select(Character).order_by(Character.name))
                             if c.character_id not in have]
        ctx["jf_types"] = svc._get_json(db, "jump:jf_types", {})
        ctx["pilot_rows"] = {jp.character_id: jp for jp in db.scalars(select(JumpPilot))}
        rows = ctx["pilot_rows"]
        # the picked hull: the saved one, or (older setups that saved only a hull type)
        # the owned hull of that type the planner is using
        ctx["hangars"] = {p.character_id: jf_fleet.hangar(
            db, p.character_id, rows[p.character_id].ship_item_id
            or (p.ship_item_id if rows[p.character_id].ship_type_id else None)) for p in profs}
        ctx["loc_scope"] = {p.character_id: jf_fleet.has_location_scope(db.get(Character, p.character_id))
                            for p in profs}
        ctx["link_role"] = {p.character_id: (db.get(Character, p.character_id).link_role or "")
                            for p in profs}
        ctx["fit_text"] = jf_fleet.fit_text
    if tab == "haul":
        ctx["haul_form"] = {"round_trip": True, "pilots": [p.character_id for p in ready]}
        ctx.update(_bulk_haul_ctx(db))
    return render(request, "jump.html", **ctx)


def _bulk_haul_ctx(db: Session) -> dict:
    """Bulk Haul: open bulk contracts by pickup system, the chosen ones, and the saved tour."""
    import json as _json

    from app.services import bulk, bulk_plan
    st = bulk_plan.free_state(db)
    chosen = set(st.get("contracts") or [])
    groups: dict = {}
    for c in bulk_plan.open_contracts(db):
        # one card per pickup structure / station
        loc = c.start_location
        sid = loc.system_id if loc else None
        key = loc.location_id if loc else sid
        g = groups.get(key)
        if g is None:
            ms = db.get(MapSystem, sid) if sid else None
            g = groups[key] = {"name": ms.name if ms else (loc.system_name if loc else "Unknown"),
                               "sec": ms.security if ms else None, "contracts": [], "m3": 0.0,
                               "value": 0.0, "place": loc.name if loc else None,
                               "type_id": loc.type_id if loc else None}
        g["contracts"].append(c)
        g["m3"] += c.volume_m3 or 0
        g["value"] += c.value_isk or 0
        stg = bulk.contract_stage(c, c.job) if c.job else "open"
        g.setdefault("stages", {})[stg] = g.get("stages", {}).get(stg, 0) + 1
    hubs = bulk.hub_systems(db)
    from app.services import jf_fleet
    track = bulk.tracker(db)
    pos = jf_fleet.positions(db, [p for p in svc.profiles(db, enabled_only=True) if p.ready])
    start = st.get("start") or ("here" if pos else "home")
    out = {"bh_track": track, "stage_labels": bulk.STAGE_LABELS, "bh_pos": pos, "bh_pos_label": jf_fleet.positions_label(pos), "bh_start": start,
           "bh_start_name": (db.get(MapSystem, start).name
                             if isinstance(start, int) and db.get(MapSystem, start) else ""),
           "bh_groups": sorted(groups.values(), key=lambda g: (-g["m3"], g["name"])),
           "bh_chosen": chosen, "bh_hubs": hubs, "bh_dest": st.get("dest_id") or (hubs[0].system_id if hubs else None),
           "bh_plan": None, "bh_finish": st.get("finish") or "home",
           "bh_finish_name": (db.get(MapSystem, st["finish"]).name
                              if isinstance(st.get("finish"), int) and db.get(MapSystem, st["finish"]) else ""),
           "bh_base": hubs[0].name if hubs else ""}
    data = st.get("plan")
    if data and data.get("sorties") is not None:
        done = set(st.get("done") or [])
        sorties = []
        for s in data.get("sorties", []):
            steps = bulk_plan.steps(s)
            sorties.append({"s": s, "steps": len(steps), "done": sum(1 for x in steps if x["id"] in done),
                            "jfs": [{"r": r, "done": sum(1 for x in r["steps"] if x["id"] in done)}
                                    for r in s["jfs"]]})
        plan_map, map_steps = bulk_plan.plan_map(db, data)
        total = sum(x["steps"] for x in sorties)
        live = {c.contract_id for g in groups.values() for c in g["contracts"]}
        out.update(bh_plan=data, plan=data, sorties=sorties, plan_map=plan_map, map_steps=map_steps,
                   cynos=bulk_plan.cyno_plan(data, lambda a, b: svc.gate_jumps(db, a, b)), done=done,
                   total_steps=total, progress=round(100 * len(done) / total) if total else 0,
                   cost=bulk_plan.fuel_cost(db, data.get("totals")),
                   alt_cost=bulk_plan.fuel_cost(db, data["alt"]["totals"]) if data.get("alt") else None,
                   home_cost=bulk_plan.fuel_cost(db, data["home_leg"]) if data.get("home_leg") else None,
                   bh_finish=st.get("finish") or "home",
                   MODES=bulk_plan.MODES, splits=bulk_plan.split_stacks(data),
                   bh_gone=sorted(chosen - live), bh_json=_json,
                   haul_price=bulk_plan.tour_pricing(db, data, sorted(chosen)),
                   haul_trips=bulk_plan.trips(data, done))
    return out


@router.post("/bulk/plan")
async def bulk_haul_plan(request: Request, db: Session = Depends(get_db)):
    """Plan one tour for the bulk contracts picked on Bulk Haul."""
    from app.services import bulk_plan
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    ids = [int(v) for v in form.getlist("c") if str(v).isdigit()]
    if not ids:
        st = bulk_plan.free_state(db)
        ids = list(st.get("contracts") or [])
    dest = str(form.get("dest", "")) or str(bulk_plan.free_state(db).get("dest_id") or "")
    mode = str(form.get("mode", "")) or None
    # Where the tour ends: back at base, at the drop-off, or a typed system. A re-plan
    # without the field (e.g. "Use this" mode) keeps the last choice.
    # Where the JFs start: where they are now ("here"), home, or a typed system.
    start: str | int | None = str(form.get("start", "")) or bulk_plan.free_state(db).get("start")
    typed_start = str(form.get("start_sys", "")).strip()
    if typed_start:
        ms = svc.find_system(db, typed_start)
        if ms is None:
            flash(request, f"Unknown system: {typed_start}", "error")
            return _back("haul")
        start = ms.system_id
    elif isinstance(start, str) and start.isdigit():
        start = int(start)
    finish: str | int | None = str(form.get("finish", "")) or bulk_plan.free_state(db).get("finish")
    typed = str(form.get("finish_sys", "")).strip()
    if typed:
        ms = svc.find_system(db, typed)
        if ms is None:
            flash(request, f"Unknown system: {typed}", "error")
            return _back("haul")
        finish = ms.system_id
    elif isinstance(finish, str) and finish.isdigit():
        finish = int(finish)
    pilots = [jp.character_id for jp in db.scalars(select(JumpPilot))]
    db.commit()
    if not ids:
        flash(request, "Tick at least one contract to plan.", "error")
        return _back("haul")
    if start == "here":
        await jf_fleet.refresh_live(pilots, force=True)     # where the JFs are right now
    res = await bulk_plan.make_free_plan(ids, int(dest) if dest.isdigit() else None, mode, finish,
                                         start)
    if res.get("error"):
        flash(request, res["error"], "error")
    return RedirectResponse("/jump?tab=haul#tour", status_code=303)


@router.post("/bulk/step")
def bulk_haul_step(request: Request, csrf: str = Form(""), step: str = Form(""), done: int = Form(1),
                   db: Session = Depends(get_db)):
    from app.services import bulk_plan
    require_csrf(request, csrf)
    st = bulk_plan.free_state(db)
    if not st.get("plan"):
        return JSONResponse({"ok": False}, status_code=404)
    ids = set(st.get("done") or [])
    (ids.add if done else ids.discard)(step)
    st["done"] = sorted(ids)
    bulk_plan.save_free_state(db, st)
    db.commit()
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"ok": True, "done": len(ids)})
    return RedirectResponse("/jump?tab=haul#tour", status_code=303)


@router.post("/bulk/trip")
def bulk_haul_trip(request: Request, csrf: str = Form(""), sortie: str = Form(""), done: int = Form(1),
                   db: Session = Depends(get_db)):
    """Tick (or untick) a whole trip: every step of every JF in it."""
    from app.services import bulk_plan
    require_csrf(request, csrf)
    st = bulk_plan.free_state(db)
    s = next((x for x in (st.get("plan") or {}).get("sorties", []) if x["id"] == sortie), None)
    if s is not None:
        ids = set(st.get("done") or [])
        step_ids = {x["id"] for x in bulk_plan.steps(s)}
        ids = ids | step_ids if done else ids - step_ids
        st["done"] = sorted(ids)
        bulk_plan.save_free_state(db, st)
        db.commit()
    return RedirectResponse("/jump?tab=haul#tour", status_code=303)


@router.post("/bulk/pricing")
def bulk_haul_pricing(request: Request, csrf: str = Form(""), isk_per_jump: str = Form(""),
                      risk_pct: str = Form(""), job_id: int = Form(0), use: str = Form(""),
                      db: Session = Depends(get_db)):
    """Save the pricing defaults, or set one job's agreed reward to its suggested charge."""
    from app.models import BulkJob
    from app.services import bulk_plan
    require_csrf(request, csrf)
    if job_id and use:
        job = db.get(BulkJob, job_id)
        if job is not None:
            job.agreed_reward_isk = _num(use)
            flash(request, f"Agreed reward for {job.title or job.requester} set to {use}. "
                           "Contract the goods back for that and the app will spot it.")
    else:
        try:
            risk = float((risk_pct or "0").replace("%", "") or 0)
        except ValueError:
            risk = 0.0
        bulk_plan.save_pricing(db, _num(isk_per_jump) or 0.0, risk)
        flash(request, "Pricing defaults saved (every job and haul).")
    db.commit()
    return RedirectResponse("/jump?tab=haul#price", status_code=303)


@router.post("/bulk/clear")
def bulk_haul_clear(request: Request, csrf: str = Form(""), db: Session = Depends(get_db)):
    from app.services import bulk_plan
    require_csrf(request, csrf)
    bulk_plan.save_free_state(db, {})
    db.commit()
    return _back("haul")


@router.get("/systems")
def systems(q: str = "", db: Session = Depends(get_db)):
    """Autocomplete: systems matching what's typed, best match first (fuzzy)."""
    return JSONResponse(svc.search_systems(db, q))


@router.post("/haul")
async def haul(request: Request, db: Session = Depends(get_db)):
    """The bulk-haul packing ledger."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    status = svc.map_status(db)
    profs = [p for p in svc.profiles(db) if p.ready]
    chosen_ids = {int(v) for v in form.getlist("pilot") if str(v).isdigit()}
    haulers = []
    for p in profs:
        if p.character_id not in chosen_ids:
            continue
        cid = p.character_id
        ore = int(form.get(f"ore_{cid}", svc.LOW_SLOTS) or 0)
        econ = int(form.get(f"econ_{cid}", svc.LOW_SLOTS) or 0)
        haulers.append(svc.Hauler(p, loaded_ore=min(ore, svc.LOW_SLOTS),
                                  return_econ=min(econ, svc.LOW_SLOTS),
                                  capacity_override=_num(str(form.get(f"cap_{cid}", "")))))
    text = str(form.get("items", ""))
    items, bad = svc.parse_items(text)
    unknown = await svc.fill_volumes(db, items) if items else []
    routes = {}
    frm, to = str(form.get("frm", "")), str(form.get("to", ""))
    a, b = svc.find_system(db, frm), svc.find_system(db, to)
    if frm and to and status["systems"] and a and b:
        for h in haulers:
            routes[h.profile.character_id] = svc.plan_route(db, a.system_id, b.system_id, h.profile)
    elif frm or to:
        flash(request, "Route not counted: " + ("download the star map first." if not status["systems"]
                                                 else "unknown From/To system."), "error")
    round_trip = bool(form.get("round_trip"))
    plan = svc.plan_haul(items, haulers, routes, round_trip)
    reward = _num(str(form.get("reward", "")))
    ctx = {"tab": "haul", "status": status, "profiles": svc.profiles(db), "ready": profs,
           "chosen": None, "frm": a.name if a else frm, "to": b.name if b else to, "cynos": 0,
           "route": None, "lanes": [], "prices": await svc.isotope_prices(db) if haulers else {},
           "cyno_points": [], "bonus": svc.bonuses(db), "bonus_labels": svc.BONUS_LABELS,
           "bonus_units": svc.BONUS_UNITS, "isotopes": svc.ISOTOPES, "module_source": {}, "now": utcnow(),
           "system_names": [], "haul": plan, "haul_items": items, "haul_bad": bad,
           "haul_unknown": unknown, "haulers": haulers, "reward": reward,
           "haul_form": {"items": text, "round_trip": round_trip, "pilots": list(chosen_ids),
                         "reward": str(form.get("reward", "")),
                         "fits": {h.profile.character_id: h for h in haulers}}}
    ctx.update(_bulk_haul_ctx(db))
    if not items:
        flash(request, "Paste the items to haul first.", "error")
    elif not haulers:
        flash(request, "Pick at least one JF pilot.", "error")
    return render(request, "jump.html", **ctx)


@router.post("/map/gates")
async def import_gates(request: Request, csrf: str = Form("")):
    """Download the stargate connections (for the route map), in the background."""
    require_csrf(request, csrf)
    t = asyncio.get_running_loop().create_task(svc.import_gates())
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    flash(request, "Downloading stargates for the map; refresh in a minute.")
    return _back("route")


@router.post("/map/schematic")
async def import_schematic(request: Request, csrf: str = Form(""), back: str = Form("")):
    """Download the in-game 2D map layout (CCP's static data), in the background."""
    require_csrf(request, csrf)
    t = asyncio.get_running_loop().create_task(svc.import_schematic())
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    flash(request, "Downloading the in-game 2D map layout; refresh in a minute, then use the 2D button on the map.")
    if back.startswith("/contracts/bulk/"):
        return RedirectResponse(back, status_code=303)
    return _back("route")


@router.post("/map/import")
async def map_import(request: Request, csrf: str = Form(""), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    if svc.map_status(db).get("state") == "running":
        flash(request, "The star map is already downloading.")
    else:
        t = asyncio.get_running_loop().create_task(svc.import_map())
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)
        flash(request, "Downloading the star map (one time, a few minutes). Refresh to see progress.")
    return _back("route")


@router.post("/pilots/add")
async def add_pilot(request: Request, csrf: str = Form(""), character_id: int = Form(0),
                    db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    char = db.get(Character, character_id)
    if char and db.get(JumpPilot, character_id) is None:
        db.add(JumpPilot(character_id=character_id))
        db.commit()
        await refresh_ships(db)
        flash(request, f"{char.name} added as a JF pilot.")
    return _back("pilots")


async def refresh_ships(db: Session) -> None:
    """Look up the four JF hulls by name, and load base stats for every ship in use."""
    types = svc._get_json(db, "jump:jf_types", {})
    if len(types) < 4:
        try:
            res = await esi.post("/universe/ids", list(svc.RACE))
            types = {t["name"]: t["id"] for t in res.get("inventory_types", [])}
            svc._set_json(db, "jump:jf_types", types)
            db.commit()
        except esi.EsiError:
            pass
    wanted = set(types.values())
    for p in svc.profiles(db):
        if p.ship_type_id:
            wanted.add(p.ship_type_id)
    for t in wanted:
        await svc.ship_base(db, t)
    await svc.refresh_modules(db)


@router.post("/pilots/refresh")
async def refresh(request: Request, csrf: str = Form(""), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    await refresh_ships(db)
    db.commit()
    await jf_fleet.refresh_live([jp.character_id for jp in db.scalars(select(JumpPilot))], force=True)
    flash(request, "Ship data and pilot locations refreshed.")
    return _back("pilots")


def _num(v: str) -> float | None:
    v = (v or "").replace(",", "").strip().lower()
    mult = 1
    if v[-1:] in ("k", "m", "b"):
        mult = {"k": 1e3, "m": 1e6, "b": 1e9}[v[-1]]
        v = v[:-1]
    try:
        return float(v) * mult if v else None
    except ValueError:
        return None


@router.post("/pilots/{character_id}")
async def save_pilot(request: Request, character_id: int, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    jp = db.get(JumpPilot, character_id)
    if jp is None:
        return _back("pilots")
    if form.get("remove"):
        db.delete(jp)
        db.commit()
        flash(request, "Removed from JF pilots.")
        return _back("pilots")
    # "" = automatic (the JF they're in, else the first owned), "i:<item>" = one owned
    # hull (its fit is read from assets), "t:<type>" = a hull type they don't own yet
    pick = str(form.get("ship", ""))
    kind, _, val = pick.partition(":")
    jp.ship_item_id = int(val) if kind == "i" and val.isdigit() else None
    jp.ship_type_id = int(val) if kind == "t" and val.isdigit() else None
    if jp.ship_item_id:
        hull = db.get(Asset, jp.ship_item_id)
        jp.ship_type_id = hull.type_id if hull else None
    if form.get("fit_mode", "auto") == "auto":
        jp.economizers = jp.expanders = jp.t2_expanders = None
    else:
        counts = [max(0, min(3, int(str(form.get(k, "0") or 0)))) for k in ("econ", "ore", "t2")]
        if sum(counts) > svc.LOW_SLOTS:
            flash(request, "A jump freighter has 3 low slots.", "error")
            return _back("pilots")
        jp.economizers, jp.expanders, jp.t2_expanders = counts
    jp.range_override = _num(str(form.get("range_override", "")))
    jp.fuel_override = _num(str(form.get("fuel_override", "")))
    jp.cargo_override = _num(str(form.get("cargo_override", "")))
    jp.max_collateral = _num(str(form.get("max_collateral", "")))
    jp.enabled = bool(form.get("enabled"))
    jp.updated_at = utcnow()
    db.commit()
    if jp.ship_type_id:
        await svc.ship_base(db, jp.ship_type_id)
    flash(request, "Pilot saved.")
    return _back("pilots")


@router.post("/bonuses")
async def save_bonuses(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    values = {}
    for k in svc.BONUS_DEFAULTS:
        v = _num(str(form.get(k, "")))
        if v is not None:
            values[k] = v if svc.BONUS_UNITS[k] != "%" else v / 100   # shown as percent
    svc.save_bonuses(db, values)
    db.commit()
    flash(request, "Bonus values saved.")
    return _back("pilots")


@router.post("/cynos/add")
def add_cyno(request: Request, csrf: str = Form(""), system: str = Form(""), label: str = Form(""),
             db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    s = svc.find_system(db, system)
    if s is None:
        flash(request, f"Unknown system: {system}", "error")
    elif not svc.can_cyno(s):
        flash(request, f"{s.name} is high-sec (or Pochven): cynos can't be lit there.", "error")
    else:
        row = db.get(CynoPoint, s.system_id) or CynoPoint(system_id=s.system_id)
        row.label = label[:120]
        db.add(row)
        db.commit()
        svc._GRAPHS.clear()
        flash(request, f"Cyno point added: {s.name}.")
    return _back("cynos")


@router.post("/cynos/{system_id}/delete")
def delete_cyno(request: Request, system_id: int, csrf: str = Form(""), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    row = db.get(CynoPoint, system_id)
    if row:
        db.delete(row)
        db.commit()
        svc._GRAPHS.clear()
    return _back("cynos")


@router.post("/jammed/add")
def add_jammed(request: Request, csrf: str = Form(""), system: str = Form(""), note: str = Form(""),
               db: Session = Depends(get_db)):
    """Mark a system cyno-jammed: routes won't land there."""
    require_csrf(request, csrf)
    s = svc.find_system(db, system)
    if s is None:
        flash(request, f"Unknown system: {system}", "error")
        return _back("cynos")
    svc.set_jammed(db, s.system_id, note.strip()[:80])
    db.commit()
    flash(request, f"{s.name} marked cyno-jammed: routes won't land there.")
    return _back("cynos")


@router.post("/jammed/{system_id}/delete")
def delete_jammed(request: Request, system_id: int, csrf: str = Form(""), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    svc.set_jammed(db, system_id, None)
    db.commit()
    return _back("cynos")
