"""Industry › Build: the one page a build is worked through on, a step at a time
(Plan, Blueprints, Buy, Haul, Build, Sell). Every step shows the same build and the same
figures as the Planner's Build tab; this page only decides which of them is in front of you
and what comes next. Changes post to the routes the Planner and Manufacturing pages use and
come back to the step they were made on."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from sqlalchemy import select

from app.db import get_db, utcnow
from app.models import IndustryJob
from app.services import industry as industry_svc
from app.web.routes import planner as planner_routes
from app.web.routes.planner import bind_owner, require_user

BASE = "/industry/build"
STEPS = [("plan", "Plan"), ("blueprints", "Blueprints"), ("buy", "Buy"), ("haul", "Haul"),
         ("build", "Build"), ("sell", "Sell")]
KEYS = [k for k, _n in STEPS]
PAGES = ("settings", "prices")            # pages of the workspace that are not a step

router = APIRouter(prefix=BASE, dependencies=[Depends(require_user), Depends(bind_owner)])
# Pages that draw neither the tree's tiles nor the hub comparison: they are not worked out for
# these (see planner._build_page, lean). Plan draws both, Buy the bought tiles, Build the cards.
# A test renders each of these both ways and holds the pages against each other.
LEAN = {"blueprints", "haul", "sell", "overview"}


def step_of(referer: str) -> str | None:
    """The workspace page a request came from ("/industry/build/buy"), or None."""
    from urllib.parse import urlparse
    path = urlparse(referer or "").path.rstrip("/")
    if path.startswith(BASE + "/") and path[len(BASE) + 1:] in (*KEYS, *PAGES):
        return path
    if path == "/industry/overview":
        return path
    return None


@router.get("")
def first_step():
    return RedirectResponse(BASE + "/plan", status_code=307)


def settings_context(db: Session) -> dict:
    """What the Settings page shows: data freshness, the defaults, how things are priced and
    sold, and every hub with its structures (the same figures the Manufacturing page's
    Settings tab has)."""
    from app.services import mfg, mfg_calc as calc, mfg_supply as supply, sde
    from app.web.routes.manufacturing.money import _price_ctx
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


@router.get("/settings")
def settings_page(request: Request, db: Session = Depends(get_db, scope="function")):
    """Settings in the look of the Build page: defaults, prices and fees, hubs and structures."""
    from app.web.templating import render
    return render(request, "industry_settings.html", tab="settings", **settings_context(db))


@router.get("/prices")
def prices_page(request: Request, db: Session = Depends(get_db, scope="function")):
    """What the build on the list is priced at, what its products are counted at, and every
    price typed in by hand."""
    from app.services import mfg
    from app.web.routes.manufacturing.money import _price_list
    from app.web.templating import render
    ctx = _price_list(db, mfg.settings(db))
    db.commit()
    return render(request, "industry_prices.html", tab="prices", now=utcnow(), **ctx)


@router.get("/{step}")
async def page(step: str, request: Request, db: Session = Depends(get_db, scope="function")):
    if step not in KEYS:
        raise HTTPException(404)
    i = KEYS.index(step)
    extra = {"tab": "workspace", "step": step, "steps": STEPS,
             "prev_step": STEPS[i - 1] if i else None, "next_step": STEPS[i + 1] if i + 1 < len(STEPS) else None}
    extra["whatif"] = request.query_params.get("whatif") == "1"
    loop = asyncio.get_running_loop()
    return await run_in_threadpool(planner_routes._build_page, loop, request, db, "industry_build.html", extra,
                                   lambda d, ctx: _step_extras(d, ctx, step), step in LEAN)


def _projects(db: Session) -> list:
    from app.models import MfgProject
    from app.services import owner
    return list(db.scalars(select(MfgProject).where(MfgProject.is_draft.is_(False), MfgProject.owner_id == owner.current())
                           .order_by(MfgProject.updated_at.desc())))


def _step_extras(db: Session, ctx: dict, step: str) -> None:
    """What one step shows that the others do not: only worked out on that step."""
    from app.services import mfg
    ctx["projects"] = _projects(db)
    res, data = ctx.get("res"), ctx.get("data") or {}
    if not res:
        return
    if step == "plan":
        from app.web.routes.manufacturing.plan import _buy_list
        ctx["advice"] = mfg.build_or_buy(db, res, data)
        ctx["buy_list"] = _buy_list(db, res, data, ctx.get("slots"), ctx["s"])     # nobody can build it, or usually bought
    if step == "buy":
        ctx["other_hubs"] = mfg.other_hubs(db, res)                    # from what was last asked for: no fetch here
    if step == "build":
        cards = {c["id"]: c for c in (ctx.get("plan_view") or {}).get("cards") or []}
        ctx["people"] = [dict(p, card=cards.get(p["id"])) for p in _needs_you(db)["people"]]
        ctx["left_out"] = set(data.get("slot_off") or [])
        ctx["who_groups"] = [g for g in (ctx.get("plan_view") or {}).get("groups") or [] if g["who"]]
    if step == "sell":
        from app.services import planner
        ctx["tied"] = planner.tied_up(res, ctx.get("waves") or [], ctx["ladder"]["profit"])
    if step == "sell" and ctx.get("whatif"):
        from app.web.routes.manufacturing.plan import scale_check
        ctx["what_ifs"] = mfg.what_ifs(db, data)       # four costings: only when asked for
        ctx["scale"] = scale_check(db, data)           # and the build twice over: what two save over 2 x one


overview = APIRouter(prefix="/industry/overview", dependencies=[Depends(require_user), Depends(bind_owner)])


def _needs_you(db: Session) -> dict:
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


def _tasks(db: Session, ctx: dict) -> None:
    """The task list of the build on screen, brought in step with its plan first (the same
    tasks the Manufacturing page keeps): to tick off on the Overview."""
    from app.services import mfg_supply, mfg_tasks
    ctx["projects"] = _projects(db)
    data = ctx.get("data") or {}
    if ctx.get("res") is not None and ctx.get("_tasks"):
        mfg_tasks.sync_build(db, ctx["res"], data, ctx["projects"], *ctx["_tasks"])
        db.commit()
    ctx.update(mfg_tasks.view(db, data, ctx["projects"]))
    ctx["local_ship"] = mfg_supply.local_ship


@overview.get("")
async def overview_page(request: Request, db: Session = Depends(get_db, scope="function")):
    extra = {"tab": "overview", "steps": STEPS, "needs": _needs_you(db)}
    loop = asyncio.get_running_loop()
    return await run_in_threadpool(planner_routes._build_page, loop, request, db, "industry_overview.html", extra, _tasks,
                                   "overview" in LEAN)


@router.post("/hubs-check")
async def hubs_check(request: Request, db: Session = Depends(get_db, scope="function")):
    """Ask Amarr, Dodixie, Rens and Hek what they sell this build's buy list for. Only ever
    on this click: the answer is kept an hour and the Buy step reads it from there."""
    from app.security import require_csrf
    from app.services import mfg, planner, prices
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))

    def ids() -> set[int]:
        _row, data = planner_routes._draft(db)
        if not data["rows"]:
            return set()
        data["_reserved"] = planner.reserved(db)
        return {t for t, n in mfg.compute(db, data, compare_split=False).plan.buy.items() if n > 0}
    want = await run_in_threadpool(ids)
    db.commit()
    if want:
        try:
            await asyncio.wait_for(prices.ensure_hubs(want, force=bool(form.get("again"))), 25)
        except asyncio.TimeoutError:
            pass                                                        # what arrived in time is shown
    return RedirectResponse(BASE + "/buy#bw-hubs", status_code=303)


@router.post("/orchard-request")
async def orchard_request(request: Request, db: Session = Depends(get_db, scope="function")):
    """Ask the Cherry Orchard for the blueprint copies this build is short of, as this
    account's main character: the same request its Bulk request box would place."""
    from app.models import Account, Character, OrchardMember
    from app.security import require_csrf
    from app.services import orchard, owner
    from app.web.templating import flash
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    back = RedirectResponse(BASE + "/blueprints", status_code=303)
    acct = db.get(Account, owner.current()) if owner.current() else None
    char = db.get(Character, acct.main_character_id) if acct and acct.main_character_id else None
    if char is None:
        char = db.scalars(select(Character).where(Character.account_id == owner.current()).order_by(Character.name)).first()
    if char is None:
        flash(request, "No character on this account to ask the Orchard as.")
        return back
    lines, unknown = orchard.parse_bulk(db, str(form.get("lines", "")))
    ok = [ln for ln in lines if ln["available"]]
    skipped = [ln["name"] for ln in lines if not ln["available"]] + unknown
    if not ok:
        flash(request, "Nothing to ask for: " + (", ".join(skipped[:5]) + " not in the Orchard right now." if skipped else "no copies are short."))
        return back
    member = db.get(OrchardMember, char.character_id)
    if member is None:
        member = OrchardMember(character_id=char.character_id, name=char.name, corporation_id=char.corporation_id)
        db.add(member)
        db.flush()
    try:
        order = orchard.place_order(db, member, [{"id": ln["id"], "runs": ln["runs"]} for ln in ok], note="From the Build page")
    except orchard.OrchardError as e:
        db.rollback()
        flash(request, str(e))
        return back
    db.commit()
    flash(request, f"Asked the Orchard for {sum(ln['copies'] for ln in ok)} cop{'ies' if sum(ln['copies'] for ln in ok) != 1 else 'y'} "
                   f"of {len(ok)} blueprint{'s' if len(ok) != 1 else ''} as {char.name} (request {order.id})."
                   + (f" Left out: {', '.join(skipped[:5])}." if skipped else ""))
    return back
