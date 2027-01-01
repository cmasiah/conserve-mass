"""Industry › Build: the one page a build is worked through on, a step at a time
(Plan, Blueprints, Buy, Haul, Build, Sell). Every step shows the same build and the same
figures (planner.build_ctx); this page only decides which of them is in front of you and
what comes next. Changes post to the forms in routes/planner.py and routes/manufacturing/
and come back to the step they were made on."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session


from app.db import get_db, utcnow
from app.services import build_page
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
LEAN = {"blueprints", "haul", "sell"}


def step_of(referer: str) -> str | None:
    """The workspace page a request came from ("/industry/build/buy"), or None."""
    from urllib.parse import urlparse
    path = urlparse(referer or "").path.rstrip("/")
    if path.startswith(BASE + "/") and path[len(BASE) + 1:] in (*KEYS, *PAGES):
        return path
    return None


def _on_screen(db: Session) -> str:
    """What the steps show: a committed build (its id) or the plan."""
    from app.services import mfg, planner
    mine = planner.own(db, mfg.project_data(mfg.draft(db)))
    return mine["id"] if mine else "plan"


@router.get("")
def first_step(request: Request, db: Session = Depends(get_db, scope="function")):
    """Build, from the menu: back to the step you were last on for what is on screen (so a
    build in progress carries on where you left it), else the Plan step."""
    to = planner_routes._step_for(request, _on_screen(db))
    db.commit()
    return RedirectResponse(to, status_code=307)


@router.get("/settings")
def settings_page(request: Request, db: Session = Depends(get_db, scope="function")):
    """Settings in the look of the Build page: defaults, prices and fees, hubs and structures."""
    from app.web.templating import render
    return render(request, "industry_settings.html", tab="settings", **build_page.settings_context(db))


@router.get("/prices")
def prices_page(request: Request, db: Session = Depends(get_db, scope="function")):
    """What the build on the list is priced at, what its products are counted at, and every
    price typed in by hand."""
    from app.services import mfg
    from app.services.build_parts import price_list as _price_list
    from app.web.templating import render
    ctx = _price_list(db, mfg.settings(db))
    db.commit()
    return render(request, "industry_prices.html", tab="prices", now=utcnow(), **ctx)


ALL_STEPS = [("blueprints", "Blueprints"), ("buy", "Buy"), ("haul", "Haul")]     # what "All builds" shows


@router.get("/all")
def all_first():
    return RedirectResponse(BASE + "/all/buy", status_code=307)


@router.get("/all/{step}")
async def all_page(step: str, request: Request, db: Session = Depends(get_db, scope="function")):
    """Every committed build added up: the blueprints, what to buy and what to haul for all of
    them at once. For reading, copying and asking the Orchard; a choice is changed on its build."""
    from app.web.templating import render
    keys = [k for k, _n in ALL_STEPS]
    if step not in keys:
        raise HTTPException(404)
    loop = asyncio.get_running_loop()
    ctx = await run_in_threadpool(build_page.all_builds, loop, db)
    return render(request, "industry_build_all.html", **{**ctx, "tab": "workspace", "step": step, "steps": ALL_STEPS})


@router.get("/{step}")
async def page(step: str, request: Request, db: Session = Depends(get_db, scope="function")):
    if step not in KEYS:
        raise HTTPException(404)
    i = KEYS.index(step)
    seen = dict(request.session.get("build_steps") or {})       # where each build was last looked at (this browser)
    here = _on_screen(db)
    if seen.get(here) != step:
        request.session["build_steps"] = {**{k: v for k, v in list(seen.items())[-11:] if k != here}, here: step}
    extra = {"tab": "workspace", "step": step, "steps": STEPS,
             "prev_step": STEPS[i - 1] if i else None, "next_step": STEPS[i + 1] if i + 1 < len(STEPS) else None}
    extra["whatif"] = request.query_params.get("whatif") == "1"
    loop = asyncio.get_running_loop()
    return await run_in_threadpool(planner_routes._build_page, loop, request, db, "industry_build.html", extra,
                                   lambda d, ctx: build_page.step_extras(d, ctx, step), step in LEAN)


overview = APIRouter(prefix="/industry/overview", dependencies=[Depends(require_user), Depends(bind_owner)])


@overview.get("")
def overview_page():
    """The Industry Overview is part of Home now: its "Needs you" list and the build's step
    track are there, and its task list is a drawer on the Build page."""
    return RedirectResponse("/", status_code=307)


@router.post("/janice")
async def janice_link(request: Request, db: Session = Depends(get_db, scope="function")):
    """A Janice appraisal of the shopping list on screen. -> {"url"} or {"error"}."""
    from fastapi.responses import JSONResponse

    from app.security import require_csrf
    from app.services import prices
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    text = str(form.get("text", "")).strip()
    key = prices.janice_key(db)
    db.commit()
    if not text or len(text) > 60_000:
        return JSONResponse({"error": "Nothing to send" if not text else "The list is too long"}, status_code=400)
    try:
        return {"url": await run_in_threadpool(prices.janice_create, text, key)}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=502)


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
        data.update(planner.holds(db, data))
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
    """Ask the Cherry Orchard for the blueprint copies this build is short of: as the character
    picked in the pop-up, contracted to the alt corp typed there (empty: to that character).
    Both are remembered for this account, so the next time the pop-up only asks to confirm."""
    from app.models import OrchardMember
    from app.security import require_csrf
    from app.services import orchard, owner
    from app.services.jump import _get_json, change_json
    from app.web.routes.manufacturing._common import _int
    from app.web.templating import flash
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    back = RedirectResponse(BASE + ("/all" if form.get("all") == "1" else "") + "/blueprints", status_code=303)
    chars, corp_name, _left_out = build_page.orchard_askers(db)
    if not chars:
        flash(request, f"None of your characters is in {corp_name}: only its members can ask the Orchard." if corp_name
              else "No character on this account to ask the Orchard as.")
        return back
    me = owner.current()
    saved = (_get_json(db, build_page.ORCHARD_ASK_KEY, {}) or {}).get(me) or {}
    asked_as = _int(form.get("character_id")) or saved.get("character_id")
    char = next((c for c in chars if c.character_id == asked_as), None)
    if char is None and len(chars) == 1:
        char = chars[0]                            # nobody else to ask as
    if char is None:
        flash(request, "Pick the character to ask the Orchard as.")
        return back
    to = " ".join(str(form.get("contract_to", "")).split())[:100]
    if to.lower() == (char.name or "").lower():
        to = ""                                    # itself: the default anyway
    to_id = await orchard.contract_to_id(to) if to else None       # the network first, the writes after
    # Remembered whatever comes of the request: the choice itself was made.
    change_json(db, build_page.ORCHARD_ASK_KEY, {}, lambda cur: {**cur, me: {"character_id": char.character_id, "contract_to": to}})
    db.commit()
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
        order = orchard.place_order(db, member, [{"id": ln["id"], "runs": ln["runs"]} for ln in ok],
                                    note="From the Build page", contract_to=to, contract_to_id=to_id)
    except orchard.OrchardError as e:
        db.rollback()
        flash(request, str(e))
        return back
    db.commit()
    copies = sum(ln["copies"] for ln in ok)
    flash(request, f"Asked the Orchard for {copies} cop{'ies' if copies != 1 else 'y'} "
                   f"of {len(ok)} blueprint{'s' if len(ok) != 1 else ''} as {char.name}"
                   + (f", contracted to {to}" if to else "") + f" (request {order.id})."
                   + (f" Left out: {', '.join(skipped[:5])}." if skipped else ""))
    return back