"""Hauling v2: alerts the bot sends customers (not the owner) in a private Discord message.

Today one alert: **your haul was delivered** — a courier to the corp finished, or a bulk job
closed out. It goes to the Discord account logged in (/login) as the character who sent it,
else to accounts logged in as that character's alts (characters in the same customer group;
never a whole corporation, so one Cherry member's haul never pings the rest of Cherry).

On by default. A customer switches it off or on with the buttons the bot keeps in the alerts
channel (DISCORD_FREIGHT_CHANNEL_ID) or with /alerts. The alerts role
(DISCORD_ALERTS_ROLE_ID) mirrors the switch so it shows in Discord; the switch in the
database is what decides. More alert kinds can join ALERTS later, each with its own buttons.

Your own linked characters never get these (it was you). Messages are queued and sent on
their own hourly budget, so a busy night never delays the owner's alerts. Discord refuses a
private message to someone who shares no server with the bot or blocks messages from it:
that one is marked skipped and never retried.
"""
from __future__ import annotations

import logging
import time
from collections import deque

import discord
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope, utcnow
from app.models import Character, HaulCustomerDM, HaulDiscordUser, HaulGroupMember

log = logging.getLogger(__name__)

REASON = "Delivery alerts switched on or off"
ALERTS = {"delivery": ("📦 Delivery alerts", "A private message when we deliver your courier or bulk job.")}
MAX_ATTEMPTS = 3
_sent: deque[float] = deque()         # monotonic times of customer messages sent in the last hour


# ------------------------------------------------------------------ who gets it

def recipients(db: Session, character_id: int | None) -> list[int]:
    """Discord accounts to tell about this character's haul: their own login, else their alts'."""
    if not character_id or db.get(Character, character_id) is not None:
        return []                                       # nobody, or one of your own characters
    on = HaulDiscordUser.delivery_alerts.is_(True)
    own = list(db.scalars(select(HaulDiscordUser.discord_user_id)
                          .where(HaulDiscordUser.character_id == character_id, on)))
    if own:
        return own
    gid = db.scalar(select(HaulGroupMember.group_id).where(HaulGroupMember.kind == "character",
                                                           HaulGroupMember.entity_id == character_id))
    if gid is None:
        return []
    alts = select(HaulGroupMember.entity_id).where(HaulGroupMember.group_id == gid,
                                                   HaulGroupMember.kind == "character")
    return list(db.scalars(select(HaulDiscordUser.discord_user_id)
                           .where(HaulDiscordUser.character_id.in_(alts), on)))


def queue_delivered(db: Session, ref: str, character_id: int | None, title: str, body: str) -> int:
    """Queue the delivered message for everyone who should get it. Returns how many were new."""
    n = 0
    for uid in recipients(db, character_id):
        stmt = insert(HaulCustomerDM).values(ref=f"{ref}:{uid}"[:64], discord_user_id=uid, title=title[:256],
                                             body=body, status="pending", attempts=0, created_at=utcnow()
                                             ).on_conflict_do_nothing(index_elements=["ref"])
        n += db.execute(stmt).rowcount or 0
    return n


def courier_delivered(db: Session, c) -> int:
    """A courier to the corp finished: tell whoever sent it (wording: Discord page → Messages)."""
    from app.services.hauling_v2 import bot_texts
    from app.utils import fmt_isk, fmt_m3
    route = " → ".join(x for x in (getattr(c.start_location, "name", None), getattr(c.end_location, "name", None)) if x)
    title, body = bot_texts.render(db, "dm_courier", {
        "customer": getattr(c, "from_name", "") or "", "route": route,
        "volume": fmt_m3(c.volume_m3) if c.volume_m3 else "",
        "collateral": f"{fmt_isk(c.collateral_isk)} ISK" if c.collateral_isk else ""})
    return queue_delivered(db, f"courier:{c.contract_id}", c.issuer_id, title, body)


def bulk_delivered(db: Session, job) -> int:
    """A bulk job closed out (every item back with them): tell whoever asked for it."""
    from app.services.hauling_v2 import bot_texts
    from app.utils import fmt_m3
    m3 = sum(c.volume_m3 or 0 for c in job.contracts)
    title, body = bot_texts.render(db, "dm_bulk", {"customer": getattr(job, "requester", "") or "",
                                                   "job": job.code or f"#{job.id}", "volume": fmt_m3(m3) if m3 else ""})
    return queue_delivered(db, f"bulk:{job.id}", job.issuer_id, title, body)


# ------------------------------------------------------------------ the switch

def is_on(db: Session, discord_user_id: int) -> bool:
    u = db.get(HaulDiscordUser, discord_user_id)
    return True if u is None else bool(u.delivery_alerts)


def set_on(db: Session, discord_user_id: int, on: bool, name: str | None = None) -> None:
    u = db.get(HaulDiscordUser, discord_user_id)
    if u is None:                                       # not logged in yet: remember the choice for later
        u = HaulDiscordUser(discord_user_id=discord_user_id, discord_name=(name or "")[:64] or None)
        db.add(u)
    u.delivery_alerts = on
    if not on:                                          # nothing already queued goes out either
        for dm in db.scalars(select(HaulCustomerDM).where(HaulCustomerDM.discord_user_id == discord_user_id,
                                                          HaulCustomerDM.status == "pending")):
            dm.status, dm.error = "skipped", "alerts switched off"


async def apply_role(bot, discord_user_id: int, on: bool) -> str:
    """Give or take the alerts role so the switch shows in Discord. Best effort."""
    s = get_settings()
    if not (s.discord_guild_id and s.discord_alerts_role_id):
        return ""
    call = bot.http.add_role if on else bot.http.remove_role
    try:
        await call(s.discord_guild_id, discord_user_id, s.discord_alerts_role_id, reason=REASON)
        return "alerts" if on else "alerts removed"
    except discord.HTTPException as e:                  # not in the server, or the role sits above the bot
        log.info("Alerts role for %s skipped: %s", discord_user_id, e)
        return ""


def state_text(on: bool) -> str:
    return ("🔔 Delivery alerts are **on**: you'll get a private message when we deliver your haul."
            if on else "🔕 Delivery alerts are **off**.")


# ------------------------------------------------------------------ sending

def _budget_left(now: float | None = None) -> int:
    now = time.monotonic() if now is None else now
    while _sent and now - _sent[0] > 3600:
        _sent.popleft()
    return max(0, get_settings().discord_customer_dms_per_hour - len(_sent))


def card(title: str, body: str) -> discord.Embed:
    from app.services.hauling_v2.bot_texts import DM_FOOTER
    return discord.Embed(title=title, description=body + "\n\n" + DM_FOOTER, color=0x22C55E)


async def send_pending(bot=None) -> int:
    """Send queued customer messages, oldest first, within the hourly budget. Returns how many."""
    if bot is None:
        from app.discord_bot import bot
    if not bot.is_ready():
        return 0
    left = _budget_left()
    if not left:
        return 0
    with session_scope() as db:                         # read, then let go of the database
        todo = [(d.id, d.discord_user_id, d.title, d.body) for d in db.scalars(
            select(HaulCustomerDM).where(HaulCustomerDM.status == "pending")
            .order_by(HaulCustomerDM.id).limit(left))]
    sent = 0
    for dm_id, uid, title, body in todo:
        status, error = "sent", None
        try:
            user = await bot.fetch_user(uid)
            await user.send(embed=card(title, body))
            _sent.append(time.monotonic())
            sent += 1
        except discord.Forbidden as e:                  # no shared server, or DMs closed: don't keep trying
            status, error = "skipped", str(e)[:300]
        except discord.HTTPException as e:
            status, error = "retry", str(e)[:300]
        with session_scope() as db:
            d = db.get(HaulCustomerDM, dm_id)
            if d is None:
                continue
            d.attempts += 1
            if status == "retry":
                d.status = "failed" if d.attempts >= MAX_ATTEMPTS else "pending"
            else:
                d.status = status
            d.error, d.sent_at = error, (utcnow() if status == "sent" else None)
            db.commit()
    return sent
