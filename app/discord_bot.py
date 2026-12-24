"""Discord bot that DMs the owner, plus a few owner-only slash commands."""
import asyncio
import logging
import re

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
    "status_rejected": 0x95A5A6, "status_finished": 0x3498DB, "status_accepted": 0x22C55E,
    "token_invalid": 0xE74C3C, "char_accepted": 0xF5B43C, "char_expiring": 0xF1C40F,
    "inbox_contract": 0x5DADE2, "jf_fuel_low": 0xE67E22, "industry_job_ready": 0x1ABC9C,
    "research_job_ready": 0x48C9B0, "slots_idle": 0x7F8C8D, "stock_low": 0xE67E22,
    "skill_queue": 0xAF7AC5, "pi_expiring": 0x27AE60, "update_available": 0xE8A03C, "test": 0x3498DB,
}


_FIELD = re.compile(r"^\*\*(.+?):\*\*\s*(.*)$")


def card_parts(body: str) -> tuple[str, list[tuple[str, str, bool]]]:
    """Split a DM body into its free text and its "**Label:** value" lines, which become the
    card's fields (short ones side by side). A label alone on its line takes the bullet lines
    under it ("**Items:**" then "• 4 × Obelisk")."""
    desc, fields, lines, i = [], [], (body or "").split("\n"), 0
    while i < len(lines):
        m = _FIELD.match(lines[i].strip())
        if not m or len(fields) >= 24:
            desc.append(lines[i])
            i += 1
            continue
        name, val = m.group(1), m.group(2).strip()
        i += 1
        if not val:
            block = []
            while i < len(lines) and lines[i].strip().startswith(("•", "…", "-")):
                block.append(lines[i].strip())
                i += 1
            val = "\n".join(block) or "—"
        fields.append((name[:256], val[:1024], len(val) <= 32 and "\n" not in val))
    return "\n".join(desc).strip(), fields


ICONS = {"sp_free": Path(__file__).parent / "web" / "static" / "free-skillpoints.png"}
CORP_ICON = Path(__file__).parent / "web" / "static" / "conserve-mass-icon.png"
COLORS["sp_free"] = 0x2EC4D6


def dm_card(title: str, body: str, url: str | None, kind: str, *, thumb: str | None = None,
            image: str | None = None, author: tuple[str, str] | None = None) -> dict:
    """The DM as a card: coloured edge, the character it's about at the top, the labelled
    lines as fields, a ship render or item icon, a timestamp. Returns send() keyword args."""
    from datetime import datetime, timezone

    from app.services.prefs import KINDS
    desc, fields = card_parts(body)
    embed = discord.Embed(title=title, description=desc[:4000] or None, url=url,
                          color=COLORS.get(kind, 0x7F8C8D), timestamp=datetime.now(timezone.utc))
    if author:
        embed.set_author(name=author[0], icon_url=author[1])
    for name, value, inline in fields:
        embed.add_field(name=name, value=value, inline=inline)
    label = next((k.label for k in KINDS if k.key == kind), "")
    embed.set_footer(text="Conserve Mass Ops" + (f" · {label}" if label else ""))
    if image:
        embed.set_image(url=image)
    icon = ICONS.get(kind)
    if thumb:
        embed.set_thumbnail(url=thumb)               # EVE's image server: public, Discord fetches it
    elif icon and icon.exists():                     # our own picture: attached (Discord can't reach a LAN address)
        embed.set_thumbnail(url=f"attachment://{icon.name}")
        return {"embed": embed, "file": discord.File(icon, filename=icon.name)}
    return {"embed": embed}


class ConserveMassBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.none()
        intents.guilds = True                             # not privileged: keeps the server's channels, roles and
        super().__init__(intents=intents)                 # the bot's own member in memory (the Discord page reads them)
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
        self.add_view(TicketOpenView())          # the support buttons keep working after a restart
        self.add_view(TicketCloseView())
        self.add_view(AlertsView())              # the alerts channel's on/off buttons
        try:
            await self.tree.sync()
        except discord.HTTPException as e:
            log.warning("Slash command sync failed: %s", e)

    async def on_ready(self) -> None:
        log.info("Discord bot connected as %s", self.user)
        try:
            await self._get_owner()                # so a preview can show your name where you're mentioned
        except discord.HTTPException as e:
            log.info("Couldn't look up the owner's Discord account: %s", e)
        await bot_posts(self)

    def is_ready_for_dm(self) -> bool:
        return self.configured and self.is_ready()

    @property
    def owner_name(self) -> str:
        """The owner's Discord name, once the bot has looked the account up ("" before)."""
        u = self._owner
        return (getattr(u, "display_name", None) or getattr(u, "name", None) or "") if u is not None else ""

    async def _get_owner(self) -> discord.User:
        if self._owner is None:
            self._owner = await self.fetch_user(get_settings().discord_owner_user_id)
        return self._owner

    async def send_owner(self, title: str, body: str, url: str | None, kind: str, *,
                         thumb: str | None = None, image: str | None = None,
                         author: tuple[str, str] | None = None) -> None:
        owner = await self._get_owner()
        await owner.send(**dm_card(title, body, url, kind, thumb=thumb, image=image, author=author))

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
        async def systems(interaction: discord.Interaction, current: str):
            from app.services import freight
            with session_scope() as db:
                names = freight.fountain_names(db, current)
            return [app_commands.Choice(name=n, value=n) for n in names]

        async def run_quote(interaction: discord.Interaction, kind: str, pickup: str, destination: str,
                            volume: str, collateral: str | None, items: str = "") -> None:
            """Hauling v2: the same engine as the Command Center. Who may ask is decided
            first (a blocked person gets their own message, privately)."""
            from app.services import jump as jsvc
            from app.services.hauling_v2 import discord_quotes as dq
            cfg = get_settings()
            who = dict(discord_user_id=interaction.user.id, is_owner=owner_only(interaction),
                       public=cfg.discord_freight_public, link_ready=__import__("app.services.hauling_v2.linking", fromlist=["ready"]).ready())

            def allowed():
                with session_scope() as db:
                    return dq.may_ask(db, who["discord_user_id"], is_owner=who["is_owner"], public=who["public"],
                                      link_ready=who["link_ready"])

            def work():
                with session_scope() as db:
                    ans = dq.answer(db, discord_name=str(interaction.user), kind=kind, pickup=pickup,
                                    destination=destination, volume=volume, collateral=collateral, items=items, **who)
                    db.commit()
                    return ans
            no = await asyncio.to_thread(allowed)
            if no is not None:
                card = login_card(interaction.user) if no.outcome == dq.UNLINKED else None
                if card:                                   # not logged in yet: the login button right here
                    await interaction.response.send_message(no.text, embed=card[0], view=card[1], ephemeral=True)
                else:
                    await interaction.response.send_message(no.text, ephemeral=True)
                return
            await interaction.response.defer(thinking=True, ephemeral=True)   # a quote is for the person who asked, nobody else
            try:
                await jsvc.ensure_incursions(30)            # keeps cyno-jammed systems out of the route
            except Exception:  # noqa: BLE001
                log.warning("Incursion refresh failed; quoting with what we have")
            ans = await asyncio.to_thread(work)
            if not ans.public:
                await interaction.followup.send(ans.text, ephemeral=True)
                return
            url = route_url(kind, pickup, destination, volume, collateral, items)   # See the route, inside the card
            if CORP_ICON.exists():                         # top-right thumbnail, sent as an attachment
                await interaction.followup.send(embed=quote_embed(ans, thumbnail=True, route=url), ephemeral=True,
                                                file=discord.File(CORP_ICON, filename=CORP_ICON.name))
            else:
                await interaction.followup.send(embed=quote_embed(ans, route=url), ephemeral=True)
            if who["is_owner"]:                            # the margin is for the owner's eyes only
                await interaction.followup.send(embed=private_embed(ans), ephemeral=True)

        @self.tree.command(name="login", description="Log in with your EVE character so the bot can quote you")
        @ctx
        @inst
        async def login_cmd(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)          # answer Discord at once, whatever happens next
            try:
                card = login_card(interaction.user)
                if card is None:
                    await interaction.followup.send("Login isn't set up yet.", ephemeral=True)
                    return
                await interaction.followup.send(embed=card[0], view=card[1], ephemeral=True)
            except Exception:  # noqa: BLE001 — say so in Discord and keep the reason in the log
                log.exception("/login failed")
                await interaction.followup.send("Couldn't make a login button just now. The reason is in the app's log.", ephemeral=True)

        @self.tree.command(name="alerts", description="Switch your delivery and pick-up alerts on or off")
        @ctx
        @inst
        async def alerts_cmd(interaction: discord.Interaction) -> None:
            from app.services.hauling_v2 import customer_alerts
            with session_scope() as db:
                on = customer_alerts.is_on(db, interaction.user.id)
                pickup = customer_alerts.is_on(db, interaction.user.id, "pickup")
            await interaction.response.send_message(customer_alerts.state_text(on, pickup), view=AlertsView(), ephemeral=True)

        @self.tree.command(name="ticket", description="Open a private support thread with Dispatch")
        @ctx
        @inst
        async def ticket_cmd(interaction: discord.Interaction) -> None:
            await open_ticket(interaction)

        @self.tree.command(name="link", description="Ask for your alt corporation to be linked to you, so its contracts get your rates")
        @app_commands.describe(alt_corporation="The corporation's exact name, as on its in-game info window")
        @ctx
        @inst
        async def link_cmd(interaction: discord.Interaction, alt_corporation: str) -> None:
            """A logged-in customer names their alt corporation; it waits on Setup for the owner."""
            from app.esi import client as esi
            from app.models import HaulDiscordUser
            from app.services.hauling_v2 import alt_links, discord_quotes as dq, linking
            cfg = get_settings()
            me = interaction.user.id

            def allowed():
                with session_scope() as db:
                    user = db.get(HaulDiscordUser, me)
                    if user is None or not user.character_id:
                        return dq.Answer(dq.UNLINKED, customers_reply(db, "unlinked"))
                    return dq.may_ask(db, me, is_owner=False, public=cfg.discord_freight_public, link_ready=linking.ready())

            def file(corp_id: int, corp_name: str) -> str:
                with session_scope() as db:
                    user = db.get(HaulDiscordUser, me)
                    got = alt_links.submit(db, user, corp_id, corp_name)
                    if got == alt_links.SENT:
                        alt_links.notify(db, corp_name, user)
                    db.commit()
                    return got
            await interaction.response.defer(ephemeral=True)
            no = await asyncio.to_thread(allowed)
            if no is not None:
                card = login_card(interaction.user) if no.outcome == dq.UNLINKED else None
                if card:
                    await interaction.followup.send(no.text, embed=card[0], view=card[1], ephemeral=True)
                else:
                    await interaction.followup.send(no.text, ephemeral=True)
                return
            name = alt_corporation.strip()[:64]
            try:
                hit = await alt_links.find_corporation(name)
            except esi.EsiError:
                await interaction.followup.send(alt_links.TEXT["down"], ephemeral=True)
                return
            if hit is None:
                await interaction.followup.send(alt_links.TEXT["unknown"].format(corp=name), ephemeral=True)
                return
            got = await asyncio.to_thread(file, *hit)
            await interaction.followup.send(alt_links.TEXT[got].format(corp=hit[1]), ephemeral=True)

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

        @self.tree.command(name="quote", description="Same as /freight: price a courier")
        @app_commands.describe(pickup_system="Fountain system to pick up in", destination="Fountain system to deliver to",
                               volume="m³, up to 340,000 (340,000 · 340,000.00 · 340k)",
                               collateral="ISK (123,345,678.00 · 123m · 12b). No fee up to 5b")
        @app_commands.autocomplete(pickup_system=systems, destination=systems)
        @ctx
        @inst
        async def quote_cmd(interaction: discord.Interaction, pickup_system: str, destination: str,
                            volume: str, collateral: str) -> None:
            await run_quote(interaction, "courier", pickup_system, destination, volume, collateral)

        @self.tree.command(name="freight_bulk", description="Price a bulk haul: pickup, destination, then m³ or a Janice link")
        @app_commands.describe(pickup_system="Fountain system to pick up in", destination="Fountain system to deliver to",
                               volume="m³ (500k · 440,000 · 1.5m) or a Janice link")
        @app_commands.autocomplete(pickup_system=systems, destination=systems)
        @ctx
        @inst
        async def freight_bulk_cmd(interaction: discord.Interaction, pickup_system: str, destination: str,
                                   volume: str) -> None:
            # One box: a Janice appraisal link is read as its items, anything else as m³.
            link = "janice.e-351.com/a/" in volume
            await run_quote(interaction, "bulk", pickup_system, destination, "" if link else volume, None,
                            volume.strip() if link else "")


async def open_ticket(interaction: discord.Interaction) -> None:
    """The Open a ticket button and /ticket: the member's ticket, new or the one already open."""
    from app.services.hauling_v2 import tickets
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        thread, new = await tickets.open_for(interaction.client, interaction.user.id,
                                             getattr(interaction.user, "display_name", "") or str(interaction.user), TicketCloseView())
    except tickets.TicketError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    except discord.HTTPException as e:
        log.warning("Ticket not opened: %s", e)
        await interaction.followup.send("Couldn't open a ticket just now. Dispatch has been told in the app's log.", ephemeral=True)
        return
    await interaction.followup.send((f"Your ticket is open: <#{thread}>" if new else f"You already have a ticket open: <#{thread}>"),
                                    ephemeral=True)


class TicketOpenView(discord.ui.View):
    """The button on the support channel's message. Persistent: no timeout, a fixed id."""
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="Open a ticket", emoji="🎫", style=discord.ButtonStyle.primary, custom_id="cm:ticket:open")
    async def open_(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await open_ticket(interaction)


def contract_terms() -> tuple[str, str]:
    """("1 week", "7 days"): the contract window the quote card asks for, from Hauling Setup."""
    from app.services.hauling_v2 import pricing
    with session_scope() as db:
        s = pricing.load_settings(db)
    d = int(round(s.contract_days))
    return pricing.days_text(s.contract_expiration), f"{d} day{'s' if d != 1 else ''}"


async def bot_posts(client=None) -> dict[str, str]:
    """Bring every message the bot keeps in a channel up to date, each on its own so one channel
    failing never stops the others. {what: "posted" | "edited" | "" (nothing to do) | error}.
    Run at start-up, every 5 minutes, and from Setup → Discord's Post now."""
    from app.services import discord_posts
    from app.services.hauling_v2 import status_board
    client = client or bot
    if not client.is_ready():
        return {"Bot": "not connected to Discord yet"}
    steps = {"Status": lambda: status_board.sync(client), "Messages": lambda: discord_posts.refresh(client)}
    out = {}
    for name, step in steps.items():
        try:
            r = await step()
            if isinstance(r, dict):
                out.update(r)
            else:
                out[name] = ", ".join(r) if isinstance(r, list) else (r or "")
        except Exception as e:  # noqa: BLE001
            log.exception("Discord post failed: %s", name)
            out[name] = f"failed: {type(e).__name__}: {e}"[:200]
    return out


async def switch_alerts(interaction: discord.Interaction, on: bool, kind: str = "delivery") -> None:
    """A customer's own on/off for an alert, from the alerts channel or /alerts. The alerts
    role follows the delivery switch only."""
    from app.services.hauling_v2 import customer_alerts
    with session_scope() as db:
        customer_alerts.set_on(db, interaction.user.id, on, name=str(interaction.user), kind=kind)
        db.commit()
        delivery = customer_alerts.is_on(db, interaction.user.id)
        pickup = customer_alerts.is_on(db, interaction.user.id, "pickup")
    await interaction.response.send_message(customer_alerts.state_text(delivery, pickup), ephemeral=True)
    if kind == "delivery":
        await customer_alerts.apply_role(interaction.client, interaction.user.id, on)


class AlertsView(discord.ui.View):
    """On and Off for each alert: delivery (first row, on by default) and pick-up (second row,
    off until asked for). Persistent: no timeout, fixed ids, so the buttons in the alerts
    channel keep working after a restart. Each answer is private to whoever pressed."""
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="Delivery alerts on", emoji="🔔", style=discord.ButtonStyle.success, custom_id="cm:alerts:delivery:on", row=0)
    async def on_(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await switch_alerts(interaction, True)

    @discord.ui.button(label="Off", emoji="🔕", style=discord.ButtonStyle.secondary, custom_id="cm:alerts:delivery:off", row=0)
    async def off_(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await switch_alerts(interaction, False)

    @discord.ui.button(label="Pick-up alerts on", emoji="🚚", style=discord.ButtonStyle.primary, custom_id="cm:alerts:pickup:on", row=1)
    async def pickup_on(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await switch_alerts(interaction, True, "pickup")

    @discord.ui.button(label="Off", emoji="🔕", style=discord.ButtonStyle.secondary, custom_id="cm:alerts:pickup:off", row=1)
    async def pickup_off(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await switch_alerts(interaction, False, "pickup")


class TicketCloseView(discord.ui.View):
    """The Close button inside a ticket. Anyone in the thread may close it."""
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="Close ticket", emoji="🔒", style=discord.ButtonStyle.secondary, custom_id="cm:ticket:close")
    async def close_(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        from app.services.hauling_v2 import tickets
        await interaction.response.send_message(f"🔒 Closed by {interaction.user.mention}.",
                                                allowed_mentions=discord.AllowedMentions.none())
        try:
            await tickets.close(interaction.client, interaction.channel_id)
        except discord.HTTPException as e:
            log.warning("Ticket not closed: %s", e)
            await interaction.followup.send("Couldn't close it: the bot needs Manage Threads in the support channel.", ephemeral=True)


def customers_reply(db, which: str) -> str:
    from app.services.hauling_v2 import customers
    return customers.reply(db, which)


def quote_embed(ans, thumbnail: bool = False, route: str | None = None) -> discord.Embed:
    """A Hauling v2 quote as the customer sees it (sent privately), in one card: route, volume, who it goes to,
    collateral, rate and the Reward last. Courier to, Collateral and Reward are code blocks,
    which Discord gives a copy button, to paste straight into the in-game contract.
    Nothing private. With `route` (the hauling site opened on this quote), the heading is a link to it
    and "See the route" closes the card, under the Reward, where people end up looking."""
    q, courier, color = ans.quote, ans.kind == "courier", 0xF1C40F
    head = f"{ans.route.frm} → {ans.route.to} · {ans.route.ly:.2f} LY"
    card = discord.Embed(description=(f"# [{head}]({route})" if route else f"# {head}")
                         + ("\n🍒 **CDSY flat rate**" if q.cherry_rate else ""), color=color)
    card.set_author(name=COURIER_TO)
    if thumbnail:
        card.set_thumbnail(url=f"attachment://{CORP_ICON.name}")

    def row(name: str, text: str, box: bool = False, second: tuple[str, str] | None = None) -> None:
        """One row of up to two cells (the rest left blank). A copy box too long for a third of
        the card goes on a full row of its own, so it never wraps."""
        wide = box and len(text) > BOX_CHARS
        card.add_field(name=name, value=f"```{text}```" if box else text, inline=not wide)
        if wide:
            return
        if second:
            card.add_field(name=second[0], value=second[1], inline=True)
        for _ in range(1 if second else 2):
            card.add_field(name=BLANK, value=BLANK, inline=True)

    row("Route", f"{ans.route.frm} → {ans.route.to}", second=("Volume", f"{ans.m3:,.0f} m³"))
    rate = f"{q.price / ans.m3:,.2f} ISK/m³" if ans.m3 else "—"
    if courier:
        exp, days = contract_terms()
        row("Expiration", exp, second=("Days to complete", days))
        row("Courier to", COURIER_TO, box=True)
        row("Collateral", f"{ans.collateral:,.0f}", box=True)
        row("Rate", rate)
        if q.collateral_steps:
            card.add_field(name="Collateral fee", value=q.collateral_md(), inline=False)
    else:
        row("Item exchange to", COURIER_TO, box=True)
        row("Rate", rate, second=("Contract price", "0 ISK"))
        card.add_field(name="Payment", value="Paid on the return contract", inline=False)
    card.set_footer(text="Conserve Mass Ops")
    # The Reward closes the card, full width. With a discount the list price is struck through
    # above it, with a marker below.
    total = round(q.total)
    listed = round(q.list_price + q.collateral_fee) if q.list_price else 0
    off = q.discount and listed > total
    card.add_field(name="Reward" if courier else "Price",
                   value=(f"~~{listed:,} ISK~~\n" if off else "") + f"```{total:,}```", inline=False)
    if off:
        card.add_field(name=BLANK, value=f"🔻 **Discount: −{q.discount * 100:g}% applied**", inline=False)
    if route:
        card.add_field(name=BLANK, value=f"**[🗺️ See the route]({route})**", inline=False)
    return card


def route_url(kind: str, pickup: str, destination: str, volume: str, collateral: str | None, items: str = "") -> str | None:
    """The hauling site, opened on this quote: the route on the map and the same price. It
    asks them to sign in first, then brings them back to it. `seen=1`: not counted as a new
    quote. None when the site isn't set up (it signs in through /link)."""
    from urllib.parse import urlencode

    from app.config import get_settings
    s = get_settings()
    if not s.link_ready:
        return None
    q = {"kind": "bulk" if kind == "bulk" else "courier", "to": destination}
    if kind == "bulk":
        q["pickups"] = f"{pickup} {volume or items}".strip() if pickup else ""     # "System 500k" or "System <Janice link>"
    else:
        q.update(frm=pickup, m3=volume, collateral=collateral or "")
    return f"{s.link_root}/?{urlencode({k: v for k, v in q.items() if v})}&seen=1"


def track_view(url: str | None) -> "discord.ui.View | None":
    """The button under the quote card: See the route, on the hauling site."""
    if not url:
        return None
    view = discord.ui.View()
    view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label="See the route", emoji="🗺️", url=url))
    return view


def private_embed(ans) -> discord.Embed:
    """The owner's view of the same quote: the three prices, fuel, floor and profit."""
    e = discord.Embed(title="For your eyes only", description=ans.label, colour=0x71717A)
    for name, value in ans.private:
        e.add_field(name=name, value=value, inline=True)
    return e


LINK_TEXT = ("Press the button. It opens **EVE Online's own sign-in page** (login.eveonline.com): pick your "
             "character and approve.\n\n"
             "**What this does:** it tells Conserve Mass which character is yours, so /freight can quote you. "
             "It asks for **no permissions**: only your character's name, corporation and alliance are read. "
             "Your EVE password never reaches us, and nothing in-game can be done with it.\n\n"
             "The button works for {minutes} minutes. Wrong character? Run /login again and sign in with the right one.")

def login_card(user) -> tuple | None:
    """The private "log in" message: a picture of their Discord avatar linked to the corp
    (CONSERVE MASS · JUMP FREIGHT · FOUNTAIN · YOU MUST LOG IN), the 15-minute note, and the
    button to EVE's own sign-in. None when login isn't set up."""
    from app.services.hauling_v2 import linking
    url = linking.login_url(user.id, str(user))
    if not url:
        return None
    card = discord.Embed(description=LINK_FOOT.format(minutes=linking.LINK_MINUTES), color=0x10B981)
    root = get_settings().link_root
    if root.startswith("https://"):
        av = getattr(user, "avatar", None)
        key = getattr(av, "key", "") or ""
        from app.services.hauling_v2 import login_card as picture
        card.set_image(url=f"{root}/link/card.png?u={user.id}&a={key}&s={picture.sig(str(user.id), key)}")
    view = discord.ui.View()
    view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label="LOG IN with EVE Online", url=url))
    return card, view


LINK_FOOT = ("The link works for {minutes} minutes. After signing in, check the Discord name on the page and press "
             "**Confirm**. Wrong character? Run /login again and sign in with the right one.")


COURIER_TO = "Conserve Mass"        # who the courier contract goes to: never changes
BOX_CHARS = 14                      # room for 10,000,000,000; longer numbers get a full row instead of wrapping
BLANK = "\u200b"


def freight_embeds(res: dict) -> list[discord.Embed]:
    """The quote as the customer sees it: the details card, then the Reward under a big heading.
    Courier, Collateral and Reward are code blocks, which Discord gives a copy button, to paste
    straight into the in-game contract (numbers have thousands commas). A field is a third of the
    card wide, so the boxes hug their text; each sits on its own row under its label."""
    courier = res["kind"] == "courier"
    color = 0xF1C40F
    embed = discord.Embed(
        description=f"# {res['pickup']} → {res['destination']} · {res['ly']:.2f} LY\nDynamic pricing", color=color)
    embed.set_author(name=COURIER_TO)
    embed.set_thumbnail(url=f"attachment://{CORP_ICON.name}")

    def spacers(n: int) -> None:
        for _ in range(n):
            embed.add_field(name=BLANK, value=BLANK, inline=True)

    def row(name: str, text: str, box: bool = False, second: tuple[str, str] | None = None) -> None:
        """One row of up to two cells (the rest left blank). A copy box too long for a third of the
        card goes on a full row of its own, so it never wraps."""
        wide = box and len(text) > BOX_CHARS
        embed.add_field(name=name, value=f"```{text}```" if box else text, inline=not wide)
        if wide:
            return
        if second:
            embed.add_field(name=second[0], value=second[1], inline=True)
        spacers(2 if not second else 1)

    row("Route", f"{res['pickup']} → {res['destination']}", second=("Volume", f"{res['volume']:,.0f} m³"))
    row("Expiration", res["expires"], second=("Days to complete", res["days"]))
    row("Courier to", COURIER_TO, box=True)
    if courier:
        row("Collateral", f"{res['collateral']:,.0f}", box=True)
    rate = f"{res['rate']:,.2f} ISK/m³"
    row("Rate", rate, second=(("Collateral fee", f"{res['collateral_fee']:,.0f} ISK") if courier else None))
    embed.set_footer(text="Conserve Mass Ops")
    # The Reward gets a big heading of its own (headings only work in a description, not in a field).
    # With a discount the list price is struck through above the real reward, with a marker below.
    off = res.get("discount_pct") and res.get("list_price", 0) > res["reward"]
    reward = discord.Embed(description="## Reward" + (f"\n~~{res['list_price']:,} ISK~~" if off else ""),
                           color=0xE74C3C if off else color)
    reward.add_field(name=BLANK, value=f"```{res['reward']:,}```", inline=len(f"{res['reward']:,}") <= BOX_CHARS)
    if off:
        reward.add_field(name=BLANK, value=f"🔻 **Discount: −{res['discount_pct']}% applied**", inline=False)
    return [embed, reward]


bot = ConserveMassBot()
