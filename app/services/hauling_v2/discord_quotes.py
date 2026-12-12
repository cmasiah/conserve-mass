"""Hauling v2 quotes for Discord: who may ask, what they get, and what the reply says.

/freight and /freight_bulk call `answer`, which runs the same engine as the Command
Center, so the site and Discord never disagree. Nothing here talks to Discord itself.

Who gets a quote:
- a blocked person (their Discord account, or the customer they are linked to) gets their
  custom message instead, whoever they are
- the owner, always
- otherwise only when quotes are open to others (DISCORD_FREIGHT_PUBLIC) and the account
  has linked an EVE character that is in an alliance the service is for
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Customer, EntityName, HaulDiscordUser
from app.services.hauling_v2 import customers, janice, pricing, quoting, snapshots
from app.services.hauling_v2.planner import PlanError

BLOCKED, UNLINKED, OUTSIDE, CLOSED, ERROR, REFUSED, QUOTE, JAMMED = ("blocked", "unlinked", "outside", "closed", "error",
                                                                     "refused", "quote", "jammed")
NEED_JANICE = "Paste a Janice appraisal link (janice.e-351.com) instead, or give the volume in m³."
COURIER_TO = "Conserve Mass"


@dataclass
class Answer:
    outcome: str
    text: str = ""                              # what to say when there is no quote
    label: str = ""                             # "LJ-TZW → C-N4OD · 250,000 m³"
    quote: pricing.Quote | None = None
    lines: list[tuple[str, str]] = field(default_factory=list)      # the public reply, label and value
    private: list[tuple[str, str]] = field(default_factory=list)    # for the owner's eyes only
    kind: str = "courier"
    route: pricing.Route | None = None
    m3: float = 0.0
    collateral: float = 0.0

    @property
    def public(self) -> bool:
        return self.outcome == QUOTE


def _corp_name(db: Session, corp_id: int | None) -> str | None:
    if not corp_id:
        return None
    name = db.scalar(select(Customer.corporation_name).where(Customer.corporation_id == corp_id,
                                                             Customer.corporation_name.is_not(None)))
    if name:
        return name
    row = db.get(EntityName, corp_id)
    return row.name if row is not None else None


def standing(db: Session, user: HaulDiscordUser | None) -> tuple[str, float]:
    """(price tier, discount) for a linked Discord account: its customer group's, else by its corp."""
    if user is None or not user.character_id:
        return pricing.TIER_INITIATIVE, 0.0
    group = customers.group_of(db, "character", user.character_id, user.corporation_id)
    if group is not None and group.tier:
        tier = group.tier
    elif customers.is_cherry(db, user.corporation_id, _corp_name(db, user.corporation_id)) \
            or (group is not None and customers._group_is_cherry(db, group)):
        tier = pricing.TIER_CHERRY
    else:
        tier = pricing.TIER_INITIATIVE
    return tier, float(group.discount or 0.0) if group is not None else 0.0


def tally_items(db: Session, text: str) -> dict:
    """{"m3", "value", "lines"} for a Janice link or code. Pasted item lines are not taken:
    a bulk list has to be a Janice appraisal, so its volume and value come from one place."""
    from app.services import prices
    code = janice.code_of(text)
    if not code:
        raise janice.JaniceError("that isn't a Janice link")
    return janice.tally(code, key=prices.janice_key(db))


def jammed_end(db: Session, *names: str) -> tuple[str, str] | None:
    """(system, why) for the first of these systems that no cyno can be lit in (an incursion
    or a cyno jammer), else None. Nothing can be collected or delivered there."""
    from app.services import jump
    bad = jump.jammed(db)
    for name in names:
        ms = jump.find_system(db, name or "")
        if ms is not None and ms.system_id in bad:
            return ms.name, bad[ms.system_id]
    return None


def may_ask(db: Session, discord_user_id: int, *, is_owner: bool, public: bool, link_ready: bool) -> Answer | None:
    """None when this person may be quoted; otherwise what to tell them instead."""
    block = customers.quote_block(db, discord_user_id=discord_user_id)
    if block:
        return Answer(BLOCKED, block)
    if is_owner:
        return None
    if not public:
        return Answer(CLOSED, customers.reply(db, "closed"))
    from app.services.hauling_v2 import status_board
    away = status_board.paused_reply(db)
    if away:                                            # orders paused on Setup (e.g. on holiday)
        return Answer(CLOSED, away)
    user = db.get(HaulDiscordUser, discord_user_id)
    if user is None or not user.character_id:
        from app.services.hauling_v2 import linking
        if not link_ready and linking.paused():
            return Answer(CLOSED, customers.reply(db, "paused"))
        return Answer(UNLINKED, customers.reply(db, "unlinked") if link_ready
                      else "Quotes are for linked members, and linking isn't set up yet.")
    ours = customers.our_alliances(db)
    group = customers.group_of(db, "character", user.character_id, user.corporation_id)
    trusted = bool(group is not None and group.trusted)
    if customers.corps_only(db) and not trusted and standing(db, user)[0] != pricing.TIER_CHERRY:
        return Answer(OUTSIDE, customers.reply(db, "corps"))
    if ours and user.alliance_id not in ours and not trusted:
        return Answer(OUTSIDE, customers.reply(db, "outside"))
    return None


def answer(db: Session, *, discord_user_id: int, discord_name: str = "", is_owner: bool = False, public: bool = False,
           link_ready: bool = False, kind: str = "courier", pickup: str = "", destination: str = "",
           volume: str = "", collateral: str | None = None, record: bool = True, items: str = "") -> Answer:
    """The reply to /freight (kind 'courier') or /freight_bulk (kind 'bulk')."""
    no = may_ask(db, discord_user_id, is_owner=is_owner, public=public, link_ready=link_ready)
    if no is not None:
        return no
    s = pricing.load_settings(db)
    tallied = None
    if kind == "bulk" and (items or janice.code_of(volume)):
        try:
            tallied = tally_items(db, items or volume)
        except janice.JaniceError as e:
            return Answer(ERROR, f"I couldn't use that: {e}. {NEED_JANICE}")
        volume = f"{tallied['m3']:.2f}"
    m3 = pricing.parse_amount(volume)
    if m3 is None or m3 <= 0:
        return Answer(ERROR, "Volume must be a number of m³, like 340,000 or 340k." if kind != "bulk"
                      else "Give the volume in m³ (340,000 · 340k · 1.2m), or a Janice link.")
    value = 0.0
    if kind == "courier":
        value = pricing.parse_amount(collateral)
        if value is None:
            return Answer(ERROR, "Collateral must be an ISK amount, like 1.5b or 250m.")
    stuck = jammed_end(db, pickup, destination)
    if stuck is not None:
        return Answer(JAMMED, customers.reply(db, "jammed").replace("{system}", stuck[0]).replace("{why}", stuck[1]))
    tier, discount = standing(db, db.get(HaulDiscordUser, discord_user_id))
    try:
        if kind == "bulk":
            quote, _plan = quoting.bulk(db, [(pickup, m3)], destination, discount=discount, tier=tier, s=s)
        else:
            quote, _plan = quoting.courier(db, pickup, destination, m3, collateral=value, tier=tier, discount=discount, s=s)
    except PlanError as e:
        return Answer(ERROR, str(e))
    route = pricing.route_between(db, pickup, destination, s)
    label = f"{route.frm} → {route.to} · {m3:,.0f} m³"
    note = ""
    raised = None if is_owner else customers.quote_markup(db, discord_user_id)
    if raised and not quote.refusal:
        # Quoted as usual, at a quietly higher price (see customers.markup_for): nothing in the reply says so.
        extra = customers.markup_for(*raised, discord_user_id, route.frm, route.to)
        quote.price = round(quote.price * (1 + extra))
        quote.list_price = round(quote.list_price * (1 + extra)) if quote.list_price else quote.list_price
        note = f" · randomized +{extra * 100:.0f}%"                 # for the owner's record only, never in the reply
    if quote.refusal:
        return Answer(REFUSED, pricing.refusal_text(quote.refusal, s), label, quote)
    lines = [("Route", f"{route.frm} → {route.to}"), ("Volume", f"{m3:,.0f} m³")]
    if quote.cherry_rate:
        lines.append(("Rate", "🍒 Cherry flat rate"))
    if kind == "courier":
        lines += [("Collateral", f"{value:,.0f} ISK"), ("Reward", f"{quote.total:,.0f} ISK")]
        if quote.collateral_fee:
            lines.append(("Includes collateral fee", f"{quote.collateral_fee:,.0f} ISK ({quote.collateral_note})"))
        elif quote.collateral_note:
            lines.append(("Collateral fee", f"0 ISK ({quote.collateral_note})"))
        if quote.collateral_steps:
            lines.append(("Collateral fee worked out", quote.collateral_md()))
        lines.append(("Contract", f"Courier to {COURIER_TO}, reward and collateral as above"))
    else:
        if tallied:
            lines.append(("Items", f"{tallied['lines']:,} lines · {tallied['value']:,.0f} ISK Jita sell"
                          + (f" · {tallied['unknown']} not recognised" if tallied.get("unknown") else "")))
        lines += [("Price", f"{quote.price:,.0f} ISK"),
                  ("Contract", f"Item exchange to {COURIER_TO} at 0 ISK; the price is paid on the return contract")]
    private = [("Rule", quote.rule.replace("_", " ")), ("Competitor", f"{quote.competitor:,.0f} ({quote.competitor_source})"),
               ("Rate card", f"{quote.rate_card:,.0f}"), ("Fuel", f"{quote.fuel:,.0f}"), ("Floor", f"{quote.floor:,.0f}"),
               ("Profit", f"{quote.profit:,.0f}"), ("Tier", tier + (f" · −{discount * 100:g}%" if discount else ""))]
    if record:
        asker = db.get(HaulDiscordUser, discord_user_id)
        snapshots.record(db, quote, label=f"{label} · Discord {discord_name or discord_user_id}{note}"[:160], source="quote",
                         who={"discord_user_id": discord_user_id, "character_id": asker.character_id if asker else None,
                              "pickup": route.frm, "dest": route.to, "m3": m3, "collateral": value})
    return Answer(QUOTE, "", label, quote, lines, private, kind=kind, route=route, m3=m3, collateral=value)
