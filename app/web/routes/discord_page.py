"""The Discord page: the messages the bot keeps in channels (written here, with {variables}),
customers and their Discord accounts, quote outcomes, your own notifications, the bot's
settings and Janice, and logs of what it sent."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.config import get_settings
from app.db import get_db
from app.models import DiscordPost, DiscordTemplate, HaulCustomerDM, Notification
from app.security import require_csrf, require_user
from app.services import discord_posts as dp
from app.services import prefs
from app.web.templating import flash, render

router = APIRouter(prefix="/discord", dependencies=[Depends(require_user)])


# ------------------------------------------------------------------ Messages

@router.get("")
async def messages(request: Request, id: int = 0, db: Session = Depends(get_db)):
    posts = dp.ensure(db)
    db.commit()
    srv = await dp.server()
    picked = next((p for p in posts if p.id == id), posts[0] if posts else None)
    text, problems = dp.check(db, picked.kind, picked.body) if picked else ("", [])
    names = {c["id"]: c["name"] for c in srv["channels"]}
    templates = list(db.scalars(select(DiscordTemplate).where(DiscordTemplate.post_id == picked.id)
                                .order_by(DiscordTemplate.id))) if picked else []
    checks = await dp.channel_checks({cid: dp.needs_for(posts, cid) for cid in {dp.channel_of(p) for p in posts if dp.channel_of(p)}})
    return render(request, "discord_messages.html", dc_page="messages", posts=posts, picked=picked, preview=text,
                  templates=templates, checks=checks, groups=by_channel(posts, srv["channels"], checks, names),
                  problems=problems, variables=dp.reference(db), channels=srv["channels"], channel_names=names,
                  roles=srv["roles"], channel_of=dp.channel_of, state_of=dp.state_of, builtins=dp.BUILTINS,
                  default_channel=dp.default_channel, limit=dp.LIMIT.get(picked.kind, dp.MAX) if picked else dp.MAX)


@router.post("/preview")
async def preview(request: Request, db: Session = Depends(get_db)):
    """The editor's live preview: the text with its variables filled in, and anything wrong."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    text, problems = dp.check(db, str(form.get("kind") or dp.CUSTOM), str(form.get("body") or ""))
    return JSONResponse({"text": text, "problems": problems, "length": len(text)})


@router.post("/messages")
def new_message(request: Request, csrf: str = Form(""), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    dp.ensure(db)
    last = db.scalar(select(DiscordPost.position).order_by(DiscordPost.position.desc()).limit(1)) or 0
    p = DiscordPost(kind=dp.CUSTOM, name="New message", body="", position=last + 1,
                    channel_id=get_settings().discord_freight_channel_id)
    db.add(p)
    db.commit()
    return RedirectResponse(f"/discord?id={p.id}", status_code=303)


def by_channel(posts, channels: list[dict], checks: dict, names: dict) -> list[dict]:
    """The message list as Discord lays it out: one group per channel in the server's order
    (each with whether the bot can post there), its messages top to bottom as they sit in the
    channel (posted ones by Discord's message order, drafts after), then anything with no
    channel."""
    order = {c["id"]: i for i, c in enumerate(channels)}
    by: dict = {}
    for p in posts:
        by.setdefault(dp.channel_of(p), []).append(p)
    out = []
    for cid in sorted(by, key=lambda c: (c is None, order.get(c, len(order)), names.get(c, str(c or "")))):
        rows = sorted(by[cid], key=lambda p: (p.message_id is None, p.message_id or 0, p.position or 0, p.id))
        out.append({"id": cid, "name": names.get(cid) or (checks.get(cid) or {}).get("name") or (str(cid) if cid else None),
                    "check": checks.get(cid), "posts": rows})
    return out


def _channel(raw: str) -> int | None:
    raw = (raw or "").strip()
    return int(raw) if raw.isdigit() else None


@router.post("/messages/{pid}")
async def save_message(pid: int, request: Request, db: Session = Depends(get_db)):
    """Save the draft, and with `action`: publish (edit where it is), anew (post again at the
    bottom), remove (take it down), revert (back to what's live), delete (yours only)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    action = str(form.get("action") or "save")
    p = db.get(DiscordPost, pid)
    if p is None:
        return RedirectResponse("/discord", status_code=303)
    back = RedirectResponse(f"/discord?id={pid}", status_code=303)
    if action.startswith(("load:", "deltpl:")):
        t = db.get(DiscordTemplate, int(action.split(":")[1]) if action.split(":")[1].isdigit() else 0)
        if t is None or t.post_id != pid:
            return back
        if action.startswith("load:"):
            p.body = t.body
            flash(request, f"Loaded “{t.name}” into the draft · publish to use it")
        else:
            db.delete(t)
            flash(request, f"Template “{t.name}” deleted")
        db.commit()
        return back
    if action == "savetpl":
        if "body" in form:
            p.body = str(form.get("body") or "").replace("\r\n", "\n")
        name = (str(form.get("template_name") or "").strip() or "Saved " + dp.utcnow().strftime("%Y-%m-%d %H:%M"))[:80]
        db.add(DiscordTemplate(post_id=pid, name=name, body=p.body))
        db.commit()
        flash(request, f"Saved as template “{name}”")
        return back
    if action == "revert":
        p.body = p.live_body or p.body
        db.commit()
        flash(request, "Back to what's in Discord")
        return back
    if action in ("save", "publish", "anew"):
        if "body" in form:
            p.body = str(form.get("body") or "").replace("\r\n", "\n")
        if "name" in form:
            p.name = (str(form.get("name") or "").strip() or p.name)[:80]
        if "channel" in form:
            p.channel_id = _channel(str(form.get("channel")))
        db.commit()
        if action == "save":
            flash(request, "Draft saved" + (" · not in Discord until you publish" if p.message_id else ""))
            return back
        _text, problems = dp.check(db, p.kind, p.body)
        if problems:
            flash(request, "Not published: " + "; ".join(problems), "error")
            return back
        p.live_body = p.body
        db.commit()
    if action == "delete":
        if p.kind != dp.CUSTOM:
            flash(request, "Built-in messages can be taken down, not deleted", "error")
            return back
        if p.message_id:
            await dp.publish(pid, "remove")
        db.expire_all()
        db.delete(db.get(DiscordPost, pid))
        db.commit()
        flash(request, "Message deleted")
        return RedirectResponse("/discord", status_code=303)
    mode = {"publish": "update", "anew": "new", "remove": "remove"}.get(action)
    if mode is None:
        return back
    result = await dp.publish(pid, mode)
    flash(request, result, "error" if result.startswith(("Discord", "The bot", "No channel")) else "ok")
    return back


# ------------------------------------------------------------------ Customers and Quotes

@router.get("/customers")
def customers_page(request: Request, db: Session = Depends(get_db)):
    from app.services.hauling_v2 import customers, linking, setup
    return render(request, "discord_customers.html", dc_page="customers", groups=setup.groups(db), tiers=setup.TIERS,
                  names=setup.known_names(db), discord=setup.discord_users(db), lists=setup.lists(db),
                  show_markup=customers.show_markup, link_ready=get_settings().link_ready, login_paused=linking.paused())


@router.get("/quotes")
def quotes_page(request: Request, days: int = 30, db: Session = Depends(get_db)):
    from app.web.routes.hauling_v2 import winloss_page
    return winloss_page(request, days, db)


# ------------------------------------------------------------------ Notifications (your own DMs)

@router.get("/notifications")
def notifications_page(request: Request, db: Session = Depends(get_db)):
    from app.web.routes.settings import notifications
    return notifications(request, db)


@router.post("/notifications")
async def notifications_save(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, form.get("csrf"))
    await run_in_threadpool(prefs.save, db, {k: str(v) for k, v in form.items()})
    flash(request, "Notification preferences saved.")
    return RedirectResponse("/discord/notifications", status_code=303)


# ------------------------------------------------------------------ Bot

@router.get("/bot")
async def bot_page(request: Request, db: Session = Depends(get_db)):
    from app.services.hauling_v2 import setup
    from app.web.routes.hauling_v2 import _bot_ctx, _janice_ctx
    return render(request, "discord_bot.html", dc_page="bot", lists=setup.lists(db), bot=_bot_ctx(),
                  janice=_janice_ctx(db))


@router.post("/bot/posts")
async def bot_posts_now(request: Request, csrf: str = Form("")):
    """Bring every message the bot keeps up to date now, and say what happened."""
    from app.discord_bot import bot_posts
    require_csrf(request, csrf)
    out = await bot_posts()
    shown = {k: v for k, v in out.items() if v}
    bad = any(v.startswith(("failed", "Discord", "not ", "The bot")) for v in shown.values())
    flash(request, " · ".join(f"{k}: {v}" for k, v in shown.items()) or "Everything is up to date",
          "error" if bad else "ok")
    return RedirectResponse("/discord/bot", status_code=303)


# ------------------------------------------------------------------ Logs

@router.get("/logs")
def logs_page(request: Request, db: Session = Depends(get_db)):
    from sqlalchemy import func
    from app.models import HaulDiscordUser
    dms = db.scalars(select(HaulCustomerDM).order_by(HaulCustomerDM.id.desc()).limit(100)).all()
    names = {u.discord_user_id: (u.character_name or u.discord_name or str(u.discord_user_id))
             for u in db.scalars(select(HaulDiscordUser).where(
                 HaulDiscordUser.discord_user_id.in_({d.discord_user_id for d in dms})))} if dms else {}
    mine = db.scalars(select(Notification).order_by(
        func.coalesce(Notification.sent_at, Notification.created_at).desc()).limit(100)).all()
    posts = dp.ensure(db)
    db.commit()
    return render(request, "discord_logs.html", dc_page="logs", dms=dms, names=names, mine=mine, posts=posts,
                  state_of=dp.state_of, channel_of=dp.channel_of)
