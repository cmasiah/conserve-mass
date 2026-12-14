"""Hauling v2: keep a customer's place in the Discord server in step with who they logged in as.

After /login the customer's server nickname becomes their character's name, they get the
Pilot role, and the Cherry role is given or taken away by whether their corporation has hub
prices. Nothing happens unless DISCORD_GUILD_ID is set. Every step is best effort: Discord
refuses to rename the server's owner or anyone ranked above the bot, and a customer who
logged in from a DM may not be in the server at all. None of that may break the login.
"""
from __future__ import annotations

import logging

import discord

from app.config import get_settings

log = logging.getLogger(__name__)
REASON = "Logged in with EVE (/login)"
GONE = "No longer linked, blocked, or left the alliance"


async def apply(discord_user_id: int, bot=None) -> list[str]:
    """Bring one account's nickname and roles in line with what the app knows right now:
    after a login, an unlink, a block (or its lifting), or a change of corporation."""
    from app.db import session_scope
    from app.services.hauling_v2 import discord_quotes
    with session_scope() as db:
        name, pilot, cherry = discord_quotes.roles_for(db, discord_user_id)
    return await after_login(discord_user_id, name if pilot else "", cherry, bot=bot, pilot=pilot)


async def after_login(discord_user_id: int, character_name: str, cherry: bool, bot=None, pilot: bool = True) -> list[str]:
    """Rename and sort one member. Returns what was done ("nickname", "pilot", "pilot removed",
    "cherry", "cherry removed"), for the log and the tests. pilot=False: not one of ours (never
    linked, unlinked, blocked, or left), so the roles come off."""
    s = get_settings()
    if bot is None:
        from app.discord_bot import bot
    if not s.discord_guild_id or not bot.is_ready():
        return []
    guild, done = s.discord_guild_id, []

    async def step(what: str, call) -> None:
        try:
            await call
            done.append(what)
        except discord.HTTPException as e:               # not a member, the owner, or ranked above the bot
            log.info("Discord %s for %s skipped: %s", what, discord_user_id, e)

    if character_name:
        await step("nickname", bot.http.edit_member(guild, discord_user_id, nick=character_name[:32], reason=REASON))
    if s.discord_pilot_role_id:
        if pilot:
            await step("pilot", bot.http.add_role(guild, discord_user_id, s.discord_pilot_role_id, reason=REASON))
        else:
            await step("pilot removed", bot.http.remove_role(guild, discord_user_id, s.discord_pilot_role_id, reason=GONE))
    if s.discord_cherry_role_id:
        if cherry and pilot:
            await step("cherry", bot.http.add_role(guild, discord_user_id, s.discord_cherry_role_id, reason=REASON))
        else:
            await step("cherry removed", bot.http.remove_role(guild, discord_user_id, s.discord_cherry_role_id, reason=REASON))
    if s.discord_alerts_role_id:                          # delivery alerts: on unless they switched them off
        from app.db import session_scope
        from app.services.hauling_v2 import customer_alerts
        with session_scope() as db:
            alerts = pilot and customer_alerts.is_on(db, discord_user_id)
        if alerts:
            await step("alerts", bot.http.add_role(guild, discord_user_id, s.discord_alerts_role_id, reason=REASON))
        else:
            await step("alerts removed", bot.http.remove_role(guild, discord_user_id, s.discord_alerts_role_id, reason=GONE))
    return done
