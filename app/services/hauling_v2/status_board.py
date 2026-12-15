"""Hauling v2: the service-status message the bot keeps in one Discord channel.

Setup holds whether orders are being taken: Open, Slow (still quoting, expect delays) or
Paused (no quotes, e.g. on holiday), with a note and a back-on date. With
DISCORD_STATUS_CHANNEL_ID set, the bot keeps ONE message in that channel saying so, with
the Fountain systems nothing can be hauled to right now, and edits it in place when either
changes. A new incursion in Fountain is also posted as its own message, so the channel
shows unread, and again when it clears. Nothing here is typed by hand in Discord.

Two locked channels can carry the same at a glance in the sidebar, by their NAMES: one for
the order state (🟢 OPEN / 🟡 SLOW / 🔴 PAUSED), one for Fountain incursions. The bot renames
them when they change (DISCORD_STATUS_SIGN_ID, DISCORD_INCURSION_SIGN_ID; it needs Manage
Channels on those two). Discord allows two renames per channel per ten minutes, so a sign
is never renamed twice within RENAME_GAP; a change inside the gap waits for the next check.
"""
from __future__ import annotations

import hashlib
import logging

import discord
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope, utcnow
from app.models import MapSystem
from app.services import jump
from app.services.hauling_v2 import customers

log = logging.getLogger(__name__)

ORDERS_KEY = "hv2:orders"            # {"state": open|slow|paused, "note": str, "back": "YYYY-MM-DD" or ""}
BOARD_KEY = "hv2:status_board"       # {"message_id", "hash", "incursions": [system ids already announced]}
SIGNS_KEY = "hv2:status_signs"       # {channel id: {"name", "at"}}: what each sign was last renamed to, and when
RENAME_GAP = 330                     # seconds between renames of one channel (Discord: 2 per 10 minutes)
SIGN = {"open": "🟢 OPEN", "slow": "🟡 SLOW", "paused": "🔴 PAUSED"}
OPEN, SLOW, PAUSED = "open", "slow", "paused"
STATES = (OPEN, SLOW, PAUSED)
HEAD = {OPEN: ("🟢 OPEN", "Quotes and contracts as normal.", 0x22C55E),
        SLOW: ("🟡 OPEN · SLOWER THAN USUAL", "Quotes work. Expect contracts to take longer.", 0xF59E0B),
        PAUSED: ("🔴 PAUSED", "No quotes right now. Contracts sent now will wait.", 0xEF4444)}
REGION = "Fountain"


def orders(db: Session) -> dict:
    got = dict(customers._json(db, ORDERS_KEY, {}) or {})
    return {"state": got.get("state") if got.get("state") in STATES else OPEN,
            "note": str(got.get("note") or ""), "back": str(got.get("back") or "")}


def set_orders(db: Session, state: str, note: str = "", back: str = "") -> dict:
    from datetime import date
    try:
        back = date.fromisoformat(back.strip()).isoformat() if back.strip() else ""
    except ValueError:
        back = ""
    new = {"state": state if state in STATES else OPEN, "note": note.strip()[:300], "back": back}
    jump._set_json(db, ORDERS_KEY, new)
    return new


def paused_reply(db: Session) -> str | None:
    """What a customer asking for a quote is told while orders are paused; None when they aren't."""
    from app.services.hauling_v2 import bot_texts
    o = orders(db)
    if o["state"] != PAUSED:
        return None
    return bot_texts.render(db, "orders_paused", {"note": o["note"], "back_on": f"Back {_day(o['back'])}." if o["back"] else ""})[1]


def _day(iso: str) -> str:
    from datetime import date
    d = date.fromisoformat(iso)
    return f"{d.day} {d:%B}"


def unreachable(db: Session) -> list[tuple[int, str, str, bool]]:
    """Fountain systems nothing can be hauled to right now: (id, name, why, is an incursion)."""
    blocked = jump.jammed(db)
    if not blocked:
        return []
    live = jump.incursions(db)
    rows = db.execute(select(MapSystem.system_id, MapSystem.name).where(MapSystem.region_name == REGION,
                                                                       MapSystem.system_id.in_(list(blocked)))).all()
    return sorted(((sid, name, "incursion" if sid in live else "cyno jammer", sid in live) for sid, name in rows),
                  key=lambda r: r[1])


def _logo(db: Session) -> str | None:
    """The hauling corporation's logo from EVE's image server (a public address), for the card's corner."""
    from app.models import Corporation
    cid = db.scalar(select(Corporation.corporation_id).where(Corporation.is_home.is_(True))) or get_settings().corporation_id
    return f"https://images.evetech.net/corporations/{cid}/logo?size=128" if cid else None


def card(db: Session) -> dict:
    """The status message as plain data (its hash decides whether to edit): {"head", "body",
    "color", "fields", "logo"}. The words are the Service status message from the Discord
    page (headline, note, what to do, Fountain); the colour, logo and last-change time are added."""
    from app.services import discord_posts
    o = orders(db)
    title, _line, color = HEAD[o["state"]]
    return {"head": title, "body": discord_posts.status_text(db), "color": color, "fields": [], "logo": _logo(db)}


def _embed(c: dict, now=None) -> discord.Embed:
    e = discord.Embed(description=c["body"], color=c["color"])
    e.set_author(name="CONSERVE MASS LOGISTICS · SERVICE STATUS", icon_url=c.get("logo"))
    if c.get("logo"):
        e.set_thumbnail(url=c["logo"])
    for name, value in c["fields"]:
        e.add_field(name=name, value=value, inline=True)
    e.add_field(name="🕒 Last change", value=f"<t:{int((now or utcnow()).timestamp())}:R>", inline=True)
    e.set_footer(text="Conserve Mass Ops · updates by itself")
    return e


def plan(db: Session) -> dict:
    """What the channel needs now: the card (with `changed`), and incursions to announce or clear."""
    state = dict(customers._json(db, BOARD_KEY, {}) or {})
    c = card(db)
    digest = hashlib.sha1(repr(sorted(c.items())).encode()).hexdigest()[:16]
    now_in = {sid: name for sid, name, _why, inc in unreachable(db) if inc}
    told = {int(k): v for k, v in (state.get("incursions") or {}).items()}
    return {"card": c, "hash": digest, "changed": digest != state.get("hash"), "message_id": state.get("message_id"),
            "started": sorted(n for sid, n in now_in.items() if sid not in told),
            "cleared": sorted(n for sid, n in told.items() if sid not in now_in), "incursions": now_in}


def _save(db: Session, message_id: int | None, digest: str, incursions: dict[int, str]) -> None:
    jump._set_json(db, BOARD_KEY, {"message_id": message_id, "hash": digest,
                                   "incursions": {str(k): v for k, v in incursions.items()}, "at": utcnow().isoformat()})


def sign_names(db: Session) -> dict[str, str]:
    """The two sidebar signs: {"status": ..., "incursion": ...}."""
    o = orders(db)
    status = SIGN[o["state"]]
    if o["state"] == PAUSED and o["back"]:
        from datetime import date
        d = date.fromisoformat(o["back"])
        status += f" · BACK {d.day} {d:%b}".upper()
    hit = [name for _sid, name, _why, inc in unreachable(db) if inc]
    incursion = ("✅ Fountain: NO INCURSION" if not hit else f"⚠️ INCURSION: {hit[0]}" if len(hit) == 1
                 else f"⚠️ INCURSION: {len(hit)} SYSTEMS")
    return {"status": status, "incursion": incursion}


async def sync_signs(bot) -> list[str]:
    """Rename the sidebar signs that are out of date. Returns which were renamed."""
    from datetime import datetime
    s = get_settings()
    targets = {"status": s.discord_status_sign_id, "incursion": s.discord_incursion_sign_id}
    if not any(targets.values()):
        return []
    with session_scope() as db:
        want, seen = sign_names(db), dict(customers._json(db, SIGNS_KEY, {}) or {})
    now, done = utcnow(), []
    for which, cid in targets.items():
        last = seen.get(str(cid)) or {}
        if not cid or last.get("name") == want[which]:
            continue
        try:
            if (now - datetime.fromisoformat(last["at"])).total_seconds() < RENAME_GAP:
                continue                                    # renamed moments ago: the next check does it
        except (KeyError, ValueError):
            pass
        try:
            await bot.http.edit_channel(cid, name=want[which], reason="Service status")
        except discord.HTTPException as e:                  # no Manage Channels there, or a wrong ID
            log.warning("Status sign %s not renamed: %s", which, e)
            continue
        seen[str(cid)] = {"name": want[which], "at": now.isoformat()}
        done.append(which)
    if done:
        with session_scope() as db:
            jump._set_json(db, SIGNS_KEY, seen)
            db.commit()
    return done


def forget_message(db: Session) -> None:
    """The status card was taken down: the next sync posts a fresh one."""
    state = dict(customers._json(db, BOARD_KEY, {}) or {})
    state["message_id"], state["hash"] = None, None
    jump._set_json(db, BOARD_KEY, state)


def _channel(db: Session) -> int | None:
    from app.services import discord_posts
    return discord_posts.channel_of(discord_posts.builtin(db, discord_posts.STATUS))


async def sync(bot=None, force: bool = False) -> list[str]:
    """Bring the signs and the status channel up to date. Returns what was done ("status",
    "incursion" for a renamed sign; "posted", "edited", "started", "cleared" for the
    channel); [] when there was nothing to do or nothing is set up."""
    if bot is None:
        from app.discord_bot import bot
    if not bot.is_ready():
        return []
    return await sync_signs(bot) + await _sync_message(bot, force)


async def _sync_message(bot, force: bool = False) -> list[str]:
    with session_scope() as db:
        channel_id = _channel(db)
        db.commit()
        if not channel_id:
            return []
        p = plan(db)
    if force:
        p["changed"] = True
    if not (p["changed"] or p["started"] or p["cleared"] or not p["message_id"]):
        return []
    channel, done, mid = bot.get_partial_messageable(channel_id), [], p["message_id"]
    try:
        if mid and p["changed"]:
            try:
                await channel.get_partial_message(mid).edit(embed=_embed(p["card"]))
                done.append("edited")
            except discord.NotFound:                       # someone deleted it: post it again
                mid = None
        if not mid:
            mid = (await channel.send(embed=_embed(p["card"]))).id
            done.append("posted")
        if p["started"]:
            await channel.send(f"⚠️ **Incursion in Fountain:** {', '.join(p['started'])}. "
                               "No pickups or deliveries there until it clears.")
            done.append("started")
        if p["cleared"]:
            await channel.send(f"✅ **Incursion over:** {', '.join(p['cleared'])}. Hauling there is back to normal.")
            done.append("cleared")
    except discord.HTTPException as e:                     # no permission in the channel, a wrong ID
        log.warning("Service status channel not updated: %s", e)
        from app.services import discord_posts
        with session_scope() as db:
            discord_posts.builtin(db, discord_posts.STATUS).error = discord_posts.refusal(e)
            db.commit()
        return done
    with session_scope() as db:
        _save(db, mid, p["hash"], p["incursions"])
        from app.services import discord_posts
        post = discord_posts.builtin(db, discord_posts.STATUS)
        post.message_id, post.posted_channel_id, post.error, post.posted_at = mid, channel_id, None, utcnow()
        db.commit()
    return done
