"""The messages the bot keeps in Discord channels, written on the Discord page.

A message is plain Discord text (markdown, headings, lists). Where it says `{name}`, the
current value is put in when it's posted: `{collateral_free}` becomes "25b", and when that
setting changes the bot edits the message by itself. `{{` and `}}` write a brace.

Two kinds:
- built-ins, with parts the app adds: the pricing post, the alerts buttons, the Open a ticket
  button, and the service status card (its colour, logo and last-change time). Each goes to
  the channel its .env setting names unless the page picks another, and is posted as soon as
  that channel is set.
- your own messages: any channel, posted only when you press Post.

What you type is a draft until you publish it; the bot only ever re-renders the published
words, so half-finished edits never reach Discord. Mentions in a message never ping anyone.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass
from typing import Callable

import discord
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope, utcnow
from app.models import DiscordPost
from app.services import jump

log = logging.getLogger(__name__)

CUSTOM, PRICING, ALERTS, TICKETS, STATUS = "custom", "pricing", "alerts", "tickets", "status"
BUILTINS = (STATUS, PRICING, ALERTS, TICKETS)
LIMIT = {STATUS: 4000}                    # the status card's text sits in an embed; the rest are plain messages
MAX = 2000
VAR = re.compile(r"\{\{|\}\}|\{([a-z_][a-z0-9_]*)\}")
NO_PINGS = discord.AllowedMentions.none()
OLD_KEYS = {PRICING: "hv2:pricing_post", ALERTS: "hv2:alerts_board", TICKETS: "hv2:support_board"}


# ------------------------------------------------------------------ how values are written

def isk(v: float) -> str:
    """25b, 1.5b, 500m: how messages write ISK."""
    for div, unit in ((1e12, "t"), (1e9, "b"), (1e6, "m")):
        if v >= div:
            return f"{v / div:.2f}".rstrip("0").rstrip(".") + unit
    return f"{v:,.0f}"


def pct(v: float) -> str:
    return f"{v * 100:.2f}".rstrip("0").rstrip(".") + "%"


def refusal(e: Exception) -> str:
    """Discord's refusal in words the owner can act on."""
    code, status = getattr(e, "code", 0), getattr(e, "status", 0)
    if code in (50001, 50013) or status == 403:
        return "Discord refused: give the bot's role View Channel, Send Messages and Embed Links in that channel"
    if code == 10003 or status == 404:
        return "Discord can't find that channel: check the channel"
    return f"Discord refused: {e}"[:200]


# ------------------------------------------------------------------ the variables

@dataclass(frozen=True)
class Var:
    group: str
    help: str
    value: Callable[[dict], str]


def _ctx(db: Session) -> dict:
    """Everything the variables read, loaded once per render."""
    from app.services.hauling_v2 import pricing, status_board, triage
    from app.models import Corporation
    home = db.scalar(select(Corporation.name).where(Corporation.is_home.is_(True)))
    return {"s": pricing.load_settings(db), "orders": status_board.orders(db), "db": db,
            "gap": int(triage.GAP.total_seconds() // 60), "home_corp": home or "", "cfg": get_settings()}


def _back_on(c: dict) -> str:
    from datetime import date, datetime, timezone
    back = c["orders"]["back"]
    if not back:
        return "No date yet"
    when = int(datetime.combine(date.fromisoformat(back), datetime.min.time(), tzinfo=timezone.utc).timestamp())
    return f"<t:{when}:D> (<t:{when}:R>)"            # Discord shows it in each reader's own time


def _fountain(c: dict) -> str:
    from app.services.hauling_v2 import status_board
    out = status_board.unreachable(c["db"])
    return "\n".join(f"⛔ **{name}** · {why}" for _i, name, why, _inc in out) if out else "✅ All systems reachable"


def _status(c: dict, part: int) -> str:
    from app.services.hauling_v2 import status_board
    return status_board.HEAD[c["orders"]["state"]][part]


def _message(c: dict) -> str:
    note = c["orders"]["note"]
    return f"> {note}" if note else f"**{_status(c, 1)}**"


def _action(c: dict) -> str:
    from app.services.hauling_v2 import status_board
    if c["orders"]["state"] == status_board.PAUSED:
        return f"**⏸️ Back on:** {_back_on(c)}"
    return "**🚀 Get a quote:** `/freight` · `/freight_bulk`"


def _channel(cid: int | None) -> str:
    return f"<#{cid}>" if cid else "(channel not set)"


def _days(days: float) -> str:
    from app.services.hauling_v2.pricing import days_text
    return days_text(days)


def _quote_channel(c: dict) -> str:
    cid = c["cfg"].discord_quote_channel_id or c["db"].scalar(
        select(DiscordPost.channel_id).where(DiscordPost.slug == "quote_terminal"))
    return _channel(cid)


VARIABLES: dict[str, Var] = {
    # Pricing (Command Center → Setup → Pricing)
    "collateral_free": Var("Pricing", "Collateral with no fee", lambda c: isk(c["s"].collateral_free)),
    "collateral_fee": Var("Pricing", "Fee on collateral above that", lambda c: pct(c["s"].collateral_rate)),
    "courier_max_m3": Var("Pricing", "Most m³ in one courier", lambda c: f"{c['s'].courier_max_m3:,.0f}"),
    "courier_max_collateral": Var("Pricing", "Most collateral in one courier", lambda c: isk(c["s"].courier_max_collateral)),
    "small_max_m3": Var("Pricing", "Small parcel: up to this m³", lambda c: f"{c['s'].small_max_m3:,.0f}"),
    "small_price": Var("Pricing", "Small parcel: the flat price", lambda c: isk(c["s"].small_price)),
    "small_collateral_free": Var("Pricing", "Small parcel: collateral with no fee", lambda c: isk(c["s"].small_collateral_free)),
    "cherry_collateral_free": Var("Pricing", "CDSY hub runs: collateral with no fee", lambda c: isk(c["s"].cherry_collateral_free)),
    "local_rate": Var("Pricing", "Inside the home system: ISK per m³", lambda c: f"{c['s'].local_rate:g}"),
    "bulk_handling": Var("Pricing", "Bulk: handling on top of the loads", lambda c: pct(c["s"].bulk_handling)),
    "bulk_window": Var("Pricing", "Bulk: minutes contracts keep being combined", lambda c: str(c["gap"])),
    "contract_expiration": Var("Pricing", "Contract expiration, as EVE names it", lambda c: _days(c["s"].contract_expiration)),
    "contract_days": Var("Pricing", "Days to complete, a number", lambda c: str(int(round(c["s"].contract_days)))),
    "home": Var("Pricing", "Home system", lambda c: c["s"].home),
    "hubs": Var("Pricing", "Hub systems, in a line", lambda c: ", ".join(c["s"].hubs)),
    "hub_prices": Var("Pricing", "CDSY hub prices, one per line", lambda c: "\n".join(
        f"- **{c['s'].home} ↔ {hub}:** {isk(price)}" for hub, price in c["s"].hub_prices)),
    # Service status (this page → Status)
    "service_status": Var("Status", "🟢 OPEN, 🟡 SLOW or 🔴 PAUSED headline", lambda c: _status(c, 0)),
    "service_message": Var("Status", "Your note as a quote, else the standard line", _message),
    "service_note": Var("Status", "Your note, as typed", lambda c: c["orders"]["note"]),
    "service_action": Var("Status", "Get a quote, or Back on when paused", _action),
    "back_on": Var("Status", "The back-on date, in each reader's time", _back_on),
    "fountain": Var("Status", "Fountain systems that can't be reached", _fountain),
    # Discord
    "corp_name": Var("Discord", "Your corporation's name", lambda c: c["home_corp"]),
    "freight_channel": Var("Discord", "A link to notifications (the alerts buttons)", lambda c: _channel(c["cfg"].discord_freight_channel_id)),
    "quote_channel": Var("Discord", "A link to the quote terminal", _quote_channel),
    "welcome_channel": Var("Discord", "A link to welcome-and-rules", lambda c: _channel(c["cfg"].discord_welcome_channel_id)),
    "announcements_channel": Var("Discord", "A link to announcements", lambda c: _channel(c["cfg"].discord_announcements_channel_id)),
    "status_channel": Var("Discord", "A link to service-status", lambda c: _channel(c["cfg"].discord_status_channel_id)),
    "pricing_channel": Var("Discord", "A link to the pricing channel", lambda c: _channel(c["cfg"].discord_pricing_channel_id)),
    "support_channel": Var("Discord", "A link to the support channel", lambda c: _channel(c["cfg"].discord_support_channel_id)),
    "alerts_role": Var("Discord", "The alerts role, shown as a role (never pings)",
                       lambda c: f"<@&{c['cfg'].discord_alerts_role_id}>" if c["cfg"].discord_alerts_role_id else "(role not set)"),
}


def reference(db: Session) -> list[dict]:
    """Every variable with what it means and what it says right now, for the page's list."""
    c = _ctx(db)
    out = []
    for name, v in VARIABLES.items():
        try:
            now = v.value(c)
        except Exception as e:  # noqa: BLE001 — a missing setting shouldn't take the page down
            now = f"(unavailable: {type(e).__name__})"
        out.append({"name": name, "group": v.group, "help": v.help, "now": now})
    return out


def render(db: Session, body: str, ctx: dict | None = None) -> tuple[str, list[str]]:
    """The text with every {variable} filled in, and the names that aren't variables."""
    c = ctx or _ctx(db)
    unknown: list[str] = []

    def sub(m: re.Match) -> str:
        if m.group(0) == "{{":
            return "{"
        if m.group(0) == "}}":
            return "}"
        v = VARIABLES.get(m.group(1))
        if v is None:
            unknown.append(m.group(1))
            return m.group(0)
        return v.value(c)
    return VAR.sub(sub, body or ""), unknown


def check(db: Session, kind: str, body: str) -> tuple[str, list[str]]:
    """(rendered text, problems) for the editor and before publishing."""
    text, unknown = render(db, body)
    problems = [f"Not a variable: {{{n}}}" for n in dict.fromkeys(unknown)]
    if not text.strip():
        problems.append("Empty: Discord won't post an empty message")
    limit = LIMIT.get(kind, MAX)
    if len(text) > limit:
        problems.append(f"{len(text):,} characters; Discord allows {limit:,}")
    return text, problems


# ------------------------------------------------------------------ the built-ins

# The wording each message starts with (short), and the earlier long wording, kept on every
# message as a template you can load back. Status keeps one wording: it is mostly variables.
STATUS_TEXT = "# {service_status}\n{service_message}\n\n{service_action}\n\n**🧭 Fountain**\n{fountain}"

SHORT = {
    PRICING: """## Pricing
Quotes are live. They depend on the route, the load size, fuel and collateral. Get yours in {quote_channel}.

- Small parcels up to {small_max_m3} m³: {small_price} flat
- Couriers: up to {courier_max_m3} m³ and {courier_max_collateral} collateral
- Collateral is free up to {collateral_free}, then {collateral_fee} on the rest
- Bigger than that is bulk. Contracts you send within {bulk_window} minutes are combined into one job.
- Cherry Defence members get fixed hub prices after `/login`""",
    ALERTS: """**Delivery alerts**
We DM you when your haul is delivered. It's on once you `/login`. Turn it off below or with `/alerts`.""",
    TICKETS: """**Need help?** Press the button for a private thread with Dispatch.""",
    "contract_help": """## Making the contract
**Courier**
```
Type         Courier, Private
To           Conserve Mass
Reward       from your quote card
Collateral   from your quote card
Expiration   {contract_expiration}, {contract_days} days to complete
```
**Bulk**
```
Type         Item Exchange, Private
To           Conserve Mass
Price        0 ISK both ways
```
You pay the quote when we contract the cargo back to you.

No reference code needed: we match contracts to your character, or your approved alt corp. Use the copy buttons on your quote card. A contract that doesn't match its quote may be rejected. We can't pick up or drop in systems under an incursion or a cyno jammer.

**Collateral:** set it to what the cargo is worth. Once we accept, we cover the cargo up to that amount. Cargo with too little collateral moves at your own risk.""",
    "quote_terminal": """## Getting a quote
Replies are private. Only you see them.

**1. Log in once:** `/login`
**2. Courier, up to {courier_max_m3} m³:**
`/freight pickup_system: C-N4OD destination: R3W-XU volume: 250k collateral: 3.5b`
**3. Bigger loads:** `/freight_bulk` with a volume like `1.2m`, or a Janice link
**Alt corp?** Log in with your main, then `/link alt_corporation: Exact Corp Name`. Once approved it gets your rates.

Stuck? Open a ticket in {support_channel}.""",
}
LONG = {
    PRICING: """# :moneybag: PRICING AND HOW IT WORKS
Every quote is priced for **your** route and **your** load at the moment you ask. Run the command and you have the exact number.

## What moves the price
- **Route:** distance, and how many jumps the freighter needs
- **Volume:** bigger loads sit in a higher load class
- **Collateral:** no fee up to **{collateral_free} ISK**. Above that, a small fee on the extra is added and shown on your card.
- **Live conditions:** fuel prices, and systems where no cyno can be lit
- **Corp rates:** Cherry Defence members get hub pricing to/from home and our hubs, applied automatically after `/login`

Small parcels have a simple flat price.

## Couriers: `/freight`
- Up to **{courier_max_m3} m³** and **{courier_max_collateral} ISK** collateral per contract
- The card shows the Reward to be set.

## Bulk: `/freight_bulk`
- For loads over {courier_max_m3} m³, stockpiles and long item lists
- Give a volume, or paste a **Janice** appraisal link for an item list
- Several pickups? Just send the contracts. Everything you send within {bulk_window} minutes is combined into one job automatically on the backend.""",
    ALERTS: """## 🔔 Alerts
**📦 Delivery alerts:** a private message when we deliver your courier or bulk job. On by default once you've used `/login`.
**🚚 Pick-up alerts:** a private message when we pick it up, with a link to follow it on the site. Off unless you switch it on.

Switch them with the buttons below or with `/alerts`.""",
    TICKETS: """## 🆘 SUPPORT
Questions about a load, a quote or a contract? Press **Open a ticket**. You get a private thread that only you and Dispatch can see.
-# One open ticket per pilot. Pressing again takes you back to it.""",
    "contract_help": """## :package: Courier contracts
```
Contract type      Courier
Availability       Private
Courier to         Conserve Mass
Pick up / Ship to  the structures or stations in the system you quoted
Reward             the Reward set on your quote card
Collateral         the Collateral on your quote card
Expiration         1 week
Days to complete   7
```
## :construction_site: Bulk contract (copy this)
```
Contract type      Item Exchange
Availability       Private
Contract to        Conserve Mass
I will pay         0 ISK
I will receive     0 ISK
```
You pay the quoted price when we contract the cargo back to you at the destination.

## :white_check_mark: Good to know
- There is no reference code. Contracts are matched to your character, or to your alt corporation once you've run `/link` and it's approved.
- Use the copy button on each box of the quote card. Don't retype numbers.
- A contract that doesn't match its quote may be rejected. Ask for a fresh quote if your load changed.
- We can't pick up or deliver in a system under incursion or a cyno jammer.

## :shield: Collateral and liability
- Collateral must match the value of the cargo.
- Conserve Mass is responsible for cargo up to the contracted collateral once the contract is accepted.
- Under-collateralized or uninsured cargo moves strictly at the sender's risk.""",
    "quote_terminal": """# :desktop: QUOTE TERMINAL
Type `/` and pick a command from **Conserve Mass Ops**.
-# :lock: Every reply is private. Only you can see your quote.

## :one: `/login` · once
```
/login
```
Press **LOG IN with EVE Online**, pick your character, approve. The button lasts 15 minutes. Your nickname and roles are set for you.

## :two: `/freight` · one courier, up to {courier_max_m3} m³
```
/freight pickup_system: C-N4OD destination: R3W-XU volume: 250k collateral: 3.5b
```
- `pickup_system` and `destination`: start typing and pick the Fountain system from the list
- `volume`: m³, as `250000`, `250,000` or `250k`
- `collateral`: ISK, as `3,500,000,000`, `3500m` or `3.5b`
- `/quote` is the same command under another name

## :three: `/freight_bulk` · big moves
With a Janice appraisal:
```
/freight_bulk pickup_system: L-A5XP destination: C-N4OD volume: https://janice.e-351.com/a/XXXXX
```
Or by volume alone:
```
/freight_bulk pickup_system: L-A5XP destination: C-N4OD volume: 1.2m
```
## :four: `/link` · contracting from an alt corp?
```
/link alt_corporation: Your Alt Corp Name
```
Log in with your main first. Type the corporation's exact name. Once Dispatch approves it, contracts from that corp are accepted at your rates.

## :clipboard: Reading your quote card
- **Courier to, Collateral, Reward** each sit in a box with a copy button. Paste them straight into the contract.
- **Expiration 1 week, Days to complete 7** are the contract settings to use
- A struck-through price with :small_red_triangle_down: means a discount was applied

## :fire_extinguisher: If the bot says no
- *Log in first* → run `/login`
- *This service is for corporation members right now* → you're logged in with an ineligible corporation
- *A courier is at most {courier_max_m3} m³* → use `/freight_bulk`
- *Collateral is at most {courier_max_collateral}* → split the load across contracts
- *No cyno can be lit in …* → that system is jammed right now; pick another or try later
- Anything else → press **Open a ticket** in #🆘┃support""",
}
# Your own wording, lightly trimmed as the default, with it as written (and a shorter take) beside it.
WELCOME = """# :cherries: CONSERVE MASS LOGISTICS
## Cherry Defence Shipyards · Fountain Freight
Jump freight across Fountain under the corporation **Conserve Mass**.

## :rocket: Start in three steps
1. Go to {quote_channel} and run `/login`. Sign in with your EVE character.
2. Run `/freight` (courier) or `/freight_bulk` (big moves) for your price.
3. Create the in-game contract to **Conserve Mass** with the numbers on your quote card.

## :key: What `/login` does
- Opens **EVE Online's own sign-in page** (login.eveonline.com). It asks for **no permissions**.
- We read your character's name, corporation and alliance. Nothing else, and no access is kept.
- Your server nickname becomes your character's name, and your roles are set for you.
- Cherry Defence members get **hub pricing** automatically.
- The rest of the server opens up once you're logged in.
- Wrong character? Run `/login` again. The link lasts for 15 minutes.

## :lock: Your quotes are private
Every reply from the bot is visible only to you. Nobody else in the server sees your route, cargo or collateral.

## :compass: Where things are
- {pricing_channel} · how quotes work and how to write the contract
- {quote_channel} · run your commands here
- {support_channel} [roles req'd] · press **Open a ticket** for a private thread; only you and Dispatch can see it
- {status_channel} [roles req'd] · open or paused, and systems we can't reach right now"""
VERSIONS = {
    "welcome": (("Trimmed (default)", """# :cherries: CONSERVE MASS LOGISTICS
Jump freight across Fountain for Cherry Defence Shipyards, under the corporation **Conserve Mass**.

## :rocket: Getting started
1. In {quote_channel}, run `/login` and sign in with your EVE character.
2. Run `/freight` for a courier or `/freight_bulk` for big moves.
3. Make the in-game contract to **Conserve Mass** with the numbers on your quote card.

## :key: About `/login`
- It uses EVE's own sign-in page (login.eveonline.com) and asks for no permissions.
- We only read your character's name, corporation and alliance. No access is kept.
- It sets your nickname and roles. Cherry Defence members get hub pricing automatically.
- The rest of the server opens once you're logged in. Wrong character? Run it again; the link lasts 15 minutes.

## :lock: Quotes are private
Only you see the bot's replies. Your route, cargo and collateral stay between you and us.

## :compass: Channels
- {pricing_channel} · prices and how to make the contract
- {quote_channel} · run your commands here
- {support_channel} · open a ticket for a private thread with Dispatch (after login)
- {status_channel} · open or paused, and systems we can't reach (after login)"""), ("As written", WELCOME), ("Short", """## Conserve Mass Logistics
Jump freight across Fountain for Cherry Defence Shipyards.

**1.** In {quote_channel}, run `/login` and sign in with EVE.
**2.** Run `/freight` or `/freight_bulk` for a price.
**3.** Contract it to **Conserve Mass** with the numbers on your quote card.

`/login` uses EVE's own sign-in page and asks for no permissions. We only read your character, corp and alliance. It sets your nickname and roles and opens the rest of the server.

Only you see the bot's replies, so your quotes stay private.

Pricing and contracts: {pricing_channel}
Help: {support_channel} · Status: {status_channel}""")),
    "rules": (("Trimmed (default)", """## :scroll: Rules
1. The service is for Cherry Defence members for now.
2. Contract only to **Conserve Mass**. Copy the name from your quote card.
3. Staff never DM you first and never ask for ISK outside a contract. Report anyone who does.
4. Keep {quote_channel} for commands. For questions, open a ticket in {support_channel}.
5. No spam, scams, invites or advertising.
6. Alliance rules and Discord's Terms apply.
-# Our only bot is **Conserve Mass Transit Authority**. The only DM it sends on its own says your haul was delivered (`/alerts` turns it off). It never asks for ISK, logins or links in a DM."""), ("As written", """## :scroll: Rules
1. This service is for Cherry Defence members right now.
2. Contract only to the corporation **Conserve Mass**. Copy the name from your quote card.
3. **Staff never DM you first** and never ask for ISK outside a contract. Report anyone who does.
4. Keep {quote_channel} to commands. Questions go in a ticket: press **Open a ticket** in {support_channel}.
5. No spam, scams, invites or advertising.
6. Alliance rules and Discord's Terms apply here.
-# The only bot here is **Conserve Mass Transit Authority**. It replies to slash commands and never messages you first.""")),
}
SHORT["welcome"], SHORT["rules"] = VERSIONS["welcome"][0][1], VERSIONS["rules"][0][1]
NAMES = {STATUS: "Service status", PRICING: "Pricing and how it works", ALERTS: "Alerts buttons", TICKETS: "Open a ticket"}
# Ready-made drafts of your own text (they post when you press Post): (key, name, the setting
# naming its channel). Welcome comes before Rules, so posted in that order they read top down.
STARTERS = (("contract_help", "How to make a contract", "discord_pricing_channel_id"),
            ("quote_terminal", "Quote terminal", "discord_quote_channel_id"),
            ("welcome", "Welcome", "discord_welcome_channel_id"),
            ("rules", "Rules", "discord_welcome_channel_id"))
STARTERS_KEY = "discord:starters"         # starters already added once, so a deleted one stays deleted


def _templates(post: DiscordPost, key: str) -> list:
    from app.models import DiscordTemplate
    if key in VERSIONS:
        return [DiscordTemplate(post_id=post.id, name=n, body=b) for n, b in VERSIONS[key]]
    out = [DiscordTemplate(post_id=post.id, name="Short (default)", body=SHORT[key])] if key in SHORT else []
    if key in LONG:
        out.append(DiscordTemplate(post_id=post.id, name="Original (long)", body=LONG[key]))
    return out



def default_channel(kind: str) -> int | None:
    s = get_settings()
    return {STATUS: s.discord_status_channel_id, PRICING: s.discord_pricing_channel_id,
            ALERTS: s.discord_freight_channel_id, TICKETS: s.discord_support_channel_id}.get(kind)


def channel_of(p: DiscordPost) -> int | None:
    return p.channel_id or default_channel(p.kind)


def ensure(db: Session) -> list[DiscordPost]:
    """The built-ins exist (once), carrying over the message each one already had in Discord
    so nothing is posted twice; plus the starter drafts, each added once, ever. New ones come
    with their saved templates. Returns every post, in page order."""
    have = {p.kind for p in db.scalars(select(DiscordPost).where(DiscordPost.kind.in_(BUILTINS)))}
    made: list[tuple[DiscordPost, str]] = []
    for i, kind in enumerate(BUILTINS):
        if kind in have:
            continue
        body = STATUS_TEXT if kind == STATUS else SHORT[kind]
        old = dict(jump._get_json(db, OLD_KEYS[kind], {}) or {}) if kind in OLD_KEYS else {}
        p = DiscordPost(kind=kind, name=NAMES[kind], body=body, live_body=body, message_id=old.get("message_id"),
                        posted_channel_id=default_channel(kind) if old.get("message_id") else None, position=i)
        db.add(p)
        made.append((p, kind))
    given = list(jump._get_json(db, STARTERS_KEY, []) or [])
    for j, (key, name, channel_from) in enumerate(STARTERS):
        if key in given:
            continue
        if not db.scalar(select(DiscordPost.id).where(DiscordPost.slug == key)):
            p = DiscordPost(kind=CUSTOM, slug=key, name=name, body=SHORT[key], position=10 + j,
                            channel_id=getattr(get_settings(), channel_from, None))
            db.add(p)
            made.append((p, key))
        given.append(key)
        jump._set_json(db, STARTERS_KEY, given)
    if made:
        db.flush()
        for p, key in made:
            db.add_all(_templates(p, key))
        db.flush()
    return list(db.scalars(select(DiscordPost).order_by(DiscordPost.position, DiscordPost.id)))



def builtin(db: Session, kind: str) -> DiscordPost:
    ensure(db)
    return db.scalar(select(DiscordPost).where(DiscordPost.kind == kind))


def status_text(db: Session) -> str:
    """The status card's words, from its published template."""
    p = builtin(db, STATUS)
    return render(db, p.live_body or p.body)[0]


# ------------------------------------------------------------------ Discord

def _view(kind: str):
    from app import discord_bot
    return {ALERTS: discord_bot.AlertsView, TICKETS: discord_bot.TicketOpenView}.get(kind, lambda: None)()


VIEW_REV = {ALERTS: "2"}       # raise when a message's buttons change: its next refresh edits it to show them


def _digest(kind: str, channel: int | None, text: str) -> str:
    rev = f"|buttons{VIEW_REV[kind]}" if kind in VIEW_REV else ""
    return hashlib.sha1(f"{kind}|{channel}|{text}{rev}".encode()).hexdigest()[:16]


async def _send(bot, channel: int, kind: str, text: str):
    view = _view(kind)
    kw = {"content": text, "allowed_mentions": NO_PINGS}
    if view is not None:
        kw["view"] = view
    return await bot.get_partial_messageable(channel).send(**kw)


async def _edit(bot, channel: int, mid: int, kind: str, text: str) -> None:
    view = _view(kind)
    kw = {"content": text, "embeds": [], "allowed_mentions": NO_PINGS}   # older posts were embeds: drop them
    if view is not None:
        kw["view"] = view
    await bot.get_partial_messageable(channel).get_partial_message(mid).edit(**kw)


async def _delete(bot, channel: int, mid: int) -> None:
    try:
        await bot.http.delete_message(channel, mid)
    except discord.NotFound:
        pass


async def publish(post_id: int, mode: str = "update", bot=None) -> str:
    """Put a message in Discord: "update" edits it where it is (posting it if it isn't there),
    "new" removes the old one and posts again at the bottom of the channel, "remove" takes it
    down. Returns what happened, in words."""
    if bot is None:
        from app.discord_bot import bot
    if not bot.is_ready():
        return "The bot isn't connected to Discord"
    with session_scope() as db:
        p = db.get(DiscordPost, post_id)
        if p is None:
            return "No such message"
        kind, channel, mid = p.kind, channel_of(p), p.message_id
        old_channel = p.posted_channel_id or channel
        text, _bad = render(db, p.live_body or "")
    if kind == STATUS:
        from app.services.hauling_v2 import status_board
        if mode in ("new", "remove") and mid:
            if channel:
                await _delete(bot, old_channel, mid)
            with session_scope() as db:
                status_board.forget_message(db)
                db.get(DiscordPost, post_id).message_id = None
                db.commit()
        if mode == "remove":
            return "Removed from Discord"
        done = await status_board.sync(bot, force=True)
        return "Posted" if "posted" in done else "Updated" if "edited" in done else "Up to date"
    if not channel:
        return "No channel chosen"
    result, error = "", None
    try:
        if mid and (mode in ("new", "remove") or old_channel != channel):   # moved channel: take the old one down
            await _delete(bot, old_channel, mid)
            mid = None
        if mode == "remove":
            result = "Removed from Discord"
        elif mid:
            try:
                await _edit(bot, channel, mid, kind, text)
                result = "Updated in Discord"
            except discord.NotFound:                           # deleted by hand, or the channel changed
                mid = None
        if mode != "remove" and not mid:
            mid = (await _send(bot, channel, kind, text)).id
            result = "Posted"
    except discord.HTTPException as e:
        log.warning("Discord message %s not posted: %s", post_id, e)
        result, error = refusal(e), refusal(e)
    with session_scope() as db:
        p = db.get(DiscordPost, post_id)
        p.error = error
        if error is None:
            p.message_id = mid
            p.posted_channel_id = channel if mid else None
            p.posted_hash = _digest(kind, channel, text) if mid else None
            p.posted_at = utcnow() if mid else None
        db.commit()
    return result


async def refresh(bot=None) -> dict[str, str]:
    """Keep every published message in line with its variables, and post a built-in whose
    channel is set but that isn't in Discord yet. Your own messages are only ever posted on
    demand. {name: what happened} for anything that was done."""
    if bot is None:
        from app.discord_bot import bot
    if not bot.is_ready():
        return {}
    with session_scope() as db:
        posts = ensure(db)
        db.commit()
        todo = []
        ctx = _ctx(db)
        for p in posts:
            if p.kind == STATUS or p.live_body is None:
                continue
            channel = channel_of(p)
            if not channel:
                continue
            if p.message_id is None and p.kind == CUSTOM:
                continue
            text, _bad = render(db, p.live_body, ctx)
            if p.message_id is None or p.error or _digest(p.kind, channel, text) != p.posted_hash:
                todo.append((p.id, p.name))
    out = {}
    for pid, name in todo:
        out[name] = await publish(pid, "update", bot)
    return out


# ------------------------------------------------------------------ the server's channels and roles

_server: dict = {"at": 0.0, "channels": [], "roles": {}}


async def server(bot=None) -> dict:
    """{"channels": [{"id", "name", "category"}] (text and announcement channels, in Discord's
    order), "roles": {id: name}} from the bot's server; kept for 5 minutes. Empty when the
    bot isn't connected or DISCORD_GUILD_ID isn't set."""
    import time
    guild = get_settings().discord_guild_id
    if bot is None:
        from app.discord_bot import bot
    if not guild or not bot.is_ready():
        return {"channels": [], "roles": {}}
    if time.monotonic() - _server["at"] < 300 and _server["channels"]:
        return _server
    g = _guild(bot, guild)
    if g is not None:                                  # the gateway's copy: no request at all
        rows = []
        for c in g.channels:
            if isinstance(c, discord.TextChannel):    # text and announcement channels
                cat = c.category
                rows.append(((cat.position if cat else -1), c.position, {"id": c.id, "name": c.name, "category": cat.name if cat else ""}))
        _server.update(at=time.monotonic(), channels=[r[2] for r in sorted(rows, key=lambda r: (r[0], r[1]))],
                       roles={r.id: r.name for r in g.roles})
        return _server
    try:
        raw = await bot.http.get_all_guild_channels(guild)
        roles = await bot.http.get_roles(guild)
    except discord.HTTPException as e:
        log.info("Couldn't list the server's channels: %s", e)
        return {"channels": [], "roles": {}}
    cats = {int(c["id"]): (c.get("position", 0), c["name"]) for c in raw if c.get("type") == 4}
    rows = []
    for c in raw:
        if c.get("type") not in (0, 5):                     # text and announcement channels
            continue
        cat = cats.get(int(c.get("parent_id") or 0), (-1, ""))
        rows.append((cat[0], c.get("position", 0), {"id": int(c["id"]), "name": c["name"], "category": cat[1]}))
    _server.update(at=time.monotonic(), channels=[r[2] for r in sorted(rows, key=lambda r: (r[0], r[1]))],
                   roles={int(r["id"]): r["name"] for r in roles})
    return _server


def state_of(p: DiscordPost) -> tuple[str, str]:
    """(label, tone) for the list: Live, Unpublished changes, Draft, No channel, or the error."""
    if p.error:
        return "Error", "bad"
    if not channel_of(p):
        return "No channel", "warn"
    if p.kind == STATUS:
        return ("Live", "ok") if p.message_id and p.body == p.live_body else (
            ("Unpublished changes", "warn") if p.message_id else ("Waiting", "dim"))
    if p.message_id:
        return ("Live", "ok") if p.body == p.live_body else ("Unpublished changes", "warn")
    return ("Draft", "dim") if p.kind == CUSTOM else ("Waiting for the bot", "dim")


# ------------------------------------------------------------------ can the bot post there?

PERM = {"View Channel": 1 << 10, "Send Messages": 1 << 11, "Embed Links": 1 << 14,
        "Create Private Threads": 1 << 36, "Send Messages in Threads": 1 << 38, "Manage Threads": 1 << 34}
ADMIN = 1 << 3
BASE_NEEDS = ("View Channel", "Send Messages")
NEEDS = {STATUS: BASE_NEEDS + ("Embed Links",),
         TICKETS: BASE_NEEDS + ("Create Private Threads", "Send Messages in Threads", "Manage Threads")}
_checks: dict[int, tuple[float, dict]] = {}


def needs_for(posts: list[DiscordPost], channel: int) -> tuple[str, ...]:
    """What the bot must be allowed in this channel, for every message that posts there."""
    out: list[str] = []
    for p in posts:
        if channel_of(p) == channel:
            out += [n for n in NEEDS.get(p.kind, BASE_NEEDS) if n not in out]
    return tuple(out) or BASE_NEEDS


def effective(base_roles: dict[int, int], guild: int, my_roles: list[int], me: int, overwrites: list[dict]) -> int:
    """The bot's permissions in a channel, the way Discord works them out: @everyone and its
    roles, then the channel's overrides for @everyone, its roles, and itself."""
    perms = base_roles.get(guild, 0)
    for r in my_roles:
        perms |= base_roles.get(r, 0)
    if perms & ADMIN:
        return -1
    ow = {int(o["id"]): (int(o.get("allow", 0)), int(o.get("deny", 0)), int(o.get("type", 0))) for o in overwrites}
    if guild in ow:
        perms = (perms & ~ow[guild][1]) | ow[guild][0]
    allow = deny = 0
    for r in my_roles:
        if r in ow:
            allow |= ow[r][0]
            deny |= ow[r][1]
    perms = (perms & ~deny) | allow
    if me in ow:
        perms = (perms & ~ow[me][1]) | ow[me][0]
    return perms


def _guild(bot, guild):
    """The server as the bot's gateway connection holds it (None before it's ready, or on an
    old connection without the guilds intent): reading it costs no request."""
    try:
        g = bot.get_guild(int(guild))
    except Exception:  # noqa: BLE001 — a stand-in bot in tests, or no connection
        return None
    return g if g is not None and getattr(g, "me", None) is not None else None


def _cached_check(g, channel: int, needs: tuple[str, ...]) -> dict:
    ch = g.get_channel(channel)
    if ch is None:
        return {"state": "bad", "text": "No such channel, or the bot can't see it: pick it again or give its role View Channel",
                "name": None, "needs": needs}
    have = ch.permissions_for(g.me).value
    missing = [n for n in needs if not have & ADMIN and not have & PERM[n]]
    return {"state": "bad" if missing else "ok", "name": ch.name, "needs": needs,
            "text": ("Missing: " + ", ".join(missing)) if missing else "The bot can post here"}


async def channel_checks(channels: dict[int, tuple[str, ...]], bot=None) -> dict[int, dict]:
    """channel_check for several channels at once: from memory when the bot holds the server,
    otherwise the requests go out side by side instead of one after another."""
    ids = list(channels)
    got = await asyncio.gather(*(channel_check(cid, channels[cid], bot=bot) for cid in ids))
    return dict(zip(ids, got))


async def channel_check(channel: int, needs: tuple[str, ...] = BASE_NEEDS, bot=None) -> dict:
    """{"state": ok | bad | unknown, "text", "name"}: can the bot post in this channel? Kept
    two minutes. Unknown when the bot is offline or no server is set."""
    import time
    hit = _checks.get(channel)
    if hit and time.monotonic() - hit[0] < 120 and hit[1].get("needs") == needs:
        return hit[1]
    guild = get_settings().discord_guild_id
    if bot is None:
        from app.discord_bot import bot
    if not guild or not bot.is_ready() or not getattr(bot, "user", None):
        return {"state": "unknown", "text": "Can't check: the bot isn't connected", "name": None, "needs": needs}
    g = _guild(bot, guild)
    if g is not None:
        out = _cached_check(g, channel, needs)
        _checks[channel] = (time.monotonic(), out)
        return out
    try:
        ch = await bot.http.get_channel(channel)
        me = int(bot.user.id)
        member = await bot.http.get_member(guild, me)
        roles = {int(r["id"]): int(r.get("permissions", 0)) for r in await bot.http.get_roles(guild)}
    except discord.NotFound:
        out = {"state": "bad", "text": "No such channel: pick it again", "name": None, "needs": needs}
    except discord.Forbidden:
        out = {"state": "bad", "text": "The bot can't see this channel: give its role View Channel", "name": None, "needs": needs}
    except discord.HTTPException as e:
        return {"state": "unknown", "text": f"Can't check: {e}"[:120], "name": None, "needs": needs}
    else:
        if int(ch.get("guild_id") or guild) != int(guild):
            out = {"state": "bad", "text": "That channel is in another server", "name": ch.get("name"), "needs": needs}
        else:
            have = effective(roles, int(guild), [int(r) for r in member.get("roles") or []], me,
                             ch.get("permission_overwrites") or [])
            missing = [n for n in needs if have != -1 and not have & PERM[n]]
            out = {"state": "bad" if missing else "ok", "name": ch.get("name"), "needs": needs,
                   "text": ("Missing: " + ", ".join(missing)) if missing else "The bot can post here"}
    _checks[channel] = (time.monotonic(), out)
    return out
