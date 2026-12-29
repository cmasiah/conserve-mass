"""Hauling v2: the Command Center. One screen: the Board, the map, the Flight Manifest,
a drawer for a card's details, and Quote & Simulate as a mode of the same screen."""
from __future__ import annotations

import json
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db, session_scope
from app.models import BulkJob, Character, Contract, HaulCompetitorQuote, HaulCustomerGroup, HaulDiscordUser, MapSystem
from app.db import utcnow
from app.security import local_path, require_csrf, require_user
from app.services import bulk as bulk_svc
from app.services import corps, hauls, jump
from app.services.hauling_v2 import board, competitors, customers, fleet, fuel, ledger, pricing, setup
from app.web.templating import flash, render

router = APIRouter(prefix="/hauling-v2", dependencies=[Depends(require_user)])

HULL_PRESETS = (("auto", "Auto"), ("1", "One"), ("2", "Two"), ("3", "Three"))
SIM_KINDS = (("courier", "Courier"), ("bulk", "Bulk"), ("old", "Previous"))
LEDGER_SHOWS = (("jobs", "Jobs"), ("quotes", "Quotes"), ("all", "All"))
TIERS = ((pricing.TIER_INITIATIVE, "Initiative"), (pricing.TIER_CHERRY, "CDSY"), (pricing.TIER_OUTSIDE, "Outside"))


def _ints(request: Request, name: str) -> list[int]:
    """Ids from the query string, in one order whatever order they were ticked in."""
    return sorted({int(v) for v in request.query_params.getlist(name) if v.isdigit()})


def _hulls(text: str) -> int | str:
    return int(text) if text.isdigit() and 1 <= int(text) <= 9 else "auto"


def _hms(minutes: float) -> str:
    secs = int(round((minutes or 0) * 60))
    return f"{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}" if secs >= 3600 \
        else f"{secs // 60:02d}:{secs % 60:02d}"


def _dur(minutes: float) -> str:
    """A wait read at a glance: 45s, 4m 06s, 1h 05m."""
    secs = int(round((minutes or 0) * 60))
    if secs >= 3600:
        return f"{secs // 3600}h {secs % 3600 // 60:02d}m"
    return f"{secs // 60}m {secs % 60:02d}s" if secs >= 60 else f"{secs}s"


def _short(units: float | None) -> str:
    """240k, 10.0M: isotopes at a glance."""
    if units is None:
        return "?"
    return f"{units / 1e6:.1f}M" if units >= 1e6 else f"{units / 1e3:.0f}k" if units >= 1e3 else f"{units:.0f}"


def _pct(share: float | None) -> str:
    return "—" if share is None else f"{share * 100:+.0f}%"


def _selection(request: Request) -> dict:
    return {"job": _ints(request, "job"), "courier": _ints(request, "courier"), "sim": _ints(request, "sim"),
            "restock": _ints(request, "restock"), "avoid": _ints(request, "avoid"), "hulls": request.query_params.get("hulls", "auto")}


def _query(sel: dict, **extra) -> str:
    pairs = [(k, v) for k in ("job", "courier", "sim", "restock", "avoid") for v in sel.get(k, [])]
    if str(sel.get("hulls", "auto")) != "auto":
        pairs.append(("hulls", sel["hulls"]))
    pairs += [(k, v) for k, v in extra.items() if v not in (None, "")]
    return urlencode(pairs)


def _run_ctx(db: Session, request: Request, s: pricing.Settings) -> dict:
    """The manifest and the map for what is ticked (or nothing)."""
    sel = _selection(request)
    run = None
    if sel["job"] or sel["courier"] or sel["sim"] or sel["restock"]:
        run = board.plan_selection(db, sel["job"], sel["courier"], sel["sim"], restock_ids=sel["restock"], hulls=_hulls(sel["hulls"]),
                                   avoid=sel["avoid"], s=s)
    return {"sel": sel, "run": run, "sim": None, "mode": "board", "query": _query(sel), "pair": board.pair_quote(db, run, s),
            "bookable": bool(run and any(not r.startswith(("sim:", "restock:")) for r in run["job_fuel"]))}


def _sim_ctx(db: Session, request: Request, s: pricing.Settings) -> dict:
    """Quote & Simulate: the form as typed and, when there is enough to price, the result."""
    q = request.query_params
    kind = q.get("kind", "courier") if q.get("kind") in dict(SIM_KINDS) else "courier"
    # Bulk pickups come as rows (ps = system, pv = m³ or a Janice link); an older link carries them as text.
    pickups_text = board.pickups_text(q.getlist("ps"), q.getlist("pv")) if "ps" in q else q.get("pickups", "")
    form = {"kind": kind, "frm": q.get("frm", "").strip(), "to": q.get("to", "").strip(), "m3": q.get("m3", "").strip(),
            "pickups": pickups_text, "janice": q.get("janice", "").strip(), "collateral": q.get("collateral", "").strip(),
            "tier": q.get("tier", pricing.TIER_INITIATIVE), "discount": q.get("discount", "").strip(),
            "hulls": q.get("hulls", "auto"), "reprice": q.get("reprice", "")}
    sel = {"job": [], "courier": [], "sim": [], "restock": [], "avoid": _ints(request, "avoid"), "hulls": form["hulls"]}
    ctx = {"sel": sel, "form": form, "sim": None, "run": None, "mode": "quote", "bookable": False,
           "items": None, "pickup_facts": [], "notes": [], "old_jobs": [], "old_rows": None, "query": ""}
    discount = (pricing.parse_amount(form["discount"]) or 0.0) / 100
    collateral = pricing.parse_cargo(form["collateral"]) or 0.0
    board.volume_or_link(form)
    m3 = (pricing.parse_cargo(form["m3"]) or 0.0) if not form["janice"] or form["janice"] != form["m3"] else 0.0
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
        pickups, bad, ctx["pickup_facts"] = board.resolve_pickups(db, form["pickups"])
        ctx["notes"] += [f"UNREAD · {b}" for b in bad]
        if pickups and form["to"]:
            ctx["sim"] = board.simulate(db, kind="bulk", to=form["to"], pickups=pickups, discount=discount,
                                        hulls=hulls, avoid=avoid, tier=tier, s=s)
    else:
        if form["janice"]:                         # a Janice link fills what wasn't typed: the volume, and the collateral (Jita sell)
            ctx["items"] = items = board.janice_facts(db, form["janice"])
            if not items.get("error"):
                m3 = m3 or items["m3"]
                collateral = collateral or items["value"]
        if form["frm"] and form["to"] and m3 > 0:
            ctx["sim"] = board.simulate(db, kind="courier", frm=form["frm"], to=form["to"], m3=m3,
                                        collateral=collateral, tier=tier, discount=discount, avoid=avoid, s=s)
    ctx["pickup_rows"] = board.pickup_rows(form["pickups"])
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
    if ctx.get("mode") == "quote":
        from app.services import freight
        ctx["systems"] = freight.fountain_names(db, limit=500)          # offered as you type
    ctx.update(settings=s, hms=_hms, dur=_dur, pct=_pct, short=_short, hull_presets=HULL_PRESETS, sim_kinds=SIM_KINDS, tiers=TIERS,
               map=board.map_payload(db, steps, pilots, stand_in, s,
                                     local=board.local_jobs(db) if ctx.get("mode") != "quote" else None,
                                     stops=board.map_stops(db, ctx["sel"]["job"], ctx["sel"]["courier"],
                                                           [(ctx.get("sim") or {}).get("sim")] if ctx.get("mode") == "quote"
                                                           else board.sims_of(db, ctx["sel"]["sim"]) + board.restock_sims(db, ctx["sel"]["restock"]))),
               stand_in=stand_in,
               path=str(request.url.path) + (f"?{request.url.query}" if request.url.query else ""))
    return ctx, pilots, stand_in, s


@router.get("")
def command_center(request: Request, db: Session = Depends(get_db, scope="function")):
    from app.web import timing
    with timing.span("plan"):
        ctx, pilots, stand_in, s = _page_ctx(db, request)
    with timing.span("fuel"):
        tanks = [] if stand_in else fuel.status(db, pilots)["pilots"]
    with timing.span("board"):
        cards = board.board(db, s) if ctx["mode"] == "board" else None
        strip = board.fleet_strip(pilots, stand_in, s.home, tanks)
    return render(request, "hauling_v2.html", board=cards, fleet=strip, lanes=board.LANES, **ctx)


@router.get("/plan")
def plan_partial(request: Request, db: Session = Depends(get_db, scope="function")):
    """The manifest and the map data for the ticked cards, swapped in without a reload."""
    ctx, _pilots, _stand_in, _s = _page_ctx(db, request)
    return render(request, "partials/hv2_run.html", **ctx)


@router.get("/card")
def card_partial(request: Request, key: str = "", db: Session = Depends(get_db, scope="function")):
    competitors.ensure_seeded(db)
    card = board.card(db, key)
    if card is None:
        raise HTTPException(404, "No such card")
    return render(request, "partials/hv2_card.html", card=card, pct=_pct, track=board.tracking_link(db, key),
                  back=request.query_params.get("back") or "/hauling-v2")


@router.post("/rates")
async def rates(request: Request, db: Session = Depends(get_db, scope="function")):
    """From a card or a job page: how this customer is priced, and whether they're trusted.
    Saved on their customer group (made on the spot if they have none). A card asks with
    fetch and gets itself back, repriced."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    key = str(form.get("key", ""))
    what, _, ident = key.partition(":")
    c = None
    if ident.isdigit():
        if what == "job":
            job = db.get(BulkJob, int(ident))
            c = job.live[0] if job is not None and job.live else None
        elif what in ("courier", "contract"):
            c = db.get(Contract, int(ident))
    if c is None:
        raise HTTPException(404, "No such card")
    tier = str(form.get("tier", ""))
    group = customers.set_rates(db, c, tier=tier if tier in dict(TIERS) else None,
                                trusted=form.get("trusted") == "1" if "trusted_set" in form else None)
    db.commit()
    if request.headers.get("x-requested-with") == "fetch":
        return card_partial(request, key=key, db=db)
    flash(request, f"{group.display_name} saved")
    return RedirectResponse(local_path(str(form.get("back") or ""), "/hauling-v2"), status_code=303)


@router.post("/discount")
def job_discount(request: Request, csrf: str = Form(""), job_id: int = Form(...), pct: str = Form(""),
                 db: Session = Depends(get_db, scope="function")):
    """A one-time discount on a job's quote. The card asks with fetch and gets itself back."""
    require_csrf(request, csrf)
    job = db.get(BulkJob, job_id)
    if job is None:
        raise HTTPException(404, "No such job")
    try:
        value = float(pct.replace("%", "").replace(",", ".").strip() or 0)
    except ValueError:
        value = -1
    if not 0 <= value <= 100:
        raise HTTPException(400, "A discount is a percentage from 0 to 100")
    job.discount = value / 100
    db.commit()
    if request.headers.get("x-requested-with") == "fetch":
        return card_partial(request, key=f"job:{job.id}", db=db)
    flash(request, f"Discount {value:g}% applied" if value else "Discount removed")
    return RedirectResponse(f"/contracts/bulk/{job.id}#price", status_code=303)


@router.get("/fuel")
def fuel_partial(request: Request, db: Session = Depends(get_db, scope="function")):
    """The Fuel panel: isotopes aboard each hull, the burn, and where the spare ones sit."""
    s = pricing.load_settings(db)
    pilots, stand_in = board.crew(db, s)
    return render(request, "partials/hv2_fuel.html", fuel=fuel.status(db, [] if stand_in else pilots), short=_short,
                  back=request.query_params.get("back") or "/hauling-v2")


# ------------------------------------------------------------------ actions

def _back(path: str) -> RedirectResponse:
    """Back to the Command Center as it was (never anywhere else)."""
    ok = (path.startswith("/hauling-v2") or path.startswith("/jump")) and "//" not in path and "\\" not in path
    return RedirectResponse(path if ok else "/hauling-v2", status_code=303)


def _contract(db: Session, cid: int) -> Contract:
    c = db.get(Contract, cid)
    if c is None:
        raise HTTPException(404, "No such contract")
    return c


@router.post("/trust")
def trust(request: Request, csrf: str = Form(""), contract_id: int = Form(...), back: str = Form(""),
          db: Session = Depends(get_db, scope="function")):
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
         db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    job = hauls.take_in(db, _contract(db, contract_id), None)
    db.commit()
    flash(request, f"Taken in as job {job.code}")
    return _back(back)


@router.post("/not-haul")
def not_haul(request: Request, csrf: str = Form(""), contract_id: int = Form(...), back: str = Form(""),
             db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    hauls.mark_not_haul(db, _contract(db, contract_id))
    db.commit()
    flash(request, "Marked not a haul")
    return _back(back)


@router.post("/jam")
def jam(request: Request, csrf: str = Form(""), system_id: int = Form(...), on: int = Form(1),
        back: str = Form(""), db: Session = Depends(get_db, scope="function")):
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
             db: Session = Depends(get_db, scope="function")):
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
async def book(request: Request, db: Session = Depends(get_db, scope="function")):
    """The run was flown: book the actual fuel to its jobs and tick their pickups collected."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    ints = lambda name: [int(v) for v in form.getlist(name) if str(v).isdigit()]  # noqa: E731
    fuel = pricing.parse_amount(form.get("fuel"))
    if fuel is None or fuel <= 0:
        flash(request, "Fuel ISK expected", "error")
        return _back(str(form.get("back", "")))
    run = board.plan_selection(db, ints("job"), ints("courier"), ints("sim"), restock_ids=ints("restock"),
                               hulls=_hulls(str(form.get("hulls", "auto"))), avoid=ints("avoid"))
    rows = board.book(db, run, fuel, collected=bool(form.get("collected")))
    if rows:                                           # a customer's own couriers flown together: noted privately
        from app.services.hauling_v2 import credit
        credit.record_run(db, run, fuel)
    db.commit()
    flash(request, f"Booked {fuel:,.0f} ISK of fuel to {rows} job{'s' if rows != 1 else ''}" if rows
          else "Nothing to book", "ok" if rows else "error")
    return _back("/hauling-v2")


@router.post("/sim/save")
def sim_save(request: Request, csrf: str = Form(""), sim: str = Form(""), pin: int = Form(0),
             name: str = Form(""), back: str = Form(""), db: Session = Depends(get_db, scope="function")):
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


@router.post("/sim/count")
def sim_count(request: Request, csrf: str = Form(""), sim_id: int = Form(...), gid: int = Form(...),
              paid: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """A saved simulation done by hand for a customer: their finished haul, at what they paid
    (the simulation's price when left empty). Leaves the Board."""
    from app.models import HaulCustomerGroup, HaulPriceSnapshot
    from app.web.routes.bulk import _isk as parse_isk
    require_csrf(request, csrf)
    row, group = db.get(HaulPriceSnapshot, sim_id), db.get(HaulCustomerGroup, gid)
    if row is None or group is None:
        raise HTTPException(404, "No such simulation or customer")
    amount = parse_isk(paid) if paid.strip() else row.price
    if amount is None:
        raise HTTPException(400, "Paid: a number like 350m")
    if board.count_for(db, sim_id, group.id, amount):
        db.commit()
        flash(request, f"Counted for {group.display_name}: {amount:,.0f} ISK")
    return _back("/hauling-v2")


@router.post("/sim/uncount")
def sim_uncount(request: Request, csrf: str = Form(""), sim_id: int = Form(...), db: Session = Depends(get_db, scope="function")):
    """Undo: the simulation counts for nobody and is back on the Board."""
    require_csrf(request, csrf)
    if board.count_for(db, sim_id, None):
        db.commit()
        flash(request, "No longer counted for a customer; back on the Board")
    return _back("/hauling-v2")


@router.post("/sim/unpin")
def sim_unpin(request: Request, csrf: str = Form(""), sim_id: int = Form(...), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    if board.unpin(db, sim_id):
        db.commit()
        flash(request, "Removed from the Board")
    return _back("/hauling-v2")


# ------------------------------------------------------------------ the link page, previewed

@router.get("/link-preview")
def link_preview(request: Request):
    """What a customer sees on the public link page, shown to the owner with their own
    character. Nothing is linked and no sign-in happens: it is the page, not the flow."""
    from app.web.templating import templates
    user = request.session.get("user") or {}
    ctx = {"state": "done", "preview": True, "discord_name": "you#0001",
           "character": user.get("name") or "Your character", "character_id": user.get("character_id"),
           "token": ""}
    return templates.TemplateResponse(request, "hv2_link.html", ctx)


@router.post("/pair/link")
async def pair_link(request: Request, db: Session = Depends(get_db, scope="function")):
    """Save a pair quote (two jobs, opposite ways, and the return discount) and hand back the one
    link to send the customer."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    s = get_settings()
    if not s.link_ready:
        return JSONResponse({"error": "The hauling site isn't set up"}, status_code=400)
    try:
        out_job, back_job = int(str(form.get("out", ""))), int(str(form.get("back", "")))
    except ValueError:
        return JSONResponse({"error": "Pick two jobs"}, status_code=400)
    disc = (pricing.parse_amount(str(form.get("discount", "")).rstrip("%")) or 0.0) / 100
    row = board.save_pair_link(db, out_job, back_job, disc)
    if row is None:
        return JSONResponse({"error": "Those two jobs don't run opposite ways"}, status_code=400)
    db.commit()
    return JSONResponse({"url": f"{s.link_root}/order/p{row.id}", "id": row.id, "total": row.total})


@router.get("/preview")
def customer_preview(request: Request, key: str = "", gid: int = 0, db: Session = Depends(get_db, scope="function")):
    """See the hauling site as this customer: from a card (opens on its order) or the customer
    hub (opens their page). Hands a short-lived signed ticket to the site, which shows it read-only."""
    from urllib.parse import quote

    from app.services.hauling_v2 import preview
    s = get_settings()
    back = f"/discord/customers#g{gid}" if gid else "/hauling-v2"
    if not s.link_ready:
        flash(request, "The hauling site isn't set up", "error")
        return RedirectResponse(back, status_code=303)
    got = None
    if key:
        got = preview.for_key(db, key)
    elif gid:
        group = db.get(HaulCustomerGroup, gid)
        cid = preview.for_group(db, group) if group is not None else None
        got = (cid, "") if cid else None
    if got is None:
        flash(request, "No character to look through: link a character to this customer first", "error")
        return RedirectResponse(back, status_code=303)
    return RedirectResponse(f"{s.link_root}/preview?t={quote(preview.ticket(*got))}", status_code=303)


# ------------------------------------------------------------------ live data

@router.get("/live")
async def live(db: Session = Depends(get_db, scope="function")):
    """Asked for by the page after it has loaded: refresh where each pilot is, its jump
    fatigue and the incursion list from ESI, without holding the page up."""
    from datetime import datetime, timedelta

    from app.db import utcnow
    from app.services import jf_fleet
    s = pricing.load_settings(db)
    ids = [p.id for p in fleet.detect(db, s)]
    stale = []
    for cid in ids:
        saved = jump._get_json(db, fleet.fatigue_key(cid), None) or {}
        try:
            fresh = saved.get("at") and utcnow() - datetime.fromisoformat(saved["at"]) < timedelta(minutes=5)
        except ValueError:
            fresh = False
        if not fresh:
            stale.append(cid)
    db.commit()                                        # nothing held open while ESI is asked
    try:
        await jump.ensure_incursions()
        await jf_fleet.refresh_live(ids)
        read = await fleet.refresh_fatigue(stale)
    except Exception:  # noqa: BLE001 — the page works without it
        read = 0
    return {"pilots": len(ids), "fatigue_read": read}


# ------------------------------------------------------------------ Ledger

def _credit_summary(db: Session) -> list[dict]:
    from app.services.hauling_v2 import credit
    return credit.summary(db)


@router.get("/win-loss")
def winloss_moved(days: int = 30) -> RedirectResponse:
    """Win / Loss moved to the Discord page."""
    return RedirectResponse(f"/discord/quotes?days={int(days or 30)}", status_code=303)


def winloss_page(request: Request, days: int = 30, db: Session = Depends(get_db, scope="function")):
    """What became of the Discord quotes: won within a week, lost, or still deciding; by customer
    (with block, randomize and discount on each row) and by route."""
    from app.services.hauling_v2 import quote_insights as qi
    days = days if days in dict(ledger.PERIODS) else 30
    found = qi.rows(db, days)
    people = qi.by_customer(db, found)
    return render(request, "hauling_v2_winloss.html", found=found, people=people, routes=qi.by_route(found),
                  totals=qi.totals(found, people), days=days, periods=ledger.PERIODS, win_days=qi.WIN_DAYS,
                  flag_at=qi.FLAG_DECIDED, pct=_pct, rate=lambda r: "—" if r is None else f"{r * 100:.0f}%", dc_page="quotes")


def _winloss(days) -> RedirectResponse:
    return RedirectResponse(f"/discord/quotes?days={int(days or 30)}#people", status_code=303)


@router.post("/win-loss/block")
def winloss_block(request: Request, csrf: str = Form(""), discord_user_id: int = Form(...), blocked: int = Form(0),
                 days: int = Form(30), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    customers.set_discord_block(db, discord_user_id, bool(blocked))
    db.commit()
    flash(request, "Blocked: no more quotes for them" if blocked else "Block lifted")
    return _winloss(days)


@router.post("/win-loss/markup")
def winloss_markup(request: Request, csrf: str = Form(""), discord_user_id: int = Form(...), markup: str = Form(""),
                  days: int = Form(30), db: Session = Depends(get_db, scope="function")):
    """Randomize: their quotes are quietly raised by an amount in the range ("10-30"); blank stops it."""
    require_csrf(request, csrf)
    raise_by = customers.parse_markup(markup)
    if raise_by is None:
        flash(request, "Type a percentage or a range, like 15 or 10-30", "error")
        return _winloss(days)
    customers.set_discord_markup(db, discord_user_id, *raise_by)
    db.commit()
    flash(request, "Randomized quotes on" if raise_by[1] > 0 else "Randomized quotes off")
    return _winloss(days)


@router.post("/win-loss/discount")
def winloss_discount(request: Request, csrf: str = Form(""), character_id: int = Form(...), discount: str = Form(""),
                    days: int = Form(30), db: Session = Depends(get_db, scope="function")):
    """A discount on their customer (made now from the character when they have none)."""
    from app.services.hauling_v2 import alt_links
    require_csrf(request, csrf)
    try:
        pct = float((discount or "0").replace("%", "").strip() or 0)
    except ValueError:
        pct = -1
    if not 0 <= pct <= 90:
        flash(request, "A discount is a percentage from 0 to 90", "error")
        return _winloss(days)
    user = db.scalar(select(HaulDiscordUser).where(HaulDiscordUser.character_id == character_id))
    group = (customers.group_of(db, "character", character_id, user.corporation_id if user else None)
             or alt_links.own_group(db, character_id))
    if group is None:
        group = customers.create_group(db)
        customers.link(db, group, "character", character_id, user.character_name if user else None, head=True)
    group.discount = pct / 100
    db.commit()
    flash(request, f"Discount {pct:g}% saved" if pct else "Discount removed")
    return _winloss(days)


@router.get("/ledger")
def ledger_page(request: Request, days: int = 30, show: str = "jobs", db: Session = Depends(get_db, scope="function")):
    competitors.ensure_seeded(db)
    if ledger.freeze(db):
        db.commit()
    days = days if days in dict(ledger.PERIODS) else 30
    found = ledger.rows(db, days)
    show = show if show in dict(LEDGER_SHOWS) else "jobs"
    listed = found if show == "all" else [r for r in found if (r["source"] == "quote") == (show == "quotes")]
    from app.services.hauling_v2 import records
    by_contract, by_job = records.row_ids(db)
    for r in found:                                           # whose job it was: the name opens their record
        snap = r["snap"]
        r["cust"] = by_contract.get(snap.contract_id) if snap.contract_id else by_job.get(snap.job_id)
    people = records.rows(db)
    return render(request, "hauling_v2_ledger.html", rows=listed, totals=ledger.totals(found), days=days,
                  show=show, shows=LEDGER_SHOWS, people=people,
                  names={i: p["name"] for p in people for i in p.get("ids", [p["id"]])},
                  open_customer=request.query_params.get("customer", ""),
                  periods=ledger.PERIODS, credit=ledger.credit(db), credit_by=_credit_summary(db), pct=_pct, page="ledger",
                  settings=pricing.load_settings(db))


@router.get("/customer/corp-{corp_id}")
def corp_record(request: Request, corp_id: int, db: Session = Depends(get_db, scope="function")):
    """An approved alt corp's record: its pilots as one customer."""
    from app.services.hauling_v2 import records
    rec = records.corp_record(db, corp_id)
    if rec is None:
        raise HTTPException(404, "No such alt corp")
    return render(request, "partials/hv2_corp_record.html", rec=rec, pct=_pct)


@router.get("/customer/{character_id}")
def customer_record(request: Request, character_id: int, db: Session = Depends(get_db, scope="function")):
    """One customer's record, as the popout on the Ledger."""
    from app.services.hauling_v2 import records
    rec = records.record(db, character_id)
    if rec is None:
        raise HTTPException(404, "No such customer")
    return render(request, "partials/hv2_customer.html", rec=rec, pct=_pct)


@router.post("/customer/{character_id}")
def customer_save(request: Request, character_id: int, csrf: str = Form(""), tag: str = Form(""), notes: str = Form(""),
                  action: str = Form(""), reason: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """Tag and notes; or mute / block (no alerts; a blocked customer is hidden) and back."""
    from app.models import Customer
    from app.services.notifier import cancel_for_subject
    require_csrf(request, csrf)
    cust = db.get(Customer, character_id)
    if cust is None or action not in ("", "mute", "unmute", "block", "unblock"):
        raise HTTPException(400)
    who = cust.name or character_id
    if not action:
        cust.tag, cust.notes = tag.strip()[:32] or None, notes.strip() or None
        msg = f"{who} saved"
    elif action in ("mute", "block"):
        if action == "mute":
            cust.muted = True
        else:
            cust.blocked = True
        cust.flag_reason = reason.strip() or cust.flag_reason or f"{action}d manually"
        cust.flagged_at = utcnow()
        msg = f"{who} {'muted' if action == 'mute' else 'blocked'} · {cancel_for_subject(db, character_id)} pending alerts dropped"
    else:
        if action == "unblock":
            cust.blocked = False
        else:
            cust.muted = False
        if not cust.muted and not cust.blocked:
            cust.flag_reason, cust.flagged_at = None, None
        msg = f"{who} {'unmuted' if action == 'unmute' else 'unblocked'}"
    db.commit()
    flash(request, msg)
    return RedirectResponse(f"/hauling-v2/ledger?customer={character_id}#customers", status_code=303)


@router.post("/ledger/refund")
def ledger_refund(request: Request, csrf: str = Form(""), group_id: int = Form(...), amount: str = Form(""),
                  note: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """Refunded in ISK: a payout to a customer, noted in the private credit ledger."""
    from app.services.hauling_v2 import credit
    require_csrf(request, csrf)
    isk = pricing.parse_amount(amount)
    if not isk or credit.refund(db, group_id, isk, note) is None:
        flash(request, "A customer and an amount expected", "error")
    else:
        db.commit()
        flash(request, f"Refund of {isk:,.0f} ISK noted")
    return RedirectResponse("/hauling-v2/ledger#credit", status_code=303)


# ------------------------------------------------------------------ Setup

def _fleet_rows(db: Session, s: pricing.Settings) -> list[dict]:
    out = []
    for p in fleet.detect(db, s):
        char = db.get(Character, p.id)
        out.append({"pilot": p, "empty": p.per_ly(jump.LOW_SLOTS), "loaded": p.per_ly(0),
                    "bare": p.limits[0] if p.limits else p.profile.hold_m3,       # no expander fitted
                    "fatigue_scope": fleet.has_fatigue_scope(char),
                    "relink": f"/auth/login?profile={'industry' if char and char.link_role == 'director' else 'personal'}&fat=1"})
    return out


@router.get("/setup")
def setup_page(request: Request, db: Session = Depends(get_db, scope="function")):
    competitors.ensure_seeded(db)
    s = pricing.load_settings(db)
    return render(request, "hauling_v2_setup.html", page="setup", settings=s, groups=setup.groups(db),
                  tiers=setup.TIERS, names=setup.known_names(db), discord=setup.discord_users(db),
                  fleet=_fleet_rows(db, s), form=setup.pricing_form(s, _short(fuel.low_under(db))), quotes=setup.competitor_quotes(db),
                  lists=setup.lists(db), systems=_fountain(db), hms=_hms, short=_short, show_markup=customers.show_markup, low_under=fuel.low_under(db),
                  janice=_janice_ctx(db), bot=_bot_ctx(), link_ready=get_settings().link_ready, login_paused=__import__("app.services.hauling_v2.linking", fromlist=["paused"]).paused(), jp=_jump_setup(db),
                  freighters=_freighters(db), mcheck=setup.model_check(db, s))


def _freighters(db: Session) -> dict:
    from app.services.hauling_v2 import freighters
    return {"owned": freighters.owned(db), "planned": freighters.planned(db), "hulls": list(freighters.HULLS)}


@router.post("/setup/freighters/add")
def freighter_add(request: Request, csrf: str = Form(""), hull: str = Form(""), skill: int = Form(4),
                  t2: int = Form(3), ore: int = Form(0), db: Session = Depends(get_db, scope="function")):
    """A freighter you plan to have, counted in the single-system run plans."""
    from app.services.hauling_v2 import freighters
    require_csrf(request, csrf)
    try:
        freighters.add_planned(db, hull, skill, t2, ore)
        db.commit()
    except ValueError as e:
        flash(request, str(e), "error")
    return RedirectResponse("/hauling-v2/setup#freighters", status_code=303)


@router.post("/setup/freighters/remove")
def freighter_remove(request: Request, csrf: str = Form(""), index: int = Form(-1), db: Session = Depends(get_db, scope="function")):
    from app.services.hauling_v2 import freighters
    require_csrf(request, csrf)
    freighters.remove_planned(db, index)
    db.commit()
    return RedirectResponse("/hauling-v2/setup#freighters", status_code=303)


def _jump_setup(db: Session) -> dict:
    """What Setup shows for the jump pilots, bonus values and star map (it used to be the Jump Planner's tabs)."""
    from app.models import JumpPilot
    from app.services import jf_fleet
    profs = jump.profiles(db)
    rows = {j.character_id: j for j in db.scalars(select(JumpPilot))}
    have = {p.character_id for p in profs}
    return {"profiles": profs, "rows": rows, "fit_text": jf_fleet.fit_text,
            "candidates": [c for c in db.scalars(select(Character).order_by(Character.name)) if c.character_id not in have],
            "hangars": {p.character_id: jf_fleet.hangar(db, p.character_id, rows[p.character_id].ship_item_id
                        or (p.ship_item_id if rows[p.character_id].ship_type_id else None)) for p in profs},
            "bonus": jump.bonuses(db), "labels": jump.BONUS_LABELS, "units": jump.BONUS_UNITS,
            "map": jump.map_status(db), "gates": jump.gates_status(db), "schematic": jump.schematic_status(db)}


def _fountain(db: Session) -> list[str]:
    from app.services import freight
    return freight.fountain_names(db, limit=500)


# Customers and everything Discord live on the Discord page now; their forms still post here.
_DISCORD_PAGE = {"customers": "/discord/customers#customers", "discord": "/discord/customers#accounts",
                 "bot": "/discord#settings", "status": "/discord?sel=status", "janice": "/discord#settings"}


def _back_to(form_value: str, anchor: str) -> RedirectResponse:
    """Back to the Discord page item the form was sent from, else the usual place."""
    v = str(form_value or "")
    if v.startswith("/discord") and "//" not in v:
        return RedirectResponse(v, status_code=303)
    return _setup(anchor)


def _setup(anchor: str = "") -> RedirectResponse:
    if anchor in _DISCORD_PAGE:
        return RedirectResponse(_DISCORD_PAGE[anchor], status_code=303)
    if anchor.startswith("g") and anchor[1:].isdigit():         # a customer row
        return RedirectResponse(f"/discord/customers#{anchor}", status_code=303)
    return RedirectResponse("/hauling-v2/setup" + (f"#{anchor}" if anchor else ""), status_code=303)


def _group(db: Session, gid: int) -> HaulCustomerGroup:
    group = db.get(HaulCustomerGroup, gid)
    if group is None:
        raise HTTPException(404, "No such customer")
    return group


async def _who(request: Request, name: str) -> tuple[str, int, str] | None:
    """Someone to add, by name: anyone the app has seen, else whoever EVE has by exactly that
    name. None (with the reason flashed) when neither finds them. EVE is asked outside any
    database session."""
    with session_scope() as db:
        who = setup.resolve_name(db, name)
    if who is not None:
        return who
    try:
        who = await setup.find_in_eve(name)
    except Exception as e:  # noqa: BLE001 - ESI down: say so
        flash(request, f"Couldn't ask EVE about {name.strip() or '?'}: {e}", "error")
        return None
    if who is None:
        flash(request, f"EVE has no character or corporation called exactly {name.strip() or '?'}", "error")
    return who


@router.post("/setup/group")
async def group_new(request: Request, csrf: str = Form(""), name: str = Form("")):
    """A new customer, started from anyone the app has seen or EVE knows by that exact name."""
    require_csrf(request, csrf)
    who = await _who(request, name)
    if who is None:
        return _setup("customers")
    with session_scope() as db:
        return _group_new_write(request, db, who)


def _group_new_write(request: Request, db: Session, who: tuple[str, int, str]):
    kind, entity_id, shown = who
    group = setup.member_group(db, kind, entity_id) or customers.create_group(db)
    customers.link(db, group, kind, entity_id, shown)
    db.commit()
    flash(request, f"{shown} is a customer")
    return _setup(f"g{group.id}")


@router.post("/setup/group/{gid}")
async def group_save(request: Request, gid: int, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    group = _group(db, gid)
    setup.save_group(db, group, form)
    from app.services.hauling_v2 import hub
    hub.sync_accounts(db, group)                 # its Discord accounts carry the same block and raise
    db.commit()
    if request.headers.get("x-autosave"):
        return JSONResponse({"ok": True})
    flash(request, f"{group.display_name} saved")
    return _setup(f"g{gid}")


@router.post("/setup/group/{gid}/link")
async def group_link(request: Request, gid: int, csrf: str = Form(""), name: str = Form(""), link_name: str = Form("")):
    """Link to…: attach a character or corporation to this customer (moving it if it was elsewhere).
    Someone the app hasn't seen yet is looked up by exact name with EVE, so an alt can be linked
    before it ever signs in or sends a contract."""
    require_csrf(request, csrf)
    who = await _who(request, name or link_name)
    if who is None:
        return _setup(f"g{gid}")
    with session_scope() as db:
        return _group_link_write(request, db, gid, who)


def _group_link_write(request: Request, db: Session, gid: int, who: tuple[str, int, str]):
    group = _group(db, gid)
    customers.link(db, group, who[0], who[1], who[2])
    db.commit()
    flash(request, f"{who[2]} linked to {group.display_name}")
    return _setup(f"g{gid}")


@router.post("/setup/unlink")
def group_unlink(request: Request, csrf: str = Form(""), kind: str = Form(""), entity_id: int = Form(...),
                 gid: int = Form(0), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    if customers.unlink(db, kind, entity_id):
        db.commit()
        flash(request, "Detached")
    if gid and db.get(HaulCustomerGroup, gid) is not None:      # back to that customer, if it's still there
        return _setup(f"g{gid}")
    return _setup("customers")


@router.post("/setup/discord/alerts")
def discord_alerts(request: Request, csrf: str = Form(""), discord_user_id: int = Form(...), kind: str = Form("delivery"),
                   on: int = Form(1), gid: int = Form(0), db: Session = Depends(get_db, scope="function")):
    """Switch a customer's delivery or pick-up DMs for them (as the bot's buttons and /alerts do)."""
    from app.services.hauling_v2 import customer_alerts
    require_csrf(request, csrf)
    if kind not in customer_alerts.COLUMN:
        raise HTTPException(400, "Unknown alert")
    customer_alerts.set_on(db, discord_user_id, bool(on), kind=kind)
    db.commit()
    flash(request, f"{customer_alerts.ALERTS[kind][0]} {'on' if on else 'off'}")
    return _setup(f"g{gid}") if gid else _setup("customers")


@router.post("/hub/assign")
def hub_assign(request: Request, csrf: str = Form(""), kind: str = Form("character"), entity_id: int = Form(...),
               name: str = Form(""), gid: int = Form(0), db: Session = Depends(get_db, scope="function")):
    """From the hub's Unassigned inbox: into an existing customer, or a new one (gid 0)."""
    from app.services.hauling_v2 import hub
    require_csrf(request, csrf)
    if kind not in ("character", "corporation"):
        raise HTTPException(400, "Unknown kind")
    group = hub.assign(db, kind, entity_id, name.strip() or None, gid)
    db.commit()
    flash(request, f"{name or entity_id} → {group.display_name}")
    return _setup(f"g{group.id}")


@router.post("/setup/login")
def login_switch(request: Request, csrf: str = Form(""), on: int = Form(0), db: Session = Depends(get_db, scope="function")):
    """Turn login (onboarding new people through /login) off or back on."""
    from app.models import Setting
    from app.services.hauling_v2 import linking
    require_csrf(request, csrf)
    db.merge(Setting(key=linking.PAUSED_KEY, value="0" if on else "1"))
    db.commit()
    flash(request, "Login is on: new people can log in with /login" if on else
          "Login is off: /login is closed, and anyone not logged in yet gets the 'Login turned off' reply")
    return _setup("discord")


def _bot_ctx() -> dict:
    """What the Discord page's Bot tab shows: which .env settings are filled in (never their
    values) and the limits the bot keeps on its DMs."""
    s = get_settings()
    wired = (("TOKEN", bool(s.discord_bot_token)), ("OWNER", bool(s.discord_owner_user_id)), ("SERVER", bool(s.discord_guild_id)),
             ("PILOT ROLE", bool(s.discord_pilot_role_id)), ("CDSY ROLE", bool(s.discord_cherry_role_id)),
             ("ALERTS ROLE", bool(s.discord_alerts_role_id)), ("DISPATCH ROLE", bool(s.discord_dispatch_role_id)),
             ("STATUS CHANNEL", bool(s.discord_status_channel_id)), ("FREIGHT CHANNEL", bool(s.discord_freight_channel_id)),
             ("PRICING CHANNEL", bool(s.discord_pricing_channel_id)), ("SUPPORT CHANNEL", bool(s.discord_support_channel_id)),
             ("WELCOME CHANNEL", bool(s.discord_welcome_channel_id)), ("QUOTE CHANNEL", bool(s.discord_quote_channel_id)),
             ("ANNOUNCEMENTS CHANNEL", bool(s.discord_announcements_channel_id)),
             ("STATUS SIGN", bool(s.discord_status_sign_id)), ("INCURSION SIGN", bool(s.discord_incursion_sign_id)),
             ("PUBLIC QUOTES", bool(s.discord_freight_public)))
    return {"wired": wired, "dms": s.discord_max_messages_per_hour, "customer_dms": s.discord_customer_dms_per_hour,
            "digest": s.digest_threshold, "mute": s.spam_contracts_per_hour}


def _janice_ctx(db: Session) -> dict:
    from app.services import janice_usage, prices as prices_svc
    key = prices_svc.janice_key(db)
    return {"tail": key[-4:] if key else "", **janice_usage.summary(db)}


@router.post("/setup/janice")
def janice_key_save(request: Request, csrf: str = Form(""), key: str = Form(""), clear: str = Form(""),
                    return_to: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """Save (or remove) the Janice API key: Janice appraisal links (/freight_bulk, bulk jobs).
    Jita prices come from Fuzzwork either way. Kept in the database."""
    from app.services import prices as prices_svc
    require_csrf(request, csrf)
    if clear:
        prices_svc.set_janice_key(db, "")
        flash(request, "Janice key removed: Janice links can't be read until one is saved.")
    elif key.strip():
        prices_svc.set_janice_key(db, key)
        flash(request, "Janice key saved: used for Janice appraisal links.")
    else:
        return _back_to(return_to, "janice")
    db.commit()
    return _back_to(return_to, "janice")


_status_tasks: set = set()


@router.post("/setup/orders")
async def orders_switch(request: Request, csrf: str = Form(""), state: str = Form("open"), note: str = Form(""),
                        back: str = Form(""), return_to: str = Form(""), keep: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """Open, Slow or Paused (no quotes: holidays), with a note and a back-on date. The bot's
    refusals and the service-status channel follow at once."""
    import asyncio

    from app.services.hauling_v2 import status_board
    require_csrf(request, csrf)
    if keep:                                      # the quick switch: change the state, keep the note and date
        now = status_board.orders(db)
        note, back = now["note"], now["back"]
    new = status_board.set_orders(db, state, note, back)
    db.commit()
    task = asyncio.get_running_loop().create_task(status_board.sync())     # the channel, without waiting on Discord
    _status_tasks.add(task)
    task.add_done_callback(_status_tasks.discard)
    flash(request, {"open": "Orders are open.", "slow": "Orders are open, marked slow.",
                    "paused": "Orders are paused: nobody but you is quoted."}[new["state"]])
    return _back_to(return_to, "status")


@router.post("/setup/alt/{rid}")
def alt_request(request: Request, rid: int, csrf: str = Form(""), ok: int = Form(0), db: Session = Depends(get_db, scope="function")):
    """Approve (link the alt corporation to the main's customer and trust it) or deny a /link request."""
    from app.services.hauling_v2 import alt_links
    require_csrf(request, csrf)
    if ok:
        done = alt_links.approve(db, rid)
        if done is not None:
            flash(request, f"{done[0]['corp_name']} linked to {done[0]['character_name']} and trusted")
    else:
        done = alt_links.deny(db, rid)
        if done is not None:
            flash(request, f"{done['corp_name']} denied")
    db.commit()
    return _setup(f"g{done[1].id}" if ok and done else "discord")


@router.post("/setup/site-map")
def site_map(request: Request, csrf: str = Form(""), detail: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """How much of a flight the customer hauling site's map shows."""
    require_csrf(request, csrf)
    from app.services.hauling_v2 import portal
    portal.set_map_detail(db, detail)
    db.commit()
    flash(request, f"Site map: {dict(portal.MAP_CHOICES)[portal.map_detail(db)]}")
    return _setup("site")


@router.post("/setup/discord")
async def discord_block(request: Request, csrf: str = Form(""), discord_user_id: str = Form(""), name: str = Form(""),
                  blocked: int = Form(0), message: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """Block (or unblock) one Discord account from quotes, with its own message."""
    require_csrf(request, csrf)
    if not discord_user_id.strip().isdigit():
        flash(request, "A Discord user ID is a long number", "error")
        return _setup("discord")
    customers.set_discord_block(db, int(discord_user_id), bool(blocked), message, name.strip() or None)
    db.commit()
    from app.services.hauling_v2 import discord_sync
    await discord_sync.apply(int(discord_user_id))          # blocked: the roles come off; lifted: back on
    flash(request, "Quote block saved" if blocked else "Quote block lifted")
    return _setup("discord")


@router.post("/setup/discord/markup")
def discord_markup(request: Request, csrf: str = Form(""), discord_user_id: str = Form(""), name: str = Form(""),
                   markup: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """Quote one Discord account at a quietly higher price ("30-80" = between 30% and 80% more; blank = stop)."""
    require_csrf(request, csrf)
    raise_by = customers.parse_markup(markup)
    if not discord_user_id.strip().isdigit() or raise_by is None:
        flash(request, "A Discord user ID is a long number; the range is typed like 30-80", "error")
        return _setup("discord")
    customers.set_discord_markup(db, int(discord_user_id), *raise_by, name.strip() or None)
    db.commit()
    flash(request, "Randomized quotes on" if raise_by[1] > 0 else "Randomized quotes off")
    return _setup("discord")


@router.post("/setup/discord/posts", include_in_schema=False)
async def discord_posts(request: Request, csrf: str = Form("")):
    """Post or refresh the bot's channel messages now and say what happened to each."""
    from app.discord_bot import bot_posts
    require_csrf(request, csrf)
    s = get_settings()
    out = await bot_posts()
    shown = {k: v for k, v in out.items()
             if k in ("Bot", "Alerts buttons", "Pricing post") or v.startswith("failed")}
    if not s.discord_freight_channel_id:
        shown["Alerts buttons"] = "DISCORD_FREIGHT_CHANNEL_ID is not set"
    if not s.discord_pricing_channel_id:
        shown["Pricing post"] = "DISCORD_PRICING_CHANNEL_ID is not set"
    words = {"": "already up to date (or refused: see below)", "posted": "posted", "edited": "updated"}
    bad = any(v.startswith(("failed", "not ", "DISCORD_")) for v in shown.values())
    flash(request, " · ".join(f"{k}: {words.get(v, v)}" for k, v in shown.items()), "error" if bad else "ok")
    return _setup("bot")


@router.post("/setup/discord/unlink")
async def discord_unlink(request: Request, csrf: str = Form(""), discord_user_id: int = Form(...),
                   customer: int = Form(0), gid: int = Form(0), db: Session = Depends(get_db, scope="function")):
    """Forget a Discord account's linked character; it can run /link again."""
    from app.services.hauling_v2 import linking
    require_csrf(request, csrf)
    name = linking.unlink(db, discord_user_id)
    db.commit()
    from app.services.hauling_v2 import discord_sync
    await discord_sync.apply(discord_user_id)               # no longer linked: the roles come off
    flash(request, f"{name} unlinked from that Discord account" if name else "Nothing was linked")
    if customer:
        return RedirectResponse(f"/hauling-v2/ledger?customer={customer}#customers", status_code=303)
    if gid and db.get(HaulCustomerGroup, gid) is not None:
        return _setup(f"g{gid}")
    return _setup("discord")


def _post_pricing() -> None:
    """Bring the bot's pricing post in line with what was just saved, without waiting on Discord."""
    import asyncio

    from app.services import discord_posts
    task = asyncio.get_running_loop().create_task(discord_posts.refresh())
    _status_tasks.add(task)
    task.add_done_callback(_status_tasks.discard)


@router.post("/setup/pricing")
async def pricing_save(request: Request, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    if form.get("reset"):
        pricing.save_settings(db, pricing.DEFAULTS)
        db.commit()
        _post_pricing()
        flash(request, "Pricing back to the agreed values")
        return _setup("pricing")
    s, bad = setup.apply_pricing(db, pricing.load_settings(db), form)
    pricing.save_settings(db, s)
    low = pricing.parse_amount(form.get("fuel_low"))
    if low is not None:
        fuel.set_low_under(db, low)
    db.commit()
    _post_pricing()
    flash(request, ("Saved, except: " + ", ".join(bad)) if bad else "Pricing saved", "error" if bad else "ok")
    return _setup("pricing")


@router.post("/setup/competitor")
def competitor_add(request: Request, csrf: str = Form(""), frm: str = Form(""), to: str = Form(""),
                   m3: str = Form(""), price: str = Form(""), on: str = Form(""), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    a, b, isk = jump.find_system(db, frm.strip()), jump.find_system(db, to.strip()), pricing.parse_amount(price)
    if a is None or b is None or not isk:
        flash(request, "From, to and a price expected", "error")
        return _setup("competitor")
    competitors.add(db, a.name, b.name, isk, m3=pricing.parse_amount(m3), quoted_on=setup.day(on))
    db.commit()
    flash(request, f"{a.name} → {b.name} saved")
    return _setup("competitor")


@router.post("/setup/competitor/{qid}/delete")
def competitor_delete(request: Request, qid: int, csrf: str = Form(""), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    row = db.get(HaulCompetitorQuote, qid)
    if row is not None:
        db.delete(row)
        db.commit()
        flash(request, "Quote removed")
    return _setup("competitor")


@router.post("/setup/system")
async def system_mark(request: Request, db: Session = Depends(get_db, scope="function")):
    """Add systems to a map list (tether, kick-out, jammed): one name, or several separated by
    commas or new lines. Or take some off: system_id, once or many times (Remove selected)."""
    import re as _re
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    which, on = str(form.get("which", "")), str(form.get("on", "1")) != "0"
    ids = [int(v) for v in form.getlist("system_id") if str(v).isdigit() and int(v)]
    names = [n.strip() for n in _re.split(r"[,\n;]+", str(form.get("name", ""))) if n.strip()]
    done, missing = [], []
    for sid in ids:
        found = setup.mark_system(db, which, system_id=sid, on=on)
        (done if found else missing).append(found or str(sid))
    for n in names:
        found = setup.mark_system(db, which, name=n, on=on)
        (done if found else missing).append(found or n)
    if done:
        db.commit()
        flash(request, (done[0] if len(done) == 1 else f"{len(done)} systems") + (" added" if on else " removed"))
    if missing:
        flash(request, f"Not on the map: {', '.join(missing)}", "error")
    return _setup("lists")


@router.post("/setup/served")
async def served_save(request: Request, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    setup.save_served(db, form)
    db.commit()
    flash(request, "Saved")
    return _setup("served")


# ------------------------------------------------------------------ route study

@router.get("/study")
def study_page(request: Request, cls: int = 0, db: Session = Depends(get_db, scope="function")):
    """Every Fountain route priced by the engine at each load class, beside the competitor."""
    from app.services.hauling_v2 import route_study
    res = route_study.result(db)
    from app.db import utcnow
    return render(request, "hauling_v2_study.html", page="study", run=route_study.state(), now=utcnow(),
                  sm=route_study.summary(res, cls or None) if res else None, settings=pricing.load_settings(db))


@router.post("/study/run")
async def study_run(request: Request, csrf: str = Form("")):
    from app.services.hauling_v2 import route_study
    require_csrf(request, csrf)
    if not route_study.start():
        flash(request, "A study is already running")
    return RedirectResponse("/hauling-v2/study", status_code=303)


@router.get("/study/state")
def study_state():
    from app.services.hauling_v2 import route_study
    return JSONResponse(route_study.state())


@router.get("/study.csv")
def study_csv(db: Session = Depends(get_db, scope="function")):
    from fastapi.responses import Response
    from app.services.hauling_v2 import route_study
    res = route_study.result(db) or {}
    return Response(route_study.csv_text(res), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="fountain-route-study.csv"'})
