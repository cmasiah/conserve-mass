"""Hauling v2: the Command Center. One screen: the Board, the map, the Flight Manifest,
a drawer for a card's details, and Quote & Simulate as a mode of the same screen."""
from __future__ import annotations

import json
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import BulkJob, Contract, MapSystem
from app.security import require_csrf, require_user
from app.services import bulk as bulk_svc
from app.services import corps, hauls, jump
from app.services.hauling_v2 import board, competitors, customers, fuel, pricing
from app.web.templating import flash, render

router = APIRouter(prefix="/hauling-v2", dependencies=[Depends(require_user)])

HULL_PRESETS = (("auto", "Auto fleet"), ("1", "One hull"), ("2", "Two hulls"))
SIM_KINDS = (("courier", "Courier"), ("bulk", "Bulk"), ("items", "From items"), ("old", "Old job"))
TIERS = ((pricing.TIER_INITIATIVE, "Initiative"), (pricing.TIER_CHERRY, "Cherry"), (pricing.TIER_OUTSIDE, "Outside"))


def _ints(request: Request, name: str) -> list[int]:
    """Ids from the query string, in one order whatever order they were ticked in."""
    return sorted({int(v) for v in request.query_params.getlist(name) if v.isdigit()})


def _hulls(text: str) -> int | str:
    return int(text) if text.isdigit() and 1 <= int(text) <= 9 else "auto"


def _hms(minutes: float) -> str:
    secs = int(round((minutes or 0) * 60))
    return f"{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}" if secs >= 3600 \
        else f"{secs // 60:02d}:{secs % 60:02d}"


def _short(units: float | None) -> str:
    """240k, 10.0M: isotopes at a glance."""
    if units is None:
        return "?"
    return f"{units / 1e6:.1f}M" if units >= 1e6 else f"{units / 1e3:.0f}k" if units >= 1e3 else f"{units:.0f}"


def _pct(share: float | None) -> str:
    return "—" if share is None else f"{share * 100:+.0f}%"


def _selection(request: Request) -> dict:
    return {"job": _ints(request, "job"), "courier": _ints(request, "courier"), "sim": _ints(request, "sim"),
            "avoid": _ints(request, "avoid"), "hulls": request.query_params.get("hulls", "auto")}


def _query(sel: dict, **extra) -> str:
    pairs = [(k, v) for k in ("job", "courier", "sim", "avoid") for v in sel.get(k, [])]
    if str(sel.get("hulls", "auto")) != "auto":
        pairs.append(("hulls", sel["hulls"]))
    pairs += [(k, v) for k, v in extra.items() if v not in (None, "")]
    return urlencode(pairs)


def _run_ctx(db: Session, request: Request, s: pricing.Settings) -> dict:
    """The manifest and the map for what is ticked (or nothing)."""
    sel = _selection(request)
    run = None
    if sel["job"] or sel["courier"] or sel["sim"]:
        run = board.plan_selection(db, sel["job"], sel["courier"], sel["sim"], hulls=_hulls(sel["hulls"]),
                                   avoid=sel["avoid"], s=s)
    return {"sel": sel, "run": run, "sim": None, "mode": "board", "query": _query(sel),
            "bookable": bool(run and any(not r.startswith("sim:") for r in run["job_fuel"]))}


def _sim_ctx(db: Session, request: Request, s: pricing.Settings) -> dict:
    """Quote & Simulate: the form as typed and, when there is enough to price, the result."""
    q = request.query_params
    kind = q.get("kind", "courier") if q.get("kind") in dict(SIM_KINDS) else "courier"
    form = {"kind": kind, "frm": q.get("frm", "").strip(), "to": q.get("to", "").strip(), "m3": q.get("m3", "").strip(),
            "pickups": q.get("pickups", ""), "items": q.get("items", ""), "collateral": q.get("collateral", "").strip(),
            "tier": q.get("tier", pricing.TIER_INITIATIVE), "discount": q.get("discount", "").strip(),
            "hulls": q.get("hulls", "auto"), "reprice": q.get("reprice", "")}
    sel = {"job": [], "courier": [], "sim": [], "avoid": _ints(request, "avoid"), "hulls": form["hulls"]}
    ctx = {"sel": sel, "form": form, "sim": None, "run": None, "mode": "quote", "bookable": False,
           "items": None, "notes": [], "old_jobs": [], "old_rows": None, "query": ""}
    discount = (pricing.parse_amount(form["discount"]) or 0.0) / 100
    collateral = pricing.parse_amount(form["collateral"]) or 0.0
    m3 = pricing.parse_amount(form["m3"]) or 0.0
    hulls, avoid = _hulls(form["hulls"]), sel["avoid"]
    tier = form["tier"] if form["tier"] in dict(TIERS) else pricing.TIER_INITIATIVE
    if kind == "old":
        ctx["old_jobs"] = board.old_jobs(db)
        if form["reprice"].isdigit() and (job := db.get(BulkJob, int(form["reprice"]))) is not None:
            ctx["sim"] = board.reprice(db, job, hulls=hulls, s=s)
        elif q.get("all"):
            from app.services.hauling_v2 import quoting
            ctx["old_rows"] = quoting.reprice_jobs(db, ctx["old_jobs"], s=s)
    elif kind == "bulk":
        pickups, bad = board.read_pickups(form["pickups"])
        ctx["notes"] += [f"UNREAD · {b}" for b in bad]
        if pickups and form["to"]:
            ctx["sim"] = board.simulate(db, kind="bulk", to=form["to"], pickups=pickups, discount=discount,
                                        hulls=hulls, avoid=avoid, s=s)
    elif kind == "items":
        if form["items"].strip():
            ctx["items"] = items = board.read_items(db, form["items"])
            names = [n.strip() for n in form["frm"].replace(";", ",").replace("\n", ",").split(",") if n.strip()]
            if names and form["to"] and items["m3"] > 0:
                if len(names) == 1 and items["m3"] <= s.courier_max_m3:
                    ctx["sim"] = board.simulate(db, kind="courier", frm=names[0], to=form["to"], m3=items["m3"],
                                                collateral=collateral or items["value"], tier=tier,
                                                discount=discount, avoid=avoid, s=s)
                else:
                    if len(names) > 1:
                        ctx["notes"].append("EVEN SPLIT")
                    ctx["sim"] = board.simulate(db, kind="bulk", to=form["to"],
                                                pickups=[(n, items["m3"] / len(names)) for n in names],
                                                discount=discount, hulls=hulls, avoid=avoid, s=s)
    elif form["frm"] and form["to"] and m3 > 0:
        ctx["sim"] = board.simulate(db, kind="courier", frm=form["frm"], to=form["to"], m3=m3,
                                    collateral=collateral, tier=tier, discount=discount, avoid=avoid, s=s)
    if ctx["sim"]:
        ctx["run"] = ctx["sim"]["run"]
    pairs = [(k, v) for k, v in form.items() if v and not (k == "hulls" and v == "auto") and not (k == "tier" and v == pricing.TIER_INITIATIVE)]
    ctx["query"] = urlencode([("mode", "quote")] + pairs + [("avoid", a) for a in avoid])
    ctx["base_query"] = urlencode([("mode", "quote")] + [(k, v) for k, v in pairs if k != "hulls"])
    return ctx


def _page_ctx(db: Session, request: Request) -> tuple:
    competitors.ensure_seeded(db)
    s = pricing.load_settings(db)
    ctx = _sim_ctx(db, request, s) if request.query_params.get("mode") == "quote" else _run_ctx(db, request, s)
    pilots, stand_in = board.crew(db, s)
    steps = ctx["run"]["steps"] if ctx["run"] else []
    ctx.update(settings=s, hms=_hms, pct=_pct, short=_short, hull_presets=HULL_PRESETS, sim_kinds=SIM_KINDS, tiers=TIERS,
               map=board.map_payload(db, steps, pilots, stand_in, s), stand_in=stand_in,
               path=str(request.url.path) + (f"?{request.url.query}" if request.url.query else ""))
    return ctx, pilots, stand_in, s


@router.get("")
def command_center(request: Request, db: Session = Depends(get_db)):
    ctx, pilots, stand_in, s = _page_ctx(db, request)
    tanks = [] if stand_in else fuel.status(db, pilots)["pilots"]
    return render(request, "hauling_v2.html", board=board.board(db, s) if ctx["mode"] == "board" else None,
                  fleet=board.fleet_strip(pilots, stand_in, s.home, tanks), lanes=board.LANES, **ctx)


@router.get("/plan")
def plan_partial(request: Request, db: Session = Depends(get_db)):
    """The manifest and the map data for the ticked cards, swapped in without a reload."""
    ctx, _pilots, _stand_in, _s = _page_ctx(db, request)
    return render(request, "partials/hv2_run.html", **ctx)


@router.get("/card")
def card_partial(request: Request, key: str = "", db: Session = Depends(get_db)):
    competitors.ensure_seeded(db)
    card = board.card(db, key)
    if card is None:
        raise HTTPException(404, "No such card")
    return render(request, "partials/hv2_card.html", card=card, pct=_pct,
                  back=request.query_params.get("back") or "/hauling-v2")


@router.get("/fuel")
def fuel_partial(request: Request, db: Session = Depends(get_db)):
    """The Fuel panel: isotopes aboard each hull, the burn, and where the spare ones sit."""
    s = pricing.load_settings(db)
    pilots, stand_in = board.crew(db, s)
    return render(request, "partials/hv2_fuel.html", fuel=fuel.status(db, [] if stand_in else pilots), short=_short,
                  back=request.query_params.get("back") or "/hauling-v2")


# ------------------------------------------------------------------ actions

def _back(path: str) -> RedirectResponse:
    """Back to the Command Center as it was (never anywhere else)."""
    ok = path.startswith("/hauling-v2") and "//" not in path and "\\" not in path
    return RedirectResponse(path if ok else "/hauling-v2", status_code=303)


def _contract(db: Session, cid: int) -> Contract:
    c = db.get(Contract, cid)
    if c is None:
        raise HTTPException(404, "No such contract")
    return c


@router.post("/trust")
def trust(request: Request, csrf: str = Form(""), contract_id: int = Form(...), back: str = Form(""),
          db: Session = Depends(get_db)):
    """Trust bulk requester: the sender's group is trusted from now on, and what they have
    waiting goes into one job."""
    require_csrf(request, csrf)
    c = _contract(db, contract_id)
    customers.trust_sender(db, c)
    name = c.from_name
    names = bulk_svc.requesters(db)                   # the current Hauls intake keeps grouping until v2 takes over
    if name.casefold() not in {n.casefold() for n in names}:
        bulk_svc.save_requesters(db, "\n".join(names + [name]))
    home = corps.home_corp(db)
    job, taken = None, 0
    for other in sorted(hauls.inbox(db, home.corporation_id if home else None, set()), key=lambda x: x.date_issued):
        if other.from_name.casefold() == name.casefold() and not (other.price_isk or 0) > 0:
            job = hauls.take_in(db, other, job)
            taken += 1
    db.commit()
    flash(request, f"{name} trusted · {taken} contract{'s' if taken != 1 else ''} taken in")
    return _back(back)


@router.post("/take")
def take(request: Request, csrf: str = Form(""), contract_id: int = Form(...), back: str = Form(""),
         db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    job = hauls.take_in(db, _contract(db, contract_id), None)
    db.commit()
    flash(request, f"Taken in as job {job.code}")
    return _back(back)


@router.post("/not-haul")
def not_haul(request: Request, csrf: str = Form(""), contract_id: int = Form(...), back: str = Form(""),
             db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    hauls.mark_not_haul(db, _contract(db, contract_id))
    db.commit()
    flash(request, "Marked not a haul")
    return _back(back)


@router.post("/jam")
def jam(request: Request, csrf: str = Form(""), system_id: int = Form(...), on: int = Form(1),
        back: str = Form(""), db: Session = Depends(get_db)):
    """Mark a system jammed (the next plan routes around it), or clear the mark."""
    require_csrf(request, csrf)
    ms = db.get(MapSystem, system_id)
    if ms is None:
        raise HTTPException(404, "No such system")
    jump.set_jammed(db, system_id, "" if on else None)
    db.commit()
    flash(request, f"{ms.name} {'marked jammed · rerouted' if on else 'cleared'}")
    return _back(back)


@router.post("/fuel/low")
def fuel_low(request: Request, csrf: str = Form(""), units: str = Form(""), back: str = Form(""),
             db: Session = Depends(get_db)):
    """How few isotopes aboard counts as low (the warning on the pilot pill and the Discord ping)."""
    require_csrf(request, csrf)
    value = pricing.parse_amount(units)
    if value is None:
        flash(request, "Isotopes expected, like 100k", "error")
        return _back(back)
    fuel.set_low_under(db, value)
    db.commit()
    flash(request, f"Low fuel warning under {int(value):,} isotopes")
    return _back(back)


@router.post("/book")
async def book(request: Request, db: Session = Depends(get_db)):
    """The run was flown: book the actual fuel to its jobs and tick their pickups collected."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    ints = lambda name: [int(v) for v in form.getlist(name) if str(v).isdigit()]  # noqa: E731
    fuel = pricing.parse_amount(form.get("fuel"))
    if fuel is None or fuel <= 0:
        flash(request, "Fuel ISK expected", "error")
        return _back(str(form.get("back", "")))
    run = board.plan_selection(db, ints("job"), ints("courier"), ints("sim"),
                               hulls=_hulls(str(form.get("hulls", "auto"))), avoid=ints("avoid"))
    rows = board.book(db, run, fuel, collected=bool(form.get("collected")))
    db.commit()
    flash(request, f"Booked {fuel:,.0f} ISK of fuel to {rows} job{'s' if rows != 1 else ''}" if rows
          else "Nothing to book", "ok" if rows else "error")
    return _back("/hauling-v2")


@router.post("/sim/save")
def sim_save(request: Request, csrf: str = Form(""), sim: str = Form(""), pin: int = Form(0),
             name: str = Form(""), back: str = Form(""), db: Session = Depends(get_db)):
    """Keep a simulation in the Ledger; pinned, it also sits on the Board as expected work."""
    require_csrf(request, csrf)
    try:
        data = json.loads(sim)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise HTTPException(400, "Simulation expected")
    row = board.save_simulation(db, data, pin=bool(pin), name=name)
    db.commit()
    if row is None:
        flash(request, "That simulation can't be priced", "error")
        return _back(back)
    flash(request, "Pinned to the Board" if pin else "Saved to the Ledger")
    return _back("/hauling-v2" if pin else back)


@router.post("/sim/unpin")
def sim_unpin(request: Request, csrf: str = Form(""), sim_id: int = Form(...), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    if board.unpin(db, sim_id):
        db.commit()
        flash(request, "Removed from the Board")
    return _back("/hauling-v2")
