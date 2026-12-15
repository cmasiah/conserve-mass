"""The Discord page. Messages is the bot's command centre: whether it's online, orders open or
paused, and everything it says in one place: announcements you send, the messages it keeps in
channels, the private messages it sends customers and its replies when it won't quote, each
written here with {variables} and a live preview; its settings and the Janice key at the foot.
Then customers and their Discord accounts, quote outcomes, your own notifications and logs."""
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

def _command(db: Session) -> dict:
    """The bar across the top: the bot, orders, settings, the DM budget."""
    from datetime import timedelta

    from sqlalchemy import func

    from app.db import utcnow
    from app.services.hauling_v2 import status_board
    from app.web.routes.hauling_v2 import _bot_ctx, _janice_ctx
    try:
        from app.discord_bot import bot
        online = bool(bot.is_ready())
        latency = round(bot.latency * 1000) if online and bot.latency == bot.latency else None   # NaN before the first beat
    except Exception:  # noqa: BLE001 — no token, or the bot isn't built
        online, latency = False, None
    cfg = _bot_ctx()
    hour = utcnow() - timedelta(hours=1)
    sent = db.scalar(select(func.count(HaulCustomerDM.id)).where(HaulCustomerDM.status == "sent", HaulCustomerDM.sent_at >= hour)) or 0
    queued = db.scalar(select(func.count(HaulCustomerDM.id)).where(HaulCustomerDM.status == "pending")) or 0
    return {"online": online, "latency": latency, "orders": status_board.orders(db),
            "wired": [(label.title(), on) for label, on in cfg["wired"]],
            "missing": [label.title() for label, on in cfg["wired"] if not on],
            "limits": cfg, "dm_sent": sent, "dm_queued": queued, "janice": _janice_ctx(db)}


def _pick(sel: str, id: int, posts: list) -> tuple[str, object]:
    """What `sel` points at: ("announce", None), ("post", post), ("text", key)."""
    from app.services.hauling_v2 import bot_texts
    if id:
        sel = f"post:{id}"
    if sel in ("announce", "quips"):
        return sel, None
    if sel == "status":
        st = next((p for p in posts if p.kind == dp.STATUS), None)
        if st is not None:
            return "post", st
    if sel.startswith("text:") and sel[5:] in bot_texts.TEXTS:
        return "text", sel[5:]
    if sel.startswith("post:") and sel[5:].isdigit():
        got = next((p for p in posts if p.id == int(sel[5:])), None)
        if got is not None:
            return "post", got
    return "announce", None


@router.get("")
async def messages(request: Request, sel: str = "", id: int = 0, edit: int = 0, db: Session = Depends(get_db)):
    """Messages: the command centre. The rail lists everything the bot says; the right side
    edits the one picked, with a live preview."""
    from app.services.hauling_v2 import announce, bot_texts
    posts = dp.ensure(db)
    db.commit()
    srv = await dp.server()
    names = {c["id"]: c["name"] for c in srv["channels"]}
    checks = await dp.channel_checks({cid: dp.needs_for(posts, cid) for cid in {dp.channel_of(p) for p in posts if dp.channel_of(p)}})
    what, picked = _pick(sel, id, posts)
    ctx = {"dc_page": "messages", "posts": posts, "groups": by_channel(posts, srv["channels"], checks, names),
           "checks": checks, "texts": bot_texts.rows(db), "text_groups": bot_texts.GROUPS, "what": what,
           "cmd": _command(db), "channels": srv["channels"], "channel_names": names, "roles": srv["roles"],
           "channel_of": dp.channel_of, "state_of": dp.state_of, "announced": announce.history(db)}
    if what == "post":
        text, problems = dp.check(db, picked.kind, picked.body)
        from app.services.hauling_v2 import status_board
        ctx.update(picked=picked, preview=text, problems=problems, variables=dp.reference(db),
                   templates=list(db.scalars(select(DiscordTemplate).where(DiscordTemplate.post_id == picked.id).order_by(DiscordTemplate.id))),
                   builtins=dp.BUILTINS, default_channel=dp.default_channel, limit=dp.LIMIT.get(picked.kind, dp.MAX),
                   orders=status_board.orders(db) if picked.kind == dp.STATUS else None)
    elif what == "text":
        t = bot_texts.TEXTS[picked]
        cur = bot_texts.current(db, picked)
        ctx.update(key=picked, t=t, cur=cur, edited=bot_texts.is_edited(db, picked),
                   check=bot_texts.check(picked, cur["body"], cur["title"]), footer=bot_texts.DM_FOOTER)
    elif what == "quips":
        ctx.update(quips=bot_texts.quips(db), quips_edited=bot_texts.quips_edited(db), builtin_quips=len(bot_texts.QUIPS))
    else:
        old = announce.find(db, edit) if edit else None
        d = ({"title": old.get("title") or "", "body": old.get("body") or "", "ping": old.get("ping") or "none",
              "style": old.get("style") or "card"} if old else announce.draft(db))
        ctx.update(draft=d, editing=old, pings=announce.PINGS, styles=announce.STYLES, ann_channel=announce.channel(),
                   check=announce.check(db, d["title"], d["body"], d["style"]), variables=dp.reference(db),
                   limit=announce.CARD_LIMIT if d["style"] == "card" else announce.PLAIN_LIMIT)
    return render(request, "discord_messages.html", **ctx)


# ------------------------------------------------------------------ the bot's replies and DMs

@router.post("/texts/{key}/preview")
async def text_preview(key: str, request: Request):
    from app.services.hauling_v2 import bot_texts
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    if key not in bot_texts.TEXTS:
        return JSONResponse({"text": "", "problems": ["No such message"], "length": 0})
    rows = [str(r) for r in form.getlist("rows")] if form.get("rows_sent") else None
    signoff = str(form.get("signoff")) if "signoff" in form else None
    return JSONResponse(bot_texts.check(key, str(form.get("body") or ""), str(form.get("title") or ""), signoff, rows))


@router.post("/texts/{key}")
async def text_save(key: str, request: Request, db: Session = Depends(get_db)):
    """Save a reply or DM, or (action=reset) go back to the built-in wording."""
    from app.services.hauling_v2 import bot_texts
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    if key not in bot_texts.TEXTS:
        return RedirectResponse("/discord", status_code=303)
    t = bot_texts.TEXTS[key]
    if str(form.get("action") or "") == "reset":
        bot_texts.save(db, key, "", "")
        flash(request, f"“{t.label}” is back to the built-in wording")
    else:
        body, title, signoff = str(form.get("body") or ""), str(form.get("title") or ""), str(form.get("signoff") or "")
        rows = [str(r) for r in form.getlist("rows")] if form.get("rows_sent") else None
        problems = [p for p in bot_texts.check(key, body, title, signoff if t.title else None, rows)["problems"] if not p.startswith("Empty")]
        if problems:
            flash(request, "Not saved: " + "; ".join(problems), "error")
            return RedirectResponse(f"/discord?sel=text:{key}", status_code=303)
        bot_texts.save(db, key, body, title, signoff, rows)
        flash(request, f"“{t.label}” saved · the bot uses it from now on")
    db.commit()
    return RedirectResponse(f"/discord?sel=text:{key}", status_code=303)


@router.post("/quips")
def quips_save(request: Request, csrf: str = Form(""), quips: str = Form(""), action: str = Form("save"), db: Session = Depends(get_db)):
    """The haul phrases, one per line; reset goes back to the built-in ones."""
    from app.services.hauling_v2 import bot_texts
    require_csrf(request, csrf)
    n = bot_texts.save_quips(db, "" if action == "reset" else quips)
    db.commit()
    flash(request, "Haul phrases back to the built-in ones" if action == "reset" or not n else f"{n} haul phrase{'s' if n != 1 else ''} saved")
    return RedirectResponse("/discord?sel=quips", status_code=303)


# ------------------------------------------------------------------ announcements

@router.post("/announce/preview")
async def announce_preview(request: Request, db: Session = Depends(get_db)):
    from app.services.hauling_v2 import announce
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    return JSONResponse(announce.check(db, str(form.get("title") or ""), str(form.get("body") or ""), str(form.get("style") or "card")))


@router.post("/announce")
async def announce_send(request: Request, db: Session = Depends(get_db)):
    """action: send (a new message), update (edit one already sent), draft (keep it for later)."""
    from app.services.hauling_v2 import announce
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    action = str(form.get("action") or "draft")
    title, body = str(form.get("title") or ""), str(form.get("body") or "")
    ping, style = str(form.get("ping") or "none"), str(form.get("style") or "card")
    edit_id = int(form.get("edit") or 0) if str(form.get("edit") or "").isdigit() else 0
    if action == "draft":
        announce.save_draft(db, title, body, ping, style)
        db.commit()
        flash(request, "Draft kept")
        return RedirectResponse("/discord?sel=announce", status_code=303)
    ok, said = await announce.send(title, body, ping, style, edit_id if action == "update" else None)
    flash(request, said, "ok" if ok else "error")
    return RedirectResponse("/discord?sel=announce" + (f"&edit={edit_id}" if not ok and action == "update" else ""), status_code=303)


@router.post("/announce/{aid}/remove")
async def announce_remove(aid: int, request: Request, csrf: str = Form("")):
    from app.services.hauling_v2 import announce
    require_csrf(request, csrf)
    ok, said = await announce.remove(aid)
    flash(request, said, "ok" if ok else "error")
    return RedirectResponse("/discord?sel=announce", status_code=303)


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
    back = RedirectResponse(f"/discord?sel=post:{pid}", status_code=303)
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
def bot_page():
    """The Bot tab is part of Messages now: its settings sit at the foot of that page."""
    return RedirectResponse("/discord#settings", status_code=303)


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
    return RedirectResponse("/discord#settings", status_code=303)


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
