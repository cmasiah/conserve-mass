"""Announcements: messages you write on the Discord page (Messages → Announcements) and the bot
posts in the announcements channel (DISCORD_ANNOUNCEMENTS_CHANNEL_ID), as itself.

Each send is a new message. It can be plain text or a card (an embed with your corporation's
name and logo), with an optional ping: none, @here, @everyone or the alerts role. The body
takes the same {variables} as channel messages. The last few sent are kept, so one can be
edited in Discord, taken down, or loaded back as a starting point. A draft is kept until it
is sent.
"""
from __future__ import annotations

import logging
import time

import discord
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope, utcnow

log = logging.getLogger(__name__)

HISTORY_KEY = "hv2:announcements"      # newest first: [{"id", "at", "title", "body", "ping", "style", "channel", "message_id", "url", "error"}]
DRAFT_KEY = "hv2:announce_draft"       # {"title", "body", "ping", "style"}
KEEP = 25
PINGS = (("none", "No ping"), ("here", "@here"), ("everyone", "@everyone"), ("alerts", "Alerts role"))
STYLES = (("card", "Card"), ("plain", "Plain"))
CARD_COLOR = 0xF59E0B
TITLE_LIMIT, CARD_LIMIT, PLAIN_LIMIT = 256, 4000, 2000


def _get(db: Session, key: str, default):
    from app.services.jump import _get_json
    return _get_json(db, key, default)


def _set(db: Session, key: str, value) -> None:
    from app.services.jump import _set_json
    _set_json(db, key, value)


def channel() -> int | None:
    return get_settings().discord_announcements_channel_id or None


def history(db: Session) -> list[dict]:
    return list(_get(db, HISTORY_KEY, []) or [])


def find(db: Session, aid: int) -> dict | None:
    return next((a for a in history(db) if int(a.get("id") or 0) == aid), None)


def draft(db: Session) -> dict:
    d = dict(_get(db, DRAFT_KEY, {}) or {})
    return {"title": str(d.get("title") or ""), "body": str(d.get("body") or ""),
            "ping": d.get("ping") if d.get("ping") in dict(PINGS) else "none",
            "style": d.get("style") if d.get("style") in dict(STYLES) else "card"}


def save_draft(db: Session, title: str, body: str, ping: str, style: str) -> None:
    _set(db, DRAFT_KEY, {"title": (title or "").strip()[:TITLE_LIMIT], "body": (body or "").replace("\r\n", "\n")[:CARD_LIMIT],
                         "ping": ping if ping in dict(PINGS) else "none", "style": style if style in dict(STYLES) else "card"})


def check(db: Session, title: str, body: str, style: str) -> dict:
    """The preview: the body with its variables filled in, and anything wrong."""
    from app.services import discord_posts as dp
    text, unknown = dp.render(db, body)
    problems = [f"Not a variable: {{{n}}}" for n in dict.fromkeys(unknown)]
    limit = CARD_LIMIT if style == "card" else PLAIN_LIMIT
    if not text.strip():
        problems.append("Empty: write something to announce")
    if len(text) > limit:
        problems.append(f"{len(text):,} characters; a {'card' if style == 'card' else 'plain message'} allows {limit:,}")
    if len(title) > TITLE_LIMIT:
        problems.append(f"Title is {len(title)} characters; Discord allows {TITLE_LIMIT}")
    if not channel():
        problems.append("No announcements channel: set DISCORD_ANNOUNCEMENTS_CHANNEL_ID")
    return {"text": text, "title": title.strip(), "problems": problems, "length": len(text), "limit": limit}


def _ping(ping: str) -> tuple[str, discord.AllowedMentions]:
    role = get_settings().discord_alerts_role_id
    if ping == "here":
        return "@here", discord.AllowedMentions(everyone=True, roles=False, users=False)
    if ping == "everyone":
        return "@everyone", discord.AllowedMentions(everyone=True, roles=False, users=False)
    if ping == "alerts" and role:
        return f"<@&{role}>", discord.AllowedMentions(everyone=False, roles=[discord.Object(id=int(role))], users=False)
    return "", discord.AllowedMentions.none()


def _message(db: Session, title: str, text: str, ping: str, style: str) -> dict:
    """The keyword arguments for send/edit."""
    from app.services.hauling_v2 import status_board
    head, mentions = _ping(ping)
    if style == "plain":
        content = "\n".join(x for x in (head, f"## {title}" if title else "", text) if x)
        return {"content": content[:PLAIN_LIMIT], "embeds": [], "allowed_mentions": mentions}
    e = discord.Embed(title=title or None, description=text, color=CARD_COLOR, timestamp=utcnow())
    from app.services.discord_posts import _ctx
    logo = status_board._logo(db)
    e.set_author(name=str(_ctx(db).get("home_corp") or "Announcement"), icon_url=logo)
    return {"content": head or None, "embeds": [e], "allowed_mentions": mentions}


async def send(title: str, body: str, ping: str, style: str, edit_id: int | None = None, bot=None) -> tuple[bool, str]:
    """Post a new announcement, or (edit_id) change one already sent. (ok, what happened)."""
    from app.services import discord_posts as dp
    if bot is None:
        from app.discord_bot import bot
    with session_scope() as db:
        save_draft(db, title, body, ping, style)              # kept until it's out
        db.commit()
        c = check(db, title, body, style)
        if c["problems"]:
            return False, c["problems"][0]
        old = find(db, edit_id) if edit_id else None
        kw = _message(db, c["title"], c["text"], ping, style)
    if not bot.is_ready():
        return False, "The bot isn't connected to Discord"
    target = int(old["channel"]) if old else channel()
    try:
        ch = bot.get_partial_messageable(target)
        if old and old.get("message_id"):
            await ch.get_partial_message(int(old["message_id"])).edit(**kw)
            mid = int(old["message_id"])
        else:
            mid = (await ch.send(**kw)).id
    except discord.HTTPException as e:
        log.warning("Announcement not posted: %s", e)
        return False, dp.refusal(e)
    guild = get_settings().discord_guild_id
    row = {"id": int(old["id"]) if old else int(time.time() * 1000), "at": utcnow().isoformat(timespec="seconds"),
           "title": c["title"], "body": body, "ping": ping, "style": style, "channel": target, "message_id": mid,
           "url": f"https://discord.com/channels/{guild}/{target}/{mid}" if guild else ""}
    with session_scope() as db:
        rows = [a for a in history(db) if int(a.get("id") or 0) != row["id"]]
        _set(db, HISTORY_KEY, ([row] + rows)[:KEEP])
        _set(db, DRAFT_KEY, {})
        db.commit()
    return True, "Updated in Discord" if old else "Announced"


async def remove(aid: int, bot=None) -> tuple[bool, str]:
    """Take a sent announcement down from Discord (it stays in the list, marked removed)."""
    from app.services import discord_posts as dp
    if bot is None:
        from app.discord_bot import bot
    with session_scope() as db:
        a = find(db, aid)
    if a is None:
        return False, "No such announcement"
    if a.get("message_id"):
        if not bot.is_ready():
            return False, "The bot isn't connected to Discord"
        try:
            await dp._delete(bot, int(a["channel"]), int(a["message_id"]))
        except discord.HTTPException as e:
            return False, dp.refusal(e)
    with session_scope() as db:
        rows = history(db)
        for r in rows:
            if int(r.get("id") or 0) == aid:
                r["message_id"], r["url"], r["removed"] = None, "", True
        _set(db, HISTORY_KEY, rows)
        db.commit()
    return True, "Taken down from Discord"
