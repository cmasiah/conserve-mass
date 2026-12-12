"""Hauling v2: support tickets, as private threads in the support channel.

The bot keeps one message in the support channel with an "Open a ticket" button
(DISCORD_SUPPORT_CHANNEL_ID). A click, or /ticket, makes a private thread named after the
member's character, adds the member, pings Dispatch (DISCORD_DISPATCH_ROLE_ID) and puts a
Close button in it. One open ticket per member: asking again leads back to the open one.
Close archives and locks the thread, so the list stays tidy and old tickets stay searchable.

Everything goes through Discord's plain HTTP calls (the bot runs without gateway intents, so
it holds no channel cache). Network first, then short database writes.
"""
from __future__ import annotations

import hashlib
import logging

import discord
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope, utcnow
from app.services import jump
from app.services.hauling_v2 import customers

log = logging.getLogger(__name__)

OPEN_KEY = "hv2:tickets"             # {discord user id: thread id} of each member's open ticket
BOARD_KEY = "hv2:support_board"      # {"message_id", "hash"}: the Open a ticket message
OPEN_ID, CLOSE_ID = "cm:ticket:open", "cm:ticket:close"     # button ids, stable so old buttons keep working
PRIVATE_THREAD = 12
WEEK = 10080                         # minutes a quiet ticket stays open before Discord archives it
BOARD = {"title": "🆘 SUPPORT",
         "text": "Questions about a load, a quote or a contract? Press **Open a ticket**. You get a private "
                 "thread that only you and Dispatch can see.\n-# One open ticket per pilot. Pressing again takes you back to it.",
         "color": 0x38BDF8}


class TicketError(Exception):
    """Something to tell the member as it is."""


def _open(db: Session) -> dict[str, int]:
    return {str(k): int(v) for k, v in (customers._json(db, OPEN_KEY, {}) or {}).items()}


def _name_for(db: Session, user_id: int, fallback: str) -> str:
    from app.models import HaulDiscordUser
    u = db.get(HaulDiscordUser, user_id)
    return (u.character_name if u is not None and u.character_name else fallback or str(user_id)).strip()


def board_embed() -> discord.Embed:
    return discord.Embed(title=BOARD["title"], description=BOARD["text"], color=BOARD["color"])


async def ensure_board(bot, view) -> str:
    """Post the Open a ticket message if it isn't there; bring its words up to date if they
    changed. Returns "posted", "edited" or ""."""
    channel = get_settings().discord_support_channel_id
    if not channel:
        return ""
    with session_scope() as db:
        state = dict(customers._json(db, BOARD_KEY, {}) or {})
    digest = hashlib.sha1(repr(sorted(BOARD.items())).encode()).hexdigest()[:16]
    mid, done = state.get("message_id"), ""
    try:
        if mid:
            try:
                await bot.http.get_message(channel, mid)
                if state.get("hash") != digest:
                    await bot.get_partial_messageable(channel).get_partial_message(mid).edit(embed=board_embed(), view=view)
                    done = "edited"
            except discord.NotFound:                       # deleted: post it again
                mid = None
        if not mid:
            mid = (await bot.get_partial_messageable(channel).send(embed=board_embed(), view=view)).id
            done = "posted"
    except discord.HTTPException as e:
        log.warning("Support channel not updated: %s", e)
        return ""
    with session_scope() as db:
        jump._set_json(db, BOARD_KEY, {"message_id": mid, "hash": digest, "at": utcnow().isoformat()})
        db.commit()
    return done


async def open_for(bot, user_id: int, display_name: str, close_view) -> tuple[int, bool]:
    """(thread id, made now?) for this member's ticket: their open one, or a new one."""
    s = get_settings()
    if not s.discord_support_channel_id:
        raise TicketError("Tickets aren't set up yet. Ask in the server instead.")
    with session_scope() as db:
        held, name = _open(db).get(str(user_id)), _name_for(db, user_id, display_name)
    if held:
        try:
            data = await bot.http.get_channel(held)
            if not (data.get("thread_metadata") or {}).get("archived"):
                return held, False
        except discord.NotFound:
            pass
    data = await bot.http.start_thread_without_message(s.discord_support_channel_id, name=f"🎫 {name}"[:100],
                                                       auto_archive_duration=WEEK, type=PRIVATE_THREAD, invitable=False,
                                                       reason=f"Support ticket for {name}")
    thread = int(data["id"])
    await bot.http.add_user_to_thread(thread, user_id)
    ping = f"<@&{s.discord_dispatch_role_id}> " if s.discord_dispatch_role_id else ""
    await bot.get_partial_messageable(thread).send(
        f"{ping}<@{user_id}> opened a ticket.\nTell us what you need: the route, the contract, or what went wrong. "
        "Only you and Dispatch can see this thread.",
        view=close_view, allowed_mentions=discord.AllowedMentions(users=True, roles=True, everyone=False))
    with session_scope() as db:
        held_now = _open(db)
        held_now[str(user_id)] = thread
        jump._set_json(db, OPEN_KEY, held_now)
        db.commit()
    return thread, True


async def close(bot, thread_id: int) -> None:
    """Archive and lock the ticket, and forget it as anyone's open one."""
    await bot.http.edit_channel(thread_id, archived=True, locked=True, reason="Ticket closed")
    with session_scope() as db:
        held = {k: v for k, v in _open(db).items() if v != thread_id}
        jump._set_json(db, OPEN_KEY, held)
        db.commit()
