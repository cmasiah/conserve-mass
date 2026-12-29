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


def settings_context(db: Session) -> dict:
    """What the Settings page shows: data freshness, the defaults, how things are priced and
    sold, and every hub with its structures."""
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
    seen = dict(request.session.get("build_steps") or {})       # where each build was last looked at (this browser)
    here = _on_screen(db)
    if seen.get(here) != step:
        request.session["build_steps"] = {**{k: v for k, v in list(seen.items())[-11:] if k != here}, here: step}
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


def projects_view(db: Session, data: dict, projects: list) -> dict:
    """What the Projects drawer shows: the list as it stands (what it holds, the saved project
    it came from, and whether it has changed since), and every saved project with what it
    holds. {current: {...}, rows: [...]}."""
    from app.services import mfg
    from app.web.routes.manufacturing._common import same_build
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


def _step_extras(db: Session, ctx: dict, step: str) -> None:
    """What one step shows that the others do not: only worked out on that step."""
    from app.services import mfg
    _tasks(db, ctx)                      # the task list, in step with the plan: a drawer on every step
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
    """The task list of the build on screen, brought in step with its plan (no page lists it
    since the Manufacturing page went; it is kept in step until that is decided), and the
    saved projects for the Projects pop-up."""
    from app.services import mfg_supply, mfg_tasks
    ctx["projects"] = _projects(db)
    data = ctx.get("data") or {}
    if ctx.get("res") is not None and ctx.get("_tasks"):
        mfg_tasks.sync_build(db, ctx["res"], data, ctx["projects"], *ctx["_tasks"])
        db.commit()
    ctx.update(mfg_tasks.view(db, data, ctx["projects"]))
    ctx["local_ship"] = mfg_supply.local_ship


@overview.get("")
def overview_page():
    """The Industry Overview is part of Home now: its "Needs you" list and the build's step
    track are there, and its task list is a drawer on the Build page."""
    return RedirectResponse("/", status_code=307)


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
        data["_reserved"] = planner.held_for(db, data)
        return {t for t, n in mfg.compute(db, data, compare_split=False).plan.buy.items() if n > 0}
    want = await run_in_threadpool(ids)
    db.commit()
    if want:
        try:
            await asyncio.wait_for(prices.ensure_hubs(want, force=bool(form.get("again"))), 25)
        except asyncio.TimeoutError:
            pass                                                        # what arrived in time is shown
    return RedirectResponse(BASE + "/buy#bw-hubs", status_code=303)


ORCHARD_ASK_KEY = "build:orchard-ask"      # {account id: {"character_id": n, "contract_to": "an alt corp"}}


def _my_characters(db: Session) -> list:
    """This account's characters, its main first, then by name."""
    from app.models import Account, Character
    from app.services import owner
    acct = db.get(Account, owner.current()) if owner.current() else None
    main = acct.main_character_id if acct else None
    chars = list(db.scalars(select(Character).where(Character.account_id == owner.current())))
    return sorted(chars, key=lambda c: (c.character_id != main, (c.name or "").lower()))


def _orchard_askers(db: Session) -> tuple[list, str, int]:
    """(this account's characters that may ask the Orchard, the Orchard corporation's name,
    how many of the account's characters are left out). Only members of the corporation the
    Orchard is for can place a request, exactly as on its own website; where the copies are
    contracted to is typed separately. With no corporation chosen yet, nobody is left out."""
    from app.services import orchard
    corp_id, corp_name = orchard.corp(db)
    mine = _my_characters(db)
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
    chars, corp_name, left_out = _orchard_askers(db)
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
    back = RedirectResponse(BASE + "/blueprints", status_code=303)
    chars, corp_name, _left_out = _orchard_askers(db)
    if not chars:
        flash(request, f"None of your characters is in {corp_name}: only its members can ask the Orchard." if corp_name
              else "No character on this account to ask the Orchard as.")
        return back
    me = owner.current()
    saved = (_get_json(db, ORCHARD_ASK_KEY, {}) or {}).get(me) or {}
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
    to_id = await orchard.corp_id_of(to) if to else None       # the network first, the writes after
    # Remembered whatever comes of the request: the choice itself was made.
    change_json(db, ORCHARD_ASK_KEY, {}, lambda cur: {**cur, me: {"character_id": char.character_id, "contract_to": to}})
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