"""Dashboard, contracts, customers, characters, system pages."""
import asyncio
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db, utcnow
from app.esi.sso import scopes_for as sso_scopes_for
from app.discord_bot import bot
from app.esi import usage as esi_usage
from app.esi.sso import (
    COURIER_SCOPES, CORP_INDUSTRY_SCOPES, PERSONAL_SCOPES, PROFILE_LABELS,
)
from app.models import (
    Character, Contract, Corporation, EntityName, Notification,
)
from app.security import local_path, require_csrf, require_user
from app.services.backup import run_backup
from app.services import characters as char_svc, corps as corps_svc, home as home_svc, sync_info, updater, version
from app.services import structures as structures_svc
from app.services.notifier import enqueue
from app.web.routes.manufacturing._common import bind_owner
from app.web.templating import flash, render

router = APIRouter(dependencies=[Depends(require_user)])


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


@router.get("/", dependencies=[Depends(bind_owner)])        # the build on your list belongs to your account
async def home(request: Request, db: Session = Depends(get_db, scope="function")):
    from fastapi.concurrency import run_in_threadpool
    return await run_in_threadpool(_home_page, asyncio.get_running_loop(), request, db)


def _home_page(loop, request: Request, db: Session):
    info = version.cached()
    data = home_svc.build(db, bot_configured=bot.configured, bot_ready=bot.is_ready_for_dm(),
                          update_available=info.update_available, latest=info.latest_label)
    data["needs"] = _needs_you(loop, request, db, data["hauling"])
    from app.web.routes.workspace import STEPS
    data["steps"] = STEPS
    return render(request, "home.html", **data)


def _needs_you(loop, request: Request, db: Session, hauling) -> dict:
    """Home's "Needs you" list and the build's step track, from the figures the Build page
    draws. Kept for a moment (needs_you.kept): any saved change builds it again at once."""
    from app.db import write_generation
    from app.services import needs_you, owner
    from app.web import timing

    def make() -> dict:
        from app.web.routes import planner as planner_routes
        with timing.span("needs"):
            ctx = planner_routes.build_ctx(loop, request, db, {"tab": "home"}, None, True, fetch=False)
            return needs_you.build(db, ctx, needs_you.jobs(db), hauling)
    return needs_you.kept((owner.current(), write_generation()), make)


def _game_ok(db: Session) -> bool:
    """A sign-in has granted the in-game buttons, notifications and mining scopes before."""
    from app.esi.sso import GAME_OK_KEY
    from app.models import Setting
    return db.get(Setting, GAME_OK_KEY) is not None


BREAKDOWNS = {
    "delivered": ("Delivered, last 30 days", "Couriers completed and bulk-job earnings in the last 30 days."),
    "moved": ("Moved", "Volume of delivered couriers and delivered bulk jobs."),
    "collateral": ("Collateral / value moved, last 30 days", "Collateral of couriers delivered in the last 30 days; "
                   "for delivered bulk jobs the return collateral you set, else the goods' Jita buy value."),
    "exposure": ("In transit and exposure now", "Couriers you've accepted but not delivered, with their "
                 "collateral, and bulk jobs whose goods are in your hands."),
}


@router.get("/contracts/{contract_id}")
def contract_detail(contract_id: int):
    """Old links (home page, ledger, bookmarks): the Contracts list with this contract's pop-up open."""
    return RedirectResponse(f"/contracts?open={contract_id}", status_code=303)


@router.get("/contracts/{contract_id}/window")
def contract_window(request: Request, contract_id: int, db: Session = Depends(get_db, scope="function")):
    """The contract laid out like the in-game window (loaded into a pop-up on the Inbox)."""
    import json as _json

    from app.models import Corporation, EntityName
    from app.models.manufacturing import SdeType
    c = db.get(Contract, contract_id)
    if not c:
        raise HTTPException(404)
    try:
        raw = _json.loads(c.raw_json or "{}")
    except ValueError:
        raw = {}
    av = (raw.get("availability") or "").lower()
    assignee = c.assignee_id or raw.get("assignee_id")
    corp = db.get(Corporation, c.corporation_id)
    an = None
    if assignee:
        row = db.get(Corporation, assignee) or db.get(EntityName, assignee)
        an = row.name if row else str(assignee)
    avail = {"public": "Public", "personal": "Private", "corporation": "Private",
             "alliance": "Private"}.get(av, "Private")
    if avail == "Private" and an:
        avail += f" - {an}"
    items = []
    tids = {i.type_id for i in c.items}
    types = {t.type_id: t for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(tids)))} if tids else {}
    from app.services import mfg as mfg_svc
    groups = mfg_svc.group_names(db) if tids else {}
    cats = mfg_svc.category_names(db) if tids else {}
    from app.services.assets import type_names
    names = type_names(db, tids) if tids else {}
    for i in c.items:
        t = types.get(i.type_id)
        items.append({"type_id": i.type_id, "name": (t.name if t else None) or names.get(i.type_id) or f"Type {i.type_id}",
                      "qty": i.quantity, "bpc": i.is_bpc, "included": i.is_included,
                      "group": groups.get(t.group_id, "") if t else "",
                      "category": cats.get(t.category_id, "") if t and t.category_id else "",
                      "value": (i.unit_value or 0) * i.quantity})
    got = [i for i in items if i["included"]]
    give = [i for i in items if not i["included"]]
    title = (f"{len(got) + len(give)} items" if len(got) + len(give) > 1 else
             (got or give)[0]["name"] if got or give else c.from_name)
    kind_label = {"courier": "Courier", "item_exchange": "Item exchange", "auction": "Auction"}.get(c.type, c.type)
    if c.type == "courier":
        a, b = (c.start_location.system_name if c.start_location else "?"), (c.end_location.system_name if c.end_location else "?")
        title = f"{a} → {b}"
    return render(request, "contract_window.html", c=c, avail=avail, contractor=an or (corp.name if corp else ""),
                  got=got, give=give, title=title, kind_label=kind_label, now=utcnow())


CHAR_TABS = (("list", "Characters"), ("implants", "Implants"), ("skills", "Skills"),
             ("queues", "Queues"))


def sso_catalog() -> list[dict]:
    """The two boxes on the Add characters panel."""
    from app.esi.sso import full_scopes
    blurbs = {"personal": "Reads only the character's own data, personal hangars, jobs.",
              "industry": "Grants all the {member} roles, plus corporation contracts, jobs, divisions, hangars. "
                          "Requires in-game Director roles."}
    from app.esi.sso import DIRECTOR_CATALOG, MEMBER_CATALOG
    # Director+ shows what it adds on its own first, then everything the Member role includes.
    sections = {"personal": [("", MEMBER_CATALOG)],
                "industry": [("Director+ adds", DIRECTOR_CATALOG), ("Member roles", MEMBER_CATALOG)]}
    return [{"profile": p, "label": PROFILE_LABELS[p], "blurb": blurbs[p],
             "sections": sections[p], "count": len(full_scopes(p))}
            for p in ("personal", "industry")]


@router.get("/characters")
def characters(request: Request, tab: str = "list", db: Session = Depends(get_db, scope="function")):
    from app.services import charinfo
    tab = tab if tab in dict(CHAR_TABS) else "list"
    from app.services import accounts
    chars = db.scalars(select(Character).order_by(Character.is_admin.desc(),
                                                  Character.name)).all()
    my_account = request.session["user"].get("account_id") or accounts.ensure(
        db, request.session["user"]["character_id"])
    main_id = accounts.main_of(db, my_account)
    # Skills, Queues and Implants only list characters whose Skills tracking is on.
    shown = [c for c in chars if c.track_skills] if tab in ("implants", "skills", "queues") else chars
    hidden = len(chars) - len(shown)
    corp = corps_svc.home_corp(db)
    corp_ids = {c.corporation_id for c in chars if c.corporation_id}
    corp_names = {e.entity_id: e.name for e in db.scalars(
        select(EntityName).where(EntityName.entity_id.in_(corp_ids)))}
    corp_names.update({c.corporation_id: c.name for c in db.scalars(select(Corporation))
                       if c.name})
    corp_list = sorted(db.scalars(select(Corporation)).all(),
                       key=lambda c: (not c.is_home, not c.is_tracked, c.name or ""))
    by_corp: dict[int, list] = {}
    for c in chars:
        by_corp.setdefault(c.corporation_id, []).append(c)
    from app.services import orchard
    return render(request, "characters.html", main_id=main_id, my_account=my_account,
                  orchard_corp_id=orchard.corp(db)[0],
                  chars=chars, shown=shown, hidden=hidden,
                  corp=corp, corp_names=corp_names,
                  corp_list=corp_list, by_corp=by_corp,
                  toggles=char_svc.TOGGLES, missing={c.character_id: char_svc.missing_scopes(c)
                                                     for c in chars},
                  tracking={c.character_id: {t.key: char_svc.is_on(c, t.key) for t in char_svc.TOGGLES}
                            for c in chars},
                  optional={c.character_id: char_svc.optional_missing(c) for c in chars},
                  scope_sum={c.character_id: char_svc.scope_summary(c) for c in chars},
                  catalog=sso_catalog(), game_ok=_game_ok(db),
                  courier_scopes=set(COURIER_SCOPES), personal_scopes=set(PERSONAL_SCOPES),
                  corp_scopes=set(CORP_INDUSTRY_SCOPES), tab=tab, tabs=CHAR_TABS,
                  implants=charinfo.implant_rows(db, shown) if tab == "implants" else {},
                  skills=charinfo.skill_rows(db, shown) if tab == "skills" else {},
                  queues=charinfo.queue_rows(db, shown) if tab == "queues" else {},
                  accel=charinfo.accelerators(db, chars), alpha_ids=charinfo.alpha_flags(db, shown),
                  now=utcnow(), sync_feeds=sync_info.feeds(db, "industry"))


def accounts_main(db, account_id):
    from app.services import accounts
    return accounts.main_of(db, account_id)


@router.get("/characters/{character_id}/card")
def character_card(request: Request, character_id: int, db: Session = Depends(get_db, scope="function")):
    """Detail card for one character (opened as a dialog from the Characters tabs)."""
    from app.services import charinfo
    from app.web.templating import csrf_token, templates
    ch = db.get(Character, character_id)
    if not ch:
        raise HTTPException(404)
    corp = db.get(EntityName, ch.corporation_id) if ch.corporation_id else None
    corp_row = db.get(Corporation, ch.corporation_id) if ch.corporation_id else None
    return templates.TemplateResponse(request, "partials/char_card.html", {
        "ch": ch, "corp_name": (corp_row.name if corp_row and corp_row.name else
                                corp.name if corp else ""),
        "imp": charinfo.implant_rows(db, [ch])[character_id],
        "sk": charinfo.skill_rows(db, [ch])[character_id],
        "q": charinfo.queue_rows(db, [ch])[character_id],
        "scopes": char_svc.scope_summary(ch),
        "relink": f"/auth/login?profile={'industry' if ch.link_role == 'director' else 'personal'}&clones=1&more=1",
        "now": utcnow(), "csrf": csrf_token(request)})


@router.post("/characters/{character_id}/accelerator")
def set_accelerator(request: Request, character_id: int, csrf: str = Form(""),
                    days: str = Form(""), hours: str = Form(""), bonus: str = Form(""),
                    clear: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """When this character's cerebral accelerator runs out (ESI doesn't say)."""
    from app.services import charinfo
    require_csrf(request, csrf)
    if not db.get(Character, character_id):
        raise HTTPException(404)

    def num(v):
        try:
            return max(0.0, float(str(v).strip() or 0))
        except ValueError:
            return 0.0
    left = timedelta(days=num(days), hours=num(hours))
    ends = None if clear or not left else utcnow() + left
    charinfo.set_accelerator_end(db, character_id, ends, int(num(bonus)))
    db.commit()
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"ok": True})
    return _redirect("/characters?tab=implants#chars")


@router.post("/characters/{character_id}/track")
def set_tracking(request: Request, character_id: int, csrf: str = Form(""),
                 what: str = Form(""), on: str = Form(""), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    char = db.get(Character, character_id)
    if char is None or what not in char_svc.BY_KEY:
        raise HTTPException(404)
    enabled = on == "1"
    char_svc.set_tracking(db, char, what, enabled)
    db.commit()
    if request.headers.get("x-requested-with") == "fetch":     # flipped in place by the page
        return JSONResponse({"ok": True})
    flash(request, f"{char.name}: {char_svc.BY_KEY[what].label} "
                   f"{'on' if enabled else 'off'}.")
    return _redirect(f"/characters#c{character_id}")


@router.post("/characters/{character_id}/queue-alerts")
def set_queue_alerts(request: Request, character_id: int, csrf: str = Form(""),
                     on: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """Warn (or not) when this character's skill queue is empty or paused."""
    require_csrf(request, csrf)
    char = db.get(Character, character_id)
    if char is None:
        raise HTTPException(404)
    char.queue_alerts = on == "1"
    db.commit()
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"ok": True, "on": char.queue_alerts})
    return _redirect(f"/characters?tab=queues#q{character_id}")


@router.get("/characters/linked")
def character_linked(request: Request):
    """After one EVE login: say who was added, then Add another or Finish."""
    last = request.session.get("linked_last")
    if not last:
        return _redirect("/characters")
    choice = request.session.get("link_choice") or {}
    return render(request, "link_done.html", who=last,
                  profile_label=PROFILE_LABELS.get(choice.get("profile"), ""))


@router.get("/characters/link-next")
def link_next(request: Request):
    """Add another character with the same permissions as the last one."""
    from urllib.parse import urlencode
    choice = request.session.get("link_choice")
    if not choice:
        return _redirect("/characters")
    q = urlencode([("profile", choice["profile"])] + [("scope", sc) for sc in choice["scopes"]])
    return _redirect(f"/auth/login?{q}")


@router.post("/characters/linked/finish")
def link_finish(request: Request, csrf: str = Form("")):
    require_csrf(request, csrf)
    request.session.pop("linked_last", None)
    request.session.pop("link_choice", None)
    return _redirect("/characters")


@router.post("/characters/{character_id}/main")
def make_main(request: Request, character_id: int, csrf: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """Make this character the main of your account. Everything saved stays with the account."""
    from app.services import accounts
    require_csrf(request, csrf)
    user = request.session["user"]
    aid = user.get("account_id") or accounts.ensure(db, user["character_id"])
    char = db.get(Character, character_id)
    if char is None or not accounts.set_main(db, aid, character_id):
        flash(request, "That character isn't on your account.", "error")
    else:
        db.commit()
        flash(request, f"{char.name} is your main now.")
    return _redirect(f"/characters#c{character_id}")


@router.post("/characters/{character_id}/role")
def set_role(request: Request, character_id: int, csrf: str = Form(""), role: str = Form(""),
             db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    char = db.get(Character, character_id)
    if char is None or role not in ("member", "director"):
        raise HTTPException(404)
    char.link_role = role
    db.commit()
    if role == "director" and not set(CORP_INDUSTRY_SCOPES) <= (
            char.token.scope_set if char.token else set()):
        flash(request, f"{char.name} is Director+ now, but its login doesn't include the corp "
                       "scopes yet. Re-link it with Director+ to grant them.", "error")
    else:
        flash(request, f"{char.name} is now {'Director+' if role == 'director' else 'a Member'}"
                       f"{': its token can read corp data' if role == 'director' else ': personal data only'}.")
    return _redirect(f"/characters#c{character_id}")


@router.post("/corporations/{corporation_id}/copy-jobs")
def set_corp_copy_jobs(request: Request, corporation_id: int, csrf: str = Form(""),
                       on: str = Form(""), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    corp = db.get(Corporation, corporation_id)
    if corp is None:
        raise HTTPException(404)
    from app.services import orchard
    if on == "1" and corporation_id != orchard.corp(db)[0]:
        flash(request, "Copy jobs are only read for the Cherry Orchard's own corporation.")
        return _redirect("/characters#corps")
    corps_svc.set_copy_jobs(db, corp, on == "1")
    db.commit()
    label = corp.name or corp.corporation_id
    flash(request, f"{label}'s copying jobs will show on the Orchard's blueprint tiles after the next "
                   "industry sync. Nothing else of its jobs is read." if on == "1" else
                   f"{label}'s copying jobs are no longer read.")
    return _redirect("/characters#corps")


@router.post("/corporations/{corporation_id}/track")
def set_corp_tracking(request: Request, corporation_id: int, csrf: str = Form(""),
                      on: str = Form(""), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    corp = db.get(Corporation, corporation_id)
    if corp is None:
        raise HTTPException(404)
    corps_svc.set_tracked(db, corp, on == "1")
    db.commit()
    label = corp.name or corp.corporation_id
    flash(request, f"Corp data for {label} switched on. It syncs on the next industry run "
                   "(or press Sync Now on the Slots page)." if on == "1" else
                   f"Corp data for {label} switched off and cleared. Its members' personal "
                   "data still syncs.")
    return _redirect("/characters#corps")


def _onboard_profile(value: str | None) -> str:
    return value if value in ("personal", "industry") else "industry"


@router.get("/characters/onboard/start")
def onboard_start(request: Request, profile: str = "industry", clones: int = 0, more: int = 0):
    """Start bulk linking: every EVE login comes back to the onboarding page."""
    profile = _onboard_profile(profile)
    request.session["onboard"] = {"linked": [], "profile": profile, "clones": bool(clones),
                                  "more": bool(more)}
    return _redirect(f"/auth/login?profile={profile}{'&clones=1' if clones else ''}{'&more=1' if more else ''}")


@router.get("/characters/onboard")
def onboard(request: Request, db: Session = Depends(get_db, scope="function")):
    state = request.session.get("onboard")
    if state is None:
        return _redirect("/characters")
    profile = _onboard_profile(state.get("profile"))
    clones = bool(state.get("clones"))
    from app.esi.sso import enabled_groups
    on = enabled_groups(db)
    need = set(sso_scopes_for(profile, clones or on["clones"], bool(state.get("more")) or on["more"],
                              on["loc"]))
    chars = db.scalars(select(Character).order_by(Character.name)).all()
    ready = [c for c in chars if c.token and c.token.is_valid and need <= c.token.scope_set]
    pending = [c for c in chars if c not in ready]
    return render(request, "onboard.html", linked=state.get("linked", []), ready=ready,
                  pending=pending, total=len(chars), profile=profile, clones=clones,
                  more=bool(state.get("more")),
                  profile_label=PROFILE_LABELS[profile])


@router.post("/characters/onboard/stop")
def onboard_stop(request: Request, csrf: str = Form("")):
    require_csrf(request, csrf)
    state = request.session.pop("onboard", None) or {}
    n = len(state.get("linked", []))
    flash(request, f"Linked {n} character{'s' if n != 1 else ''}. Skills and jobs sync within "
                   "minutes, blueprints within the hour (Sync Now on the Slots page explains the "
                   "timing).")
    return _redirect("/characters")


@router.post("/characters/{character_id}/sync")
def set_sync_character(request: Request, character_id: int, csrf: str = Form(""),
                       db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    corp = corps_svc.home_corp(db)
    char = db.get(Character, character_id)
    if not corp or not char or char.corporation_id != corp.corporation_id:
        flash(request, "That character isn't in the tracked corporation.", "error")
    else:
        corp.sync_character_id = character_id
        db.commit()
        flash(request, f"{char.name} is now the contract poller: corp contracts are read "
                       "with its ESI token.")
    return _redirect("/characters")


@router.post("/characters/{character_id}/delete")
def delete_character(request: Request, character_id: int, csrf: str = Form(""),
                     db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    char = db.get(Character, character_id)
    if char and char.account_id and accounts_main(db, char.account_id) == character_id:
        # Anyone's main, not only yours: removing it would leave that person's account without
        # the character it logs in as.
        mine = char.account_id == request.session["user"].get("account_id")
        flash(request, "That's your main. Make another character your main first." if mine else
              f"{char.name} is the main of someone else's account: only they can change that.", "error")
    elif char and character_id != request.session["user"]["character_id"]:
        char_svc.remove(db, char)
        db.commit()
        flash(request, f"Removed {char.name}, its ESI token and its synced skills, jobs and "
                       "blueprints. Link it again any time to bring it back.")
    else:
        flash(request, "You can't remove the character you're logged in as.", "error")
    return _redirect("/characters")


def _system_ctx(db: Session) -> dict:
    """What the System page's status tiles show (also re-rendered alone by /system/tiles)."""
    from app.services import prices as prices_svc
    s = get_settings()
    backups = sorted(s.backup_dir.glob("conserve-mass-*.db"), reverse=True)[:5] \
        if s.backup_dir.exists() else []
    backup_at = datetime.fromtimestamp(backups[0].stat().st_mtime, tz=timezone.utc) if backups else None
    version.refresh_soon()          # never waits on GitHub: the scheduler keeps this fresh
    failed_n = db.scalar(select(func.count()).select_from(Notification).where(Notification.status == "failed")) or 0
    jk = prices_svc.janice_key(db)
    return dict(backups=backups, backup_at=backup_at, failed_n=failed_n, janice_tail=jk[-4:] if jk else "",
                settings=s, bot_ready=bot.is_ready_for_dm(), bot_configured=bot.configured,
                ver=version.cached(), upd=updater.status(), now=utcnow(),
                esi_usage=esi_usage.summary(), esi_expected=sync_info.expected_per_hour(db))


@router.get("/system")
async def system(request: Request, db: Session = Depends(get_db, scope="function")):
    return render(request, "system.html", **_system_ctx(db), esi_limits=esi_usage.limits(),
                  char_names={c.character_id: c.name for c in db.scalars(select(Character))},
                  unnamed=structures_svc.unnamed(db))


@router.get("/system/tiles")
def system_tiles(request: Request, db: Session = Depends(get_db, scope="function")):
    """Just the status tiles, polled by the System page so they change without a reload."""
    from app.web.templating import csrf_token, templates
    # Not render(): that would use up a message waiting for the next page.
    return templates.TemplateResponse(request, "partials/system_tiles.html",
                                      {**_system_ctx(db), "csrf": csrf_token(request), "user": request.session.get("user")},
                                      headers={"Cache-Control": "no-store"})


@router.get("/system/live")
def system_live(request: Request, db: Session = Depends(get_db, scope="function")):
    """Builds and ESI, polled by the System page with the tiles."""
    from app.web.templating import csrf_token, templates
    return templates.TemplateResponse(
        request, "partials/system_live.html",
        {**_system_ctx(db), "csrf": csrf_token(request), "esi_limits": esi_usage.limits(),
         "char_names": {c.character_id: c.name for c in db.scalars(select(Character))},
         "unnamed": structures_svc.unnamed(db)},
        headers={"Cache-Control": "no-store"})


@router.get("/system/updater")
def system_updater(request: Request):
    """The host updater's setup steps and last output, for the pop-up on the System page."""
    from app.web.templating import templates
    upd = updater.status()
    title = ("Last update output" if upd.installed else "Fix the host updater" if upd.last_seen
             else "Set up one-click updates")
    return templates.TemplateResponse(request, "partials/system_updater_pop.html", {"upd": upd, "title": title},
                                      headers={"Cache-Control": "no-store"})


@router.post("/system/check-updates")
async def check_updates(request: Request, csrf: str = Form("")):
    require_csrf(request, csrf)
    info = await version.check(force=True)
    if info.error:
        flash(request, info.error, "error")
    elif info.update_available:
        flash(request, info.available_text, "update")
    else:
        flash(request, f"You're up to date ({info.current_label}).", "update-ok")
    return _redirect("/system")


@router.get("/system/version.json")
def version_json():
    """Every page's update bar polls this: the cached answer only, never a GitHub call."""
    version.refresh_soon()
    info = version.cached()
    st = updater.status()
    return JSONResponse({**version.as_json(info), "can_update": st.installed if info.update_available else False,
                         "updater": "active" if st.installed else ("stopped" if st.last_seen else "not installed"),
                         "pending": bool(st.pending)})


@router.get("/system/version-status")
async def version_status():
    """Looks at GitHub again (used while a new build is still being made)."""
    info = await version.check(force=version.may_force())
    return JSONResponse({"update_available": info.update_available, "building": bool(info.building)})


@router.get("/system/update-status")
def update_status():
    st = updater.status()
    return JSONResponse({"version": version.cached().current_label, "pending": st.pending,
                         "result": st.last_result, "finished": st.last_finished})


@router.post("/system/update-now")
def update_now(request: Request, csrf: str = Form("")):
    require_csrf(request, csrf)
    st = updater.status()
    if not st.installed:
        flash(request, "The host updater isn't running yet, so the app can't update itself. "
                       "See 'Set up one-click updates' below.", "error")
        return _redirect("/system")
    if not st.pending:
        updater.request_update(request.session["user"]["name"])
    return _redirect("/system?updating=1")


@router.post("/system/rollback")
def rollback(request: Request, csrf: str = Form(""), tag: str = Form("")):
    """Switch to one exact earlier build (until the next normal update)."""
    require_csrf(request, csrf)
    st = updater.status()
    known = {b["tag"] for b in version.cached().builds}
    if not version.valid_rollback_tag(tag) or tag not in known:
        flash(request, "That build isn't in the list of available builds.", "error")
    elif not st.installed or st.watcher_version < updater.ROLLBACK_WATCHER:
        flash(request, "The host updater needs one normal update first before it can roll "
                       "back (it picks up the newer updater script then).", "error")
    elif st.pending:
        flash(request, "An update is already in progress.", "error")
    else:
        updater.request_update(request.session["user"]["name"], tag=tag)
        return _redirect("/system?updating=1")
    return _redirect("/system")


@router.post("/system/test-discord")
def test_discord(request: Request, csrf: str = Form(""), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    enqueue(db, ref=f"test:{utcnow().timestamp()}", kind="test", title="👋 Test from Conserve Mass",
            body="If you can read this, Discord DMs are working.")
    db.commit()
    flash(request, "Test message queued. It should arrive in Discord within ~20 seconds.")
    return _redirect("/system")


@router.post("/system/sync-now")
def sync_now(request: Request, csrf: str = Form(""), back: str = Form(""), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    from app.jobs.scheduler import trigger_sync_now
    trigger_sync_now()
    flash(request, sync_info.pressed_message(db, "contracts"))
    return _redirect(local_path(back, "/hauling-v2"))


@router.post("/system/structures/all/{action}")
def structure_bulk(action: str, request: Request, csrf: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """Every unnamed structure at once: stop asking, or try all again."""
    require_csrf(request, csrf)
    from app.services import structures
    if action == "stop":
        flash(request, f"Stopped asking about {structures.stop_all(db)} structures.")
    elif action == "retry":
        flash(request, f"{structures.try_all(db)} structures will be asked about again on the next sync.")
    db.commit()
    return _redirect("/system#structures")


@router.post("/system/structures/{location_id}/{action}")
def structure_action(location_id: int, action: str, request: Request, csrf: str = Form(""),
                     db: Session = Depends(get_db, scope="function")):
    """Per unnamed structure: stop asking ESI about it for good, or ask again from scratch."""
    require_csrf(request, csrf)
    from app.services import structures
    if action == "stop" and structures.stop_asking(db, location_id):
        flash(request, "Stopped asking about that structure.")
    elif action == "retry" and structures.try_again(db, location_id):
        flash(request, "It will be asked about again on the next sync.")
    db.commit()
    return _redirect("/system#structures")


@router.get("/system/sync-status")
def sync_status(group: str = "contracts"):
    """Polled by the Sync Now button: is the sync still running, and when did it last finish."""
    from fastapi.responses import JSONResponse
    from app.jobs.scheduler import sync_status as _status
    return JSONResponse(_status(group))


@router.post("/system/sync-all")
def sync_all(request: Request, csrf: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """System page: check every feed now (contracts, skills/implants, jobs, blueprints,
    assets). ESI still serves its cached copy until that expires; the message says when."""
    require_csrf(request, csrf)
    from app.jobs.scheduler import trigger_industry_now, trigger_sync_now
    trigger_sync_now()
    trigger_industry_now()
    flash(request, sync_info.pressed_message(db, "contracts") + " "
          + sync_info.pressed_message(db, "industry"))
    return _redirect("/system")


@router.post("/system/backup-now")
async def backup_now(request: Request, csrf: str = Form("")):
    require_csrf(request, csrf)
    path = await asyncio.to_thread(run_backup)
    flash(request, f"Backup written: {path}")
    return _redirect("/system")


@router.post("/system/retry-failed")
def retry_failed(request: Request, csrf: str = Form(""), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    for n in db.scalars(select(Notification).where(Notification.status == "failed")):
        n.status, n.attempts = "pending", 0
    db.commit()
    flash(request, "Failed notifications re-queued.")
    return _redirect("/system")
