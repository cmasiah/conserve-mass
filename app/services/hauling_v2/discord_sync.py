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


async def after_login(discord_user_id: int, character_name: str, cherry: bool, bot=None) -> list[str]:
    """Rename and sort one member. Returns what was done ("nickname", "pilot", "cherry",
    "cherry removed"), for the log and the tests."""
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
        await step("pilot", bot.http.add_role(guild, discord_user_id, s.discord_pilot_role_id, reason=REASON))
    if s.discord_cherry_role_id:
        if cherry:
            await step("cherry", bot.http.add_role(guild, discord_user_id, s.discord_cherry_role_id, reason=REASON))
        else:
            await step("cherry removed", bot.http.remove_role(guild, discord_user_id, s.discord_cherry_role_id, reason=REASON))
    return done
