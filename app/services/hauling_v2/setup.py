"""Hauling v2 Setup: reading and saving what the owner can change, in the words the forms
use. Customers and groups, pricing values, competitor quotes and the map lists."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (Customer, HaulCompetitorQuote, HaulCustomerGroup, HaulDiscordUser, HaulGroupMember,
                        MapSystem)
from app.services import jump
from app.services.hauling_v2 import customers, pricing
from app.services.hauling_v2.planner import KICKOUT_KEY, TETHER_KEY, marked_systems

TIERS = (("", "Auto"), (pricing.TIER_INITIATIVE, "Initiative"), (pricing.TIER_CHERRY, "Cherry"),
         (pricing.TIER_OUTSIDE, "Outside"))

# (field, label, how it is typed). pct = a percentage, isk/m3 = an amount (30m, 340k), num = a plain number.
PRICING_MAIN = (("undercut", "Undercut %", "pct"), ("min_profit", "Minimum profit", "isk"),
                ("bulk_handling", "Bulk handling %", "pct"), ("collateral_free", "Collateral free up to", "isk"),
                ("collateral_rate", "Collateral fee %", "pct"), ("courier_max_m3", "Courier max m³", "m3"),
                ("small_max_m3", "Small courier under m³", "m3"), ("small_price", "Small courier price", "isk"),
                ("small_collateral_free", "Small courier collateral free up to", "isk"), ("local_rate", "Home system ISK/m³", "num"),
                ("courier_max_collateral", "Courier max collateral", "isk"), ("exposure_cap", "Collateral held cap", "isk"),
                ("upfront_tolerance", "Up-front tolerance %", "pct"), ("home", "Home", "text"))
PRICING_MORE = (("card_rate_near", "Rate card ISK/m³ near", "num"), ("card_rate_far", "Rate card ISK/m³ far", "num"),
                ("card_min_near", "Rate card minimum near", "isk"), ("card_min_far", "Rate card minimum far", "isk"),
                ("card_split_ly", "Rate card split LY", "num"), ("comp_hub", "Competitor hub", "text"),
                ("comp_base", "Competitor base", "isk"), ("comp_per_ly", "Competitor per LY", "isk"),
                ("comp_jump_ly", "Competitor jump LY", "num"), ("comp_second_jump", "Competitor second jump", "isk"),
                ("comp_off_base", "Competitor off-hub base", "isk"), ("comp_off_per_ly", "Competitor off-hub per LY", "isk"))


def _show(value, how: str) -> str:
    if how == "pct":
        return f"{value * 100:g}"
    if how in ("isk", "m3"):
        for div, suffix in ((1e9, "b"), (1e6, "m"), (1e3, "k")):
            if value >= div and (value / div * 100) % 1 == 0:
                return f"{value / div:g}{suffix}"
        return f"{value:g}"
    return f"{value:g}" if isinstance(value, float) else str(value)


def pricing_form(s: pricing.Settings) -> dict:
    """The pricing values as the form shows them."""
    field = lambda spec: [{"name": n, "label": label, "value": _show(getattr(s, n), how)} for n, label, how in spec]  # noqa: E731
    return {"main": field(PRICING_MAIN), "more": field(PRICING_MORE),
            "load_steps": ", ".join(f"{v * 100:g}" for v in s.load_steps[1:]), "hubs": ", ".join(s.hubs),
            "hub_prices": "\n".join(f"{n} {_show(p, 'isk')}" for n, p in s.hub_prices)}


def apply_pricing(db: Session, s: pricing.Settings, form) -> tuple[pricing.Settings, list[str]]:
    """The form's values over `s`. Anything unreadable is left as it was and named."""
    changes, bad = {}, []
    for name, label, how in PRICING_MAIN + PRICING_MORE:
        raw = str(form.get(name, "")).strip()
        if not raw:
            continue
        if how == "text":
            ms = jump.find_system(db, raw)
            if ms is None:
                bad.append(label)
            else:
                changes[name] = ms.name
            continue
        value = pricing.parse_amount(raw.rstrip("%"))
        if value is None:
            bad.append(label)
        else:
            changes[name] = value / 100 if how == "pct" else value
    steps = [pricing.parse_amount(v.strip().rstrip("%")) for v in str(form.get("load_steps", "")).split(",") if v.strip()]
    if steps:
        if len(steps) == len(s.load_steps) - 1 and None not in steps:
            changes["load_steps"] = (0.0,) + tuple(v / 100 for v in steps)
        else:
            bad.append("Load steps")
    hubs = [h.strip() for h in str(form.get("hubs", "")).split(",") if h.strip()]
    if hubs:
        found = [jump.find_system(db, h) for h in hubs]
        if None in found:
            bad.append("Hubs")
        else:
            changes["hubs"] = tuple(dict.fromkeys(m.name for m in found))
    if "hub_prices" in form:
        prices, ok = [], True
        for line in str(form.get("hub_prices", "")).splitlines():
            parts = line.split()
            if not parts:
                continue
            ms = jump.find_system(db, " ".join(parts[:-1])) if len(parts) > 1 else None
            price = pricing.parse_amount(parts[-1])
            if ms is None or price is None:
                ok = False
            else:
                prices.append((ms.name, price))
        if ok:
            changes["hub_prices"] = tuple(prices)
        else:
            bad.append("Hub prices")
    return replace(s, **changes), bad


# ------------------------------------------------------------------ customers

def resolve_name(db: Session, text: str) -> tuple[str, int, str] | None:
    """A sender the app has seen, by name: ('character' | 'corporation', id, name)."""
    name = " ".join((text or "").split())
    if not name:
        return None
    c = db.scalar(select(Customer).where(func.lower(Customer.name) == name.lower()))
    if c is not None:
        return "character", c.character_id, c.name
    c = db.scalar(select(Customer).where(func.lower(Customer.corporation_name) == name.lower(),
                                         Customer.corporation_id.is_not(None)))
    if c is not None:
        return "corporation", c.corporation_id, c.corporation_name
    return None


def known_names(db: Session) -> list[str]:
    """Every sender name the Link to box can find, characters and corporations."""
    names: set[str] = set()
    for name, corp in db.execute(select(Customer.name, Customer.corporation_name)):
        names |= {n for n in (name, corp) if n}
    return sorted(names, key=str.casefold)


def groups(db: Session) -> list[HaulCustomerGroup]:
    found = list(db.scalars(select(HaulCustomerGroup)))
    return sorted(found, key=lambda g: g.display_name.casefold())


def save_group(db: Session, group: HaulCustomerGroup, form) -> None:
    group.name = " ".join(str(form.get("name", "")).split())[:96] or None
    tier = str(form.get("tier", ""))
    group.tier = tier if tier in dict(TIERS) and tier else None
    group.trusted = bool(form.get("trusted"))
    group.upfront_tolerant = bool(form.get("upfront_tolerant"))
    discount = pricing.parse_amount(str(form.get("discount", "")).rstrip("%"))
    group.discount = min(0.9, max(0.0, (discount or 0.0) / 100))
    customers.set_group_block(db, group, bool(form.get("quotes_blocked")), str(form.get("block_message", "")))


def discord_users(db: Session) -> list[HaulDiscordUser]:
    return list(db.scalars(select(HaulDiscordUser).order_by(HaulDiscordUser.discord_name, HaulDiscordUser.discord_user_id)))


def member_group(db: Session, kind: str, entity_id: int) -> HaulCustomerGroup | None:
    row = db.scalar(select(HaulGroupMember).where(HaulGroupMember.kind == kind, HaulGroupMember.entity_id == entity_id))
    return row.group if row is not None else None


# ------------------------------------------------------------------ competitor quotes, map lists

def competitor_quotes(db: Session) -> list[HaulCompetitorQuote]:
    return list(db.scalars(select(HaulCompetitorQuote).order_by(HaulCompetitorQuote.from_system,
                                                                HaulCompetitorQuote.to_system, HaulCompetitorQuote.id)))


def day(text: str) -> datetime | None:
    try:
        return datetime.strptime(text.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


SYSTEM_LISTS = {"tether": TETHER_KEY, "kickout": KICKOUT_KEY}        # 'jammed' is kept by the jump planner


def system_rows(db: Session, key: str) -> list[tuple[str, int]]:
    ids = marked_systems(db, key)
    found = db.scalars(select(MapSystem).where(MapSystem.system_id.in_(ids))) if ids else []
    return sorted((m.name, m.system_id) for m in found)


def mark_system(db: Session, which: str, *, name: str = "", system_id: int | None = None, on: bool = True) -> str | None:
    """Put a system on a map list (tether, kickout, jammed) or take it off. Returns its
    name, or None when it is not on the map or the list is unknown."""
    ms = db.get(MapSystem, system_id) if system_id else jump.find_system(db, name.strip()) if name.strip() else None
    if ms is None or which not in (*SYSTEM_LISTS, "jammed"):
        return None
    if which == "jammed":
        jump.set_jammed(db, ms.system_id, "" if on else None)
    else:
        ids = marked_systems(db, SYSTEM_LISTS[which])
        ids = ids | {ms.system_id} if on else ids - {ms.system_id}
        jump._set_json(db, SYSTEM_LISTS[which], sorted(ids))
        jump._GRAPHS.clear()
    return ms.name


def lists(db: Session) -> dict:
    jam = jump.jammed(db)
    inc = jump.incursions(db)
    names = {m.system_id: m.name for m in db.scalars(select(MapSystem).where(MapSystem.system_id.in_(list(jam))))} if jam else {}
    return {"systems": (("tether", "Tether systems", system_rows(db, TETHER_KEY)),
                        ("kickout", "Kick-out station systems", system_rows(db, KICKOUT_KEY)),
                        ("jammed", "Jammed systems", sorted((names.get(sid, str(sid)), sid) for sid in jam if sid not in inc))),
            "incursions": sorted(names.get(sid, str(sid)) for sid in inc),
            "alliances": ", ".join(str(a) for a in sorted(customers._json(db, customers.ALLIANCES_KEY, []) or [])),
            "serving": sorted(customers.our_alliances(db)),
            "cherry": ", ".join(customers._json(db, customers.CHERRY_KEY, None) or customers.DEFAULT_CHERRY),
            "block_message": customers.default_block_message(db),
            "replies": [(k, label, customers.reply(db, k), customers.DEFAULT_REPLIES[k]) for k, label in customers.REPLY_LABELS]}


def save_served(db: Session, form) -> None:
    ids = [int(a) for a in str(form.get("alliances", "")).replace(",", " ").split() if a.isdigit()]
    jump._set_json(db, customers.ALLIANCES_KEY, ids)
    cherry = [c.strip() for c in str(form.get("cherry", "")).split(",") if c.strip()]
    jump._set_json(db, customers.CHERRY_KEY, cherry or customers.DEFAULT_CHERRY)


def save_replies(db: Session, form) -> None:
    """What the bot says instead of a quote. A blank field goes back to the built-in wording."""
    saved = {k: str(form.get(k, "")).strip()[:300] for k, _label in customers.REPLY_LABELS}
    jump._set_json(db, customers.REPLIES_KEY, {k: v for k, v in saved.items() if v and v != customers.DEFAULT_REPLIES[k]})
    jump._set_json(db, customers.BLOCK_MESSAGE_KEY, str(form.get("block_message", "")).strip()[:300])
