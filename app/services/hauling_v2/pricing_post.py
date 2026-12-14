"""Hauling v2: the pricing post the bot keeps in one Discord channel.

The owner's own words, with every number taken from Hauling Setup (collateral with no fee,
the courier volume and collateral caps) and from the bulk intake (how long contracts keep
being combined into one job). With DISCORD_PRICING_CHANNEL_ID set, the bot keeps ONE
message there and edits it in place when a number changes, so nothing in that channel is
ever typed by hand. Checked when Setup's prices are saved, and every few minutes.
"""
from __future__ import annotations

import hashlib
import logging

import discord

from app.config import get_settings
from app.db import session_scope
from app.services import jump

log = logging.getLogger(__name__)

POST_KEY = "hv2:pricing_post"        # {"message_id", "hash"}


def refusal(e: Exception) -> str:
    """Discord's refusal in words the owner can act on."""
    code = getattr(e, "code", 0)
    if code in (50001, 50013) or getattr(e, "status", 0) == 403:
        return "Discord refused: give the bot's role View Channel, Send Messages and Embed Links in that channel"
    if code == 10003 or getattr(e, "status", 0) == 404:
        return "Discord can't find that channel: check the channel ID"
    return f"Discord refused: {e}"[:200]


def isk(v: float) -> str:
    """25b, 1.5b, 500m: how the post writes ISK."""
    for div, unit in ((1e12, "t"), (1e9, "b"), (1e6, "m")):
        if v >= div:
            return f"{v / div:.2f}".rstrip("0").rstrip(".") + unit
    return f"{v:,.0f}"


def text(db) -> str:
    from app.services.hauling_v2 import pricing, triage
    s = pricing.load_settings(db)
    gap = int(triage.GAP.total_seconds() // 60)
    m3 = f"{s.courier_max_m3:,.0f}"
    return f"""# :moneybag: PRICING AND HOW IT WORKS
Every quote is priced for **your** route and **your** load at the moment you ask. Run the command and you have the exact number.

## What moves the price
- **Route:** distance, and how many jumps the freighter needs
- **Volume:** bigger loads sit in a higher load class
- **Collateral:** no fee up to **{isk(s.collateral_free)} ISK**. Above that, a small fee on the extra is added and shown on your card.
- **Live conditions:** fuel prices, and systems where no cyno can be lit
- **Corp rates:** Cherry Defence members get hub pricing to/from home and our hubs, applied automatically after `/login`

Small parcels have a simple flat price.

## Couriers: `/freight`
- Up to **{m3} m³** and **{isk(s.courier_max_collateral)} ISK** collateral per contract
- The card shows the Reward to be set.

## Bulk: `/freight_bulk`
- For loads over {m3} m³, stockpiles and long item lists
- Give a volume, or paste a **Janice** appraisal link for an item list
- Several pickups? Just send the contracts. Everything you send within {gap} minutes is combined into one job automatically on the backend."""


def plan(db) -> dict:
    body = text(db)
    state = dict(jump._get_json(db, POST_KEY, {}) or {})
    digest = hashlib.sha1(body.encode()).hexdigest()[:16]
    return {"text": body, "hash": digest, "message_id": state.get("message_id"), "changed": digest != state.get("hash"),
            "error": state.get("error")}


async def sync(bot=None) -> str:
    """Post the pricing message if it isn't there; edit it when a number changed.
    Returns "posted", "edited" or ""."""
    channel_id = get_settings().discord_pricing_channel_id
    if not channel_id:
        return ""
    if bot is None:
        from app.discord_bot import bot
    if not bot.is_ready():
        return ""
    with session_scope() as db:
        p = plan(db)
    if p["message_id"] and not p["changed"] and not p["error"]:
        return ""
    channel, mid, done = bot.get_partial_messageable(channel_id), p["message_id"], ""
    try:
        if mid:
            try:
                await channel.get_partial_message(mid).edit(content=p["text"])
                done = "edited"
            except discord.NotFound:                       # someone deleted it: post it again
                mid = None
        if not mid:
            mid = (await channel.send(p["text"])).id
            done = "posted"
    except discord.HTTPException as e:                     # no permission there, a wrong ID
        log.warning("Pricing channel not updated: %s", e)
        with session_scope() as db:                        # shown on Setup → Discord; tried again in 5 min
            state = dict(jump._get_json(db, POST_KEY, {}) or {})
            state["error"] = refusal(e)
            jump._set_json(db, POST_KEY, state)
            db.commit()
        return ""
    with session_scope() as db:
        jump._set_json(db, POST_KEY, {"message_id": mid, "hash": p["hash"]})
        db.commit()
    return done
