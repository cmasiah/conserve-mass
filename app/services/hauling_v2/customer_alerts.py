"""Hauling v2: alerts the bot sends customers (not the owner) in a private Discord message.

Two alerts: **your haul was delivered** (a courier to the corp finished, or a bulk job closed
out; on by default) and **your haul was picked up** (we accepted their courier, or collected the
first of a bulk job's contracts; off until they switch it on, with a link to follow it on the
hauling site). It goes to the Discord account logged in (/login) as the character who sent it,
else to accounts logged in as that customer's characters (the customer found by the character,
or by its corporation when that is one of the customer's alt corps; never a whole corporation,
so one Cherry member's haul never pings the rest of Cherry).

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
ALERTS = {"delivery": ("📦 Delivery alerts", "A private message when we deliver your courier or bulk job."),
          "pickup": ("🚚 Pick-up alerts", "A private message when we pick it up, with a link to follow it. Off unless you ask.")}
COLUMN = {"delivery": "delivery_alerts", "pickup": "pickup_alerts"}
MAX_ATTEMPTS = 3
_sent: deque[float] = deque()         # monotonic times of customer messages sent in the last hour


# ------------------------------------------------------------------ who gets it

def recipients(db: Session, character_id: int | None, kind: str = "delivery", corp_id: int | None = None) -> list[int]:
    """Discord accounts to tell about this character's haul (that have this alert on): their
    own login, else the logins of their customer's characters. Their customer is found by the
    character, or by its corporation when that is one of a customer's alt corps (an alt in an
    approved alt corp sends; the main logged in to the bot hears). Only that customer's own
    characters are told, never the rest of a corporation."""
    if not character_id or db.get(Character, character_id) is not None:
        return []                                       # nobody, or one of your own characters
    on = getattr(HaulDiscordUser, COLUMN[kind]).is_(True)
    own = list(db.scalars(select(HaulDiscordUser.discord_user_id)
                          .where(HaulDiscordUser.character_id == character_id, on)))
    if own:
        return own
    from app.services.hauling_v2 import customers
    group = customers.group_of(db, "character", character_id, corp_id)
    if group is None:
        return []
    chars = [m.entity_id for m in group.members if m.kind == "character"]
    if not chars:
        return []
    return list(db.scalars(select(HaulDiscordUser.discord_user_id)
                           .where(HaulDiscordUser.character_id.in_(chars), on)))


def _sender_corp(job) -> int | None:
    return next((c.issuer_corp_id for c in getattr(job, "contracts", []) if c.issuer_id == job.issuer_id and c.issuer_corp_id),
                None)


KEEP_DAYS = 90      # customer DMs are kept this long (their refs stop a repeat, and deliveries are long done by then)


def prune(db: Session, now=None) -> int:
    from datetime import timedelta
    from sqlalchemy import delete
    cutoff = (now or utcnow()) - timedelta(days=KEEP_DAYS)
    return db.execute(delete(HaulCustomerDM).where(HaulCustomerDM.status != "pending", HaulCustomerDM.created_at < cutoff)).rowcount or 0


def queue_delivered(db: Session, ref: str, character_id: int | None, title: str, body: str,
                    fields: list | None = None, kind: str = "delivery", corp_id: int | None = None) -> int:
    """Queue the message for everyone who should get it (that has `kind` on). Returns how many were new."""
    import json
    n = 0
    for uid in recipients(db, character_id, kind, corp_id):
        stmt = insert(HaulCustomerDM).values(ref=f"{ref}:{uid}"[:64], discord_user_id=uid, title=title[:256],
                                             body=body, fields=json.dumps(fields) if fields else None,
                                             status="pending", attempts=0, created_at=utcnow()
                                             ).on_conflict_do_nothing(index_elements=["ref"])
        n += db.execute(stmt).rowcount or 0
    return n


def _span(start, end) -> str:
    """19h 8m, 2d 3h, 45m."""
    if not start or not end or end < start:
        return ""
    mins = int((end - start).total_seconds() // 60)
    d, h, m = mins // 1440, mins % 1440 // 60, mins % 60
    return f"{d}d {h}h" if d else (f"{h}h {m}m" if h else f"{m}m")


def _completed_by(db: Session, acceptor_id: int | None) -> str:
    """Who took it, and the owner's Discord beside it (a mention: Discord shows it as @name).
    A contract accepted for a corporation names that corporation, not a pilot, so any name ESI
    gave for the acceptor counts."""
    from app.models import Customer, EntityName
    s = get_settings()
    pilot = ""
    for table in (Character, Customer, EntityName) if acceptor_id else ():
        row = db.get(table, acceptor_id)
        if row is not None and row.name:
            pilot = row.name
            break
    owner = f"<@{s.discord_owner_user_id}>" if s.discord_owner_user_id else ""
    return f"{pilot} ({owner})" if pilot and owner else (pilot or owner)


def owner_names(db: Session) -> dict[str, str]:
    """{the owner's Discord id: their Discord name}, to draw their mention in a preview as
    Discord does. Empty until the bot has looked the account up or met it."""
    uid = get_settings().discord_owner_user_id
    if not uid:
        return {}
    from app.discord_bot import bot
    row = db.get(HaulDiscordUser, uid)
    name = bot.owner_name or (row.discord_name if row is not None else "") or ""
    return {str(uid): name} if name else {}


def stats_for(db: Session, payer: tuple[str, int], sender_id: int | None = None, corp_id: int | None = None) -> dict:
    """The customer's totals to date, as their own page on the hauling site counts them: every
    haul of the whole customer (the sender with the alts and alt corps linked to them), each
    once. A haul counts once it's hauled: a courier completed, a bulk job's goods at the
    drop-off, so the one this message is about is in. Nobody linked: what this payer sent."""
    from app.services.hauling_v2 import customers, records
    from app.services.hauling_v2.portal import order_stage
    db.flush()
    kind, ident = payer
    group = customers.group_of(db, "character", sender_id, corp_id) if sender_id else None
    if group is None and kind == "corp":
        group = customers.group_of(db, "corporation", ident)
    if group is not None:
        chars = [m.entity_id for m in group.members if m.kind == "character"]
        rows = records._jobs(db, chars) if chars else []
        for m in group.members:
            if m.kind == "corporation":
                rows += records._jobs(db, [], corp_id=m.entity_id)
        rows += records.counted(db, {group.id})            # hauls done by hand for them
    elif kind == "corp":
        rows = records._jobs(db, [], payer, corp_id=ident)
    else:
        rows = records._jobs(db, [ident], payer)
    seen, done, waiting = set(), [], 0
    for r in rows:
        if r["href"] in seen:
            continue
        seen.add(r["href"])
        st = order_stage(db, r["kind"], r["status"], r.get("obj"))
        if st["hauled"]:
            done.append(r)
        elif r["status"] == "failed" or not st["cancelled"]:
            waiting += 1                                   # under way, or one we failed: sent all the same
    if not seen:
        return {}
    return {"sent": len(done) + waiting, "done": len(done), "m3": sum(r["m3"] or 0.0 for r in done),
            "paid": sum(r["paid"] or 0.0 for r in done), "collateral": sum(r["collateral"] or 0.0 for r in done)}


def courier_delivered(db: Session, c) -> int:
    """A courier to the corp finished: tell whoever sent it (wording: Discord page → Messages)."""
    from app.services.hauling_v2 import bot_texts, records
    from app.utils import fmt_isk, fmt_m3
    route = " → ".join(x for x in (getattr(c.start_location, "name", None), getattr(c.end_location, "name", None)) if x)
    values = {"customer": getattr(c, "from_name", "") or "", "route": route,
              "volume": fmt_m3(c.volume_m3) if c.volume_m3 else "",
              "reward": f"{fmt_isk(c.reward_isk)} ISK" if c.reward_isk else "",
              "collateral": f"{fmt_isk(c.collateral_isk)} ISK" if c.collateral_isk else "",
              "time": _span(getattr(c, "date_issued", None), getattr(c, "date_completed", None)),
              "completed_by": _completed_by(db, getattr(c, "acceptor_id", None)),
              "quip": bot_texts.quip(db, f"courier:{c.contract_id}")}
    values["pilot"] = values["completed_by"].split(" (")[0]
    stats = stats_for(db, records.payer_of_contract(c), c.issuer_id, c.issuer_corp_id) if hasattr(c, "for_corporation") else {}
    title, head, fields = bot_texts.card(db, "dm_courier", values, stats)
    return queue_delivered(db, f"courier:{c.contract_id}", c.issuer_id, title, head, fields, corp_id=getattr(c, "issuer_corp_id", None))


def _track(kind: str, ref_id: int) -> str:
    s = get_settings()
    return f"{s.link_root}/order/{kind}{ref_id}" if s.link_ready else ""


def courier_picked_up(db: Session, c) -> int:
    """We accepted a courier to the corp: tell whoever sent it, if they asked for these."""
    from app.services.hauling_v2 import bot_texts
    from app.utils import fmt_isk, fmt_m3
    route = " → ".join(x for x in (getattr(c.start_location, "name", None), getattr(c.end_location, "name", None)) if x)
    by = _completed_by(db, getattr(c, "acceptor_id", None))
    values = {"customer": getattr(c, "from_name", "") or "", "route": route,
              "volume": fmt_m3(c.volume_m3) if c.volume_m3 else "",
              "reward": f"{fmt_isk(c.reward_isk)} ISK" if c.reward_isk else "",
              "collateral": f"{fmt_isk(c.collateral_isk)} ISK" if c.collateral_isk else "",
              "pilot": by.split(" (")[0], "track": _track("c", c.contract_id)}
    title, head, fields = bot_texts.card(db, "dm_pickup", values, None)
    return queue_delivered(db, f"pickup:courier:{c.contract_id}", c.issuer_id, title, head, fields, kind="pickup",
                           corp_id=getattr(c, "issuer_corp_id", None))


def bulk_picked_up(db: Session, job, c) -> int:
    """We collected the first of a bulk job's contracts: tell whoever asked for it, once per job."""
    from app.services.hauling_v2 import bot_texts
    from app.utils import fmt_m3
    m3 = sum(x.volume_m3 or 0 for x in job.contracts)
    places = {x.start_location_id for x in job.contracts if x.start_location_id}
    dest = next((x.end_location.system_name for x in job.contracts if getattr(x, "end_location", None)), "") or ""
    values = {"customer": getattr(job, "requester", "") or "", "job": job.code or f"#{job.id}",
              "route": f"{len(places)} pickup{'s' if len(places) != 1 else ''}" + (f" → {dest}" if dest else ""),
              "volume": fmt_m3(m3) if m3 else "", "contracts": str(len(job.contracts)) if job.contracts else "",
              "pilot": _completed_by(db, getattr(c, "acceptor_id", None)).split(" (")[0], "track": _track("b", job.id)}
    title, head, fields = bot_texts.card(db, "dm_pickup", values, None)
    return queue_delivered(db, f"pickup:bulk:{job.id}", job.issuer_id, title, head, fields, kind="pickup",
                           corp_id=_sender_corp(job))


def bulk_delivered(db: Session, job) -> int:
    """A bulk job contracted back: every item is waiting at the drop-off for whoever asked for
    it to accept. Tell them (hauls.tell_contracted_back decides when)."""
    from app.models import MapSystem
    from app.services.hauling_v2 import bot_texts, records
    from app.services.hauls import RETURN_FAILED
    from app.utils import fmt_m3
    m3 = sum(c.volume_m3 or 0 for c in job.contracts)
    live = list(getattr(job, "live", job.contracts))
    places = {c.start_location_id for c in live if c.start_location_id}
    back = [r for r in getattr(job, "returns", []) if (r.status or "") not in RETURN_FAILED]
    where = ""
    for r in back:                                   # where the returns wait for them
        ms = db.get(MapSystem, r.system_id) if getattr(r, "system_id", None) else None
        if ms is not None:
            where = ms.name
            break
    dest = where or next((c.end_location.system_name for c in job.contracts if getattr(c, "end_location", None)), "") or ""
    first = min((c.date_issued for c in job.contracts if c.date_issued), default=None)
    last = max((r.date_issued for r in back if getattr(r, "date_issued", None)), default=None) or \
        max((c.date_completed or c.date_accepted for c in job.contracts if (c.date_completed or c.date_accepted)), default=None)
    acceptor = next((c.acceptor_id for c in job.contracts if getattr(c, "acceptor_id", None)), None)
    route = f"{len(places)} pickup{'s' if len(places) != 1 else ''}" + (f" → {dest}" if dest else "")
    from app.services import hauls
    by_hand = hauls.job_route(job) if hasattr(job, "live") else None
    if by_hand is not None:                          # a route set by hand
        hub = db.get(MapSystem, by_hand[0])
        at, n = (hub.name if hub else "?"), len(by_hand[1])
        if by_hand[2]:                               # out to its stops, a return at each
            route = f"{at} → {n} stop{'s' if n != 1 else ''}"
            dest = f"{n} systems" if n != 1 else dest
        else:
            route = f"{n} pickup{'s' if n != 1 else ''} → {at}"
    values = {"customer": getattr(job, "requester", "") or "", "job": job.code or f"#{job.id}",
              "route": route,
              "where": dest, "returns": str(len(back)) if back else "",
              "volume": fmt_m3(m3) if m3 else "", "contracts": str(len(job.contracts)) if job.contracts else "",
              "time": _span(first, last), "completed_by": _completed_by(db, acceptor),
              "quip": bot_texts.quip(db, f"bulk:{job.id}")}
    values["pilot"] = values["completed_by"].split(" (")[0]
    stats = stats_for(db, records.payer_of_job(job), job.issuer_id, _sender_corp(job)) if hasattr(job, "live") else {}
    title, head, fields = bot_texts.card(db, "dm_bulk", values, stats)
    return queue_delivered(db, f"bulk:{job.id}", job.issuer_id, title, head, fields, corp_id=_sender_corp(job))


# ------------------------------------------------------------------ the switch

def is_on(db: Session, discord_user_id: int, kind: str = "delivery") -> bool:
    u = db.get(HaulDiscordUser, discord_user_id)
    return (kind == "delivery") if u is None else bool(getattr(u, COLUMN[kind]))


def set_on(db: Session, discord_user_id: int, on: bool, name: str | None = None, kind: str = "delivery") -> None:
    u = db.get(HaulDiscordUser, discord_user_id)
    if u is None:                                       # not logged in yet: remember the choice for later
        u = HaulDiscordUser(discord_user_id=discord_user_id, discord_name=(name or "")[:64] or None)
        db.add(u)
    setattr(u, COLUMN[kind], on)
    if not on:                                          # nothing of this kind already queued goes out either
        prefix = ("pickup:",) if kind == "pickup" else ("courier:", "bulk:")
        for dm in db.scalars(select(HaulCustomerDM).where(HaulCustomerDM.discord_user_id == discord_user_id,
                                                          HaulCustomerDM.status == "pending")):
            if dm.ref.startswith(prefix):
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


def state_text(on: bool, pickup: bool | None = None) -> str:
    """What /alerts and the buttons answer: each alert and whether it's on."""
    lines = ["🔔 Delivery alerts are **on**: a private message when we deliver your haul." if on
             else "🔕 Delivery alerts are **off**."]
    if pickup is not None:
        lines.append("🚚 Pick-up alerts are **on**: a private message when we pick it up, with a link to follow it." if pickup
                     else "🚚 Pick-up alerts are **off** (switch them on below if you want them).")
    return "\n".join(lines)


# ------------------------------------------------------------------ sending

def _budget_left(now: float | None = None) -> int:
    now = time.monotonic() if now is None else now
    while _sent and now - _sent[0] > 3600:
        _sent.popleft()
    return max(0, get_settings().discord_customer_dms_per_hour - len(_sent))


def card(title: str, body: str, fields: list | None = None) -> discord.Embed:
    """The DM as Discord shows it: title, header, the fields (three to a row), the way out."""
    from app.services.hauling_v2.bot_texts import DM_FOOTER
    if not fields:                                      # messages queued before cards had fields
        return discord.Embed(title=title, description=body + "\n\n" + DM_FOOTER, color=0x22C55E)
    e = discord.Embed(title=title, description=body or None, color=0x22C55E)
    for name, value, inline in fields[:25]:
        e.add_field(name=str(name)[:256] or "\u200b", value=str(value)[:1024] or "\u200b", inline=bool(inline))
    e.set_footer(text=DM_FOOTER.removeprefix("-# "))
    return e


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
        todo = [(d.id, d.discord_user_id, d.title, d.body, d.fields) for d in db.scalars(
            select(HaulCustomerDM).where(HaulCustomerDM.status == "pending")
            .order_by(HaulCustomerDM.id).limit(left))]
    sent = 0
    import json
    for dm_id, uid, title, body, fields in todo:
        status, error = "sent", None
        try:
            user = await bot.fetch_user(uid)
            await user.send(embed=card(title, body, json.loads(fields) if fields else None))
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
