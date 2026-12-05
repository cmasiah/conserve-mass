"""Discord bot that DMs the owner, plus a few owner-only slash commands."""
import asyncio
import logging

from pathlib import Path

import discord
from discord import app_commands
from sqlalchemy import select

from app.config import get_settings
from app.db import session_scope
from app.utils import fmt_delta, fmt_isk, fmt_m3

log = logging.getLogger(__name__)

COLORS = {
    "new_contract": 0x2ECC71, "expiring": 0xF1C40F, "delivery_due": 0xE67E22,
    "status_failed": 0xE74C3C, "status_cancelled": 0x95A5A6, "status_deleted": 0x95A5A6,
    "status_finished": 0x3498DB, "status_accepted": 0x9B59B6, "token_invalid": 0xE74C3C,
}


ICONS = {"sp_free": Path(__file__).parent / "web" / "static" / "free-skillpoints.png"}
CORP_ICON = Path(__file__).parent / "web" / "static" / "conserve-mass-icon.png"
COLORS["sp_free"] = 0x2EC4D6


class ConserveMassBot(discord.Client):
    def __init__(self) -> None:
        super().__init__(intents=discord.Intents.none())  # DMs need no privileged intents
        self.tree = app_commands.CommandTree(self)
        self._owner: discord.User | None = None
        self._task: asyncio.Task | None = None
        self._register_commands()

    # ------------------------------------------------------------ lifecycle
    @property
    def configured(self) -> bool:
        s = get_settings()
        return bool(s.discord_bot_token and s.discord_owner_user_id)

    def start_background(self) -> None:
        if not self.configured:
            log.warning("Discord not configured (DISCORD_BOT_TOKEN / DISCORD_OWNER_USER_ID); "
                        "notifications will queue until it is.")
            return
        self._task = asyncio.create_task(self._run(), name="discord-bot")

    async def _run(self) -> None:
        try:
            await self.start(get_settings().discord_bot_token)
        except discord.LoginFailure:
            log.error("Discord login failed — check DISCORD_BOT_TOKEN")
        except Exception:  # noqa: BLE001
            log.exception("Discord bot crashed")

    async def stop(self) -> None:
        if not self.is_closed():
            await self.close()
        if self._task:
            self._task.cancel()

    async def setup_hook(self) -> None:
        try:
            await self.tree.sync()
        except discord.HTTPException as e:
            log.warning("Slash command sync failed: %s", e)

    async def on_ready(self) -> None:
        log.info("Discord bot connected as %s", self.user)

    def is_ready_for_dm(self) -> bool:
        return self.configured and self.is_ready()

    async def _get_owner(self) -> discord.User:
        if self._owner is None:
            self._owner = await self.fetch_user(get_settings().discord_owner_user_id)
        return self._owner

    async def send_owner(self, title: str, body: str, url: str | None, kind: str) -> None:
        embed = discord.Embed(title=title, description=body[:4000], url=url,
                              color=COLORS.get(kind, 0x7F8C8D))
        embed.set_footer(text="Conserve Mass Ops")
        owner = await self._get_owner()
        icon = ICONS.get(kind)
        if icon and icon.exists():                       # sent as an attachment: Discord can't reach a LAN address
            embed.set_thumbnail(url=f"attachment://{icon.name}")
            await owner.send(embed=embed, file=discord.File(icon, filename=icon.name))
            return
        await owner.send(embed=embed)

    # ------------------------------------------------------------ commands
    def _register_commands(self) -> None:
        def owner_only(interaction: discord.Interaction) -> bool:
            return interaction.user.id == get_settings().discord_owner_user_id

        ctx = app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        inst = app_commands.allowed_installs(guilds=True, users=True)

        @self.tree.command(name="contracts", description="List open Conserve Mass courier contracts")
        @ctx
        @inst
        async def contracts_cmd(interaction: discord.Interaction) -> None:
            if not owner_only(interaction):
                await interaction.response.send_message("Not authorized.", ephemeral=True)
                return
            from app.models import Contract
            with session_scope() as db:
                rows = db.scalars(
                    select(Contract).where(Contract.status.in_(["outstanding", "in_progress"]),
                                           Contract.type == "courier")
                    .order_by(Contract.date_issued)).all()
                if not rows:
                    text = "No open courier contracts. 🛌"
                else:
                    lines = []
                    for c in rows[:20]:
                        who = c.customer.name if c.customer and c.customer.name else c.issuer_id
                        a = c.start_location.system_name if c.start_location else "?"
                        b = c.end_location.system_name if c.end_location else "?"
                        when = (f"due {fmt_delta(c.deadline)}" if c.deadline
                                else f"expires {fmt_delta(c.date_expired)}")
                        lines.append(f"`{c.status:<11}` **{a} → {b}** · {fmt_m3(c.volume_m3)} · "
                                     f"{fmt_isk(c.reward_isk)} · {who} · {when}")
                    text = "\n".join(lines)
            await interaction.response.send_message(text[:1900], ephemeral=True)

        @self.tree.command(name="sync", description="Poll ESI for contracts now")
        @ctx
        @inst
        async def sync_cmd(interaction: discord.Interaction) -> None:
            if not owner_only(interaction):
                await interaction.response.send_message("Not authorized.", ephemeral=True)
                return
            from app.jobs.scheduler import trigger_sync_now
            trigger_sync_now()
            await interaction.response.send_message(
                "Sync queued (ESI caches contracts for ~5 min).", ephemeral=True)

        # ---- freight quotes: the same engine the Haul planner prices with
        def may_quote(interaction: discord.Interaction) -> bool:
            return get_settings().discord_freight_public or owner_only(interaction)

        async def systems(interaction: discord.Interaction, current: str):
            from app.services import freight
            with session_scope() as db:
                names = freight.fountain_names(db, current)
            return [app_commands.Choice(name=n, value=n) for n in names]

        async def run_quote(interaction: discord.Interaction, kind: str, pickup: str, destination: str,
                            volume: str, collateral: str | None) -> None:
            if not may_quote(interaction):
                await interaction.response.send_message("Not authorized.", ephemeral=True)
                return
            await interaction.response.defer(thinking=True)
            from app.services import freight, jump as jsvc

            def work():
                with session_scope() as db:
                    crew = freight.fleet(db)                       # your JFs and pilots, as the planner sees them
                    res = freight.quote(db, kind, pickup, destination, volume, collateral, pilots=crew)
                    res["fleet"] = [f"{p.name} ({p.ship_name or 'JF'}, {p.fuel_name})" for p in (crew or [])]
                    return res
            try:
                await jsvc.ensure_incursions(30)            # keeps cyno-jammed systems out of the route
            except Exception:  # noqa: BLE001
                log.warning("Incursion refresh failed; quoting with what we have")
            res = await asyncio.to_thread(work)
            if res.get("error"):
                await interaction.followup.send(res["error"], ephemeral=True)
                return
            if CORP_ICON.exists():                         # top-right thumbnail, sent as an attachment
                await interaction.followup.send(embed=freight_embed(res),
                                                file=discord.File(CORP_ICON, filename=CORP_ICON.name))
            else:
                await interaction.followup.send(embed=freight_embed(res))
            if owner_only(interaction):                    # the margin is for the owner's eyes only
                i = res["internal"]
                await interaction.followup.send(
                    f"Cost {fmt_isk(i['cost'])} · profit {fmt_isk(i['profit'])} · {i['hulls']} JF · "
                    f"{', '.join(i['flags']) or 'no floor hit'} · priced with "
                    f"{', '.join(res.get('fleet') or []) or 'the reference Nomads'}", ephemeral=True)

        @self.tree.command(name="freight", description="Price a courier: pickup, destination, volume, collateral")
        @app_commands.describe(pickup_system="Fountain system to pick up in", destination="Fountain system to deliver to",
                               volume="m³, up to 340,000 (340,000 · 340,000.00 · 340k)",
                               collateral="ISK (123,345,678.00 · 123m · 12b). No fee up to 5b")
        @app_commands.autocomplete(pickup_system=systems, destination=systems)
        @ctx
        @inst
        async def freight_cmd(interaction: discord.Interaction, pickup_system: str, destination: str,
                              volume: str, collateral: str) -> None:
            await run_quote(interaction, "courier", pickup_system, destination, volume, collateral)

        @self.tree.command(name="freight_bulk", description="Price a bulk haul: pickup, destination, volume")
        @app_commands.describe(pickup_system="Fountain system to pick up in", destination="Fountain system to deliver to",
                               volume="m³ (340,000 · 340k · 1.2m)")
        @app_commands.autocomplete(pickup_system=systems, destination=systems)
        @ctx
        @inst
        async def freight_bulk_cmd(interaction: discord.Interaction, pickup_system: str, destination: str,
                                   volume: str) -> None:
            await run_quote(interaction, "bulk", pickup_system, destination, volume, None)


def freight_embed(res: dict) -> discord.Embed:
    """The quote as the customer sees it. Courier, Collateral and Reward are code blocks, which
    Discord gives a copy button, to paste straight into the in-game contract."""
    embed = discord.Embed(
        title=res["corp"],
        description=f"**{res['pickup']} → {res['destination']}** | {res['ly']:.2f} LY | Dynamic pricing",
        color=0xF1C40F)
    embed.set_thumbnail(url=f"attachment://{CORP_ICON.name}")
    embed.add_field(name="Courier to", value=f"```{res['corp']}```", inline=False)
    embed.add_field(name="Route", value=f"{res['pickup']} → {res['destination']}", inline=True)
    embed.add_field(name="Volume", value=f"{res['volume']:,.0f} m³", inline=True)
    if res["kind"] == "courier":
        embed.add_field(name="Collateral", value=f"```{res['collateral']:.0f}```", inline=False)
    embed.add_field(name="Expiration", value=res["expires"], inline=True)
    embed.add_field(name="Days to complete", value=res["days"], inline=True)
    embed.add_field(name="Rate", value=f"{res['rate']:,.2f} ISK/m³", inline=False)
    if res["kind"] == "courier":
        embed.add_field(name="Collateral fee", value=f"{res['collateral_fee']:,.0f} ISK", inline=True)
    embed.add_field(name="Reward", value=f"```{res['reward']}```\n{res['reward']:,.0f} ISK", inline=False)
    embed.set_footer(text="Conserve Mass Ops")
    return embed


bot = ConserveMassBot()
