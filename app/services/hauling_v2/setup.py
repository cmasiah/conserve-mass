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

TIERS = (("", "Auto"), (pricing.TIER_INITIATIVE, "Initiative"), (pricing.TIER_CHERRY, "CDSY"),
         (pricing.TIER_OUTSIDE, "Outside"))

# The pricing form, in the order it is shown: (group, ((field, label, how it is typed, what it does), ...)).
# pct = a percentage, isk/m3 = an amount (30m, 340k), num = a plain number, text = a name. The four
# fields that are not one number (steps, hubs, hub_prices, fuel_low) are read by their own code.
PRICING_GROUPS = (
    ("The formula", (
        ("undercut", "Undercut %", "pct", "How far under the competitor's price every load starts."),
        ("load_steps", "Load steps %", "steps", "Added back for a fuller hold: class 2, 3, 4 (one, two, three economizers off). A full hold is class 4."),
        ("bulk_handling", "Bulk handling %", "pct", "Added to a bulk job's total for collecting and sorting. 0 = bulk costs the same as its couriers."),
        ("min_profit", "Minimum profit", "isk", "The floor: the price never goes under fuel plus this (per load on a bulk job)."),
    )),
    ("Fixed prices", (
        ("small_max_m3", "Small courier under", "m3", "Couriers under this volume skip the formula."),
        ("small_price", "Small courier price", "isk", "What a small courier costs, for everyone."),
        ("local_rate", "In-system ISK/m³", "num", "Pickup and drop in the same system (home courier, or a bulk move structure to structure by freighter): this rate per m³, no jumps."),
        ("hub_prices", "CDSY hub prices", "hub_prices", "One per line, system then price. CDSY pays this between home and that hub."),
    )),
    ("Collateral", (
        ("collateral_rate", "Collateral fee %", "pct", "Charged on the collateral above the free amount."),
        ("collateral_free", "Free up to", "isk", "Collateral up to this adds no fee."),
        ("small_collateral_free", "Free up to · small courier", "isk", "The same, for small couriers."),
        ("cherry_collateral_free", "Free up to · CDSY hub runs", "isk", "The same, for CDSY's flat-rate runs between home and a hub."),
        ("courier_max_collateral", "Most on one courier", "isk", "A courier with more collateral than this is refused."),
        ("exposure_cap", "Most held at once", "isk", "Collateral across all open jobs; past it, new couriers are flagged."),
    )),
    ("Limits and places", (
        ("courier_max_m3", "Courier max m³", "m3", "A bigger courier is refused (it is a bulk job)."),
        ("contract_expiration", "Contract expiration days", "num", "What the quote card tells customers to set: 7 = 1 week."),
        ("contract_days", "Days to complete", "num", "The same card's days to complete."),
        ("upfront_tolerance", "Up-front tolerance %", "pct", "How far under the quote a trusted customer may pay before it is flagged."),
        ("home", "Home", "text", "Where the freighters live. Every trip is costed from here and back."),
        ("hubs", "Hubs", "hubs", "Systems a bulk job can deliver to, separated by commas."),
        ("fuel_low", "Fuel low under", "fuel_low", "A freighter with fewer isotopes aboard is marked LOW."),
    )),
    ("Reprocessing jobs", (
        ("reprocess_ore_yield", "Ore yield %", "pct", "What a reprocessing job's ore comes back as: your refinery, rigs and implant."),
        ("reprocess_item_yield", "Item yield %", "pct", "Everything else (loot, modules, ships): 55% at Scrapmetal Processing V."),
        ("reprocess_tax_rate", "Reprocessing tax %", "pct", "Only an estimate until it's paid: the job then carries the exact tax from your wallet journal."),
        ("reprocess_station", "Output station", "station", "Where the minerals are moved before they go back (the Sotiyo): its name, or part of it. Saved as the full name it matched. Empty: they go back where they were reprocessed."),
    )),
)
PRICING_MORE_GROUPS = (
    ("Rate card · comparison only", (
        ("card_rate_near", "ISK/m³ near", "num", "Their rate up to the split distance."),
        ("card_rate_far", "ISK/m³ far", "num", "Their rate past it."),
        ("card_min_near", "Minimum near", "isk", "Their smallest charge, near."),
        ("card_min_far", "Minimum far", "isk", "Their smallest charge, far."),
        ("card_split_ly", "Split LY", "num", "Where near ends and far begins."),
    )),
    ("Competitor estimate · used when no real quote is on file", (
        ("comp_rate_m3", "ISK per m³", "num", "Their advertised rate, times the load. 0 = use Base + Per LY instead."),
        ("comp_rate_cap_m3", "Rate up to m³", "m3", "Past this load size the extra below is added."),
        ("comp_over_cap", "Over that, add", "isk", "Their occasional near-full charge. 0 until you know it."),
        ("comp_hub", "Their hub", "text", "Routes touching it are cheapest."),
        ("comp_base", "Base", "isk", "Their price for a zero-distance run to the hub."),
        ("comp_per_ly", "Per LY", "isk", "Added for each light year."),
        ("comp_jump_ly", "One-jump reach LY", "num", "Past this the run needs a second jump."),
        ("comp_second_jump", "Second jump", "isk", "Added once the run needs it."),
        ("comp_off_base", "Off-hub base", "isk", "Added when the run does not touch their hub."),
        ("comp_off_per_ly", "Off-hub per LY", "isk", "And this per light year from their hub to the pickup."),
    )),
)
_OWN = ("steps", "hubs", "hub_prices", "fuel_low")       # read by their own code, not as one number
PRICING_MAIN = tuple((n, label, how) for _g, fields in PRICING_GROUPS for n, label, how, _h in fields if how not in _OWN)
PRICING_MORE = tuple((n, label, how) for _g, fields in PRICING_MORE_GROUPS for n, label, how, _h in fields)


def _show(value, how: str) -> str:
    if how == "pct":
        return f"{value * 100:g}"
    if how in ("isk", "m3"):
        for div, suffix in ((1e9, "b"), (1e6, "m"), (1e3, "k")):
            if value >= div and (value / div * 100) % 1 == 0:
                return f"{value / div:g}{suffix}"
        return f"{value:g}"
    return f"{value:g}" if isinstance(value, float) else str(value)


def pricing_form(s: pricing.Settings, fuel_low: str = "") -> dict:
    """The pricing values as the form shows them: groups of rows, each a label, a value and what it does."""
    own = {"steps": ", ".join(f"{v * 100:g}" for v in s.load_steps[1:]), "hubs": ", ".join(s.hubs),
           "hub_prices": "\n".join(f"{n} {_show(p, 'isk')}" for n, p in s.hub_prices), "fuel_low": fuel_low}

    def rows(groups):
        return [{"title": title, "fields": [
            {"name": n, "label": label, "hint": hint, "kind": how if how in _OWN else "value",
             "value": own[how] if how in _OWN else _show(getattr(s, n), how)}
            for n, label, how, hint in fields]} for title, fields in groups]
    return {"groups": rows(PRICING_GROUPS), "more": rows(PRICING_MORE_GROUPS)}


def apply_pricing(db: Session, s: pricing.Settings, form) -> tuple[pricing.Settings, list[str]]:
    """The form's values over `s`. Anything unreadable is left as it was and named."""
    changes, bad = {}, []
    for name, label, how in PRICING_MAIN + PRICING_MORE:
        raw = str(form.get(name, "")).strip()
        if how == "station":                         # a station or structure, by (part of) its name
            if name not in form:
                continue
            if not raw:
                changes[name] = ""                   # cleared: no output station
                continue
            from app.services.hauling_v2 import reprocess
            loc = reprocess.find_station(db, raw)
            if loc is None:
                bad.append(label)
            else:
                changes[name] = loc.name
            continue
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
    """Someone the app has seen, by name: a contract sender, a Discord login or a hauling-site sign-in.
    ('character' | 'corporation', id, name)."""
    name = " ".join((text or "").split())
    if not name:
        return None
    c = db.scalar(select(Customer).where(func.lower(Customer.name) == name.lower()))
    if c is not None:
        return "character", c.character_id, c.name
    from app.models import HaulDiscordUser, HaulWebCustomer
    w = db.scalar(select(HaulWebCustomer).where(func.lower(HaulWebCustomer.character_name) == name.lower()))
    if w is not None:                                    # signed in on the hauling site
        return "character", w.character_id, w.character_name
    d = db.scalar(select(HaulDiscordUser).where(func.lower(HaulDiscordUser.character_name) == name.lower(),
                                               HaulDiscordUser.character_id.is_not(None)))
    if d is not None:                                    # logged in on Discord
        return "character", d.character_id, d.character_name
    c = db.scalar(select(Customer).where(func.lower(Customer.corporation_name) == name.lower(),
                                         Customer.corporation_id.is_not(None)))
    if c is not None:
        return "corporation", c.corporation_id, c.corporation_name
    return None


async def find_in_eve(name: str) -> tuple[str, int, str] | None:
    """A character (else a corporation) called exactly this, from EVE's public name lookup:
    for linking someone the app hasn't seen yet. None when EVE has nobody by that name;
    raises when EVE can't be asked."""
    from app.esi import client as esi
    name = " ".join((name or "").split())
    if not name:
        return None
    found = await esi.post("/universe/ids", [name]) or {}
    for kind, key in (("character", "characters"), ("corporation", "corporations")):
        hit = next(iter(found.get(key) or []), None)
        if hit:
            return kind, int(hit["id"]), str(hit["name"])
    return None


def known_names(db: Session) -> list[str]:
    """Every sender name the Link to box can find, characters and corporations."""
    names: set[str] = set()
    from app.models import HaulDiscordUser, HaulWebCustomer
    for name, corp in db.execute(select(Customer.name, Customer.corporation_name)):
        names |= {n for n in (name, corp) if n}
    names |= {n for n in db.scalars(select(HaulWebCustomer.character_name)) if n}
    names |= {n for n in db.scalars(select(HaulDiscordUser.character_name)) if n}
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
    raise_by = customers.parse_markup(str(form.get("markup", "")))
    if raise_by is not None:
        group.markup_min, group.markup_max = raise_by


def discord_users(db: Session) -> list[HaulDiscordUser]:
    return list(db.scalars(select(HaulDiscordUser).order_by(HaulDiscordUser.discord_name, HaulDiscordUser.discord_user_id)))


def member_group(db: Session, kind: str, entity_id: int) -> HaulCustomerGroup | None:
    row = db.scalar(select(HaulGroupMember).where(HaulGroupMember.kind == kind, HaulGroupMember.entity_id == entity_id))
    return row.group if row is not None else None


# ------------------------------------------------------------------ competitor quotes, map lists

def competitor_quotes(db: Session) -> list[HaulCompetitorQuote]:
    return list(db.scalars(select(HaulCompetitorQuote).order_by(HaulCompetitorQuote.from_system,
                                                                HaulCompetitorQuote.to_system, HaulCompetitorQuote.id)))


CLOSE = 0.10          # a real quote within 10% of the model counts as matching it


def model_check(db: Session, s: pricing.Settings | None = None) -> dict:
    """Every real competitor quote beside what the model (rate per m3 + their add-ons) says
    for the same route and load: {quote id: {"model", "off"}} and a summary, so you can see
    whether the advertised rate is a fair stand-in. Quotes with no volume can't be compared."""
    s = s or pricing.load_settings(db)
    rows, close, compared = {}, 0, 0
    for q in competitor_quotes(db):
        route = pricing.route_between(db, q.from_system, q.to_system, s)
        if route is None or not q.m3 or not q.price:
            rows[q.id] = {"model": None, "off": None}
            continue
        model = pricing.competitor_model(route, q.m3, s)
        off = (q.price - model) / model if model else None
        rows[q.id] = {"model": model, "off": off}
        if off is not None:
            compared += 1
            close += abs(off) <= CLOSE
    return {"rows": rows, "compared": compared, "close": close, "skipped": len(rows) - compared,
            "share": close / compared if compared else None}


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


def list_rows(db: Session, ids) -> list[dict]:
    """A map list as table rows: system, region, security; by region, then name."""
    ids = list(ids)
    if not ids:
        return []
    rows = [{"id": m.system_id, "name": m.name, "region": m.region_name or "", "sec": round(m.security or 0.0, 1)}
            for m in db.scalars(select(MapSystem).where(MapSystem.system_id.in_(ids)))]
    return sorted(rows, key=lambda r: (r["region"], r["name"].casefold()))


def lists(db: Session) -> dict:
    jam = jump.jammed(db)
    inc = jump.incursions(db)
    return {"systems": (("tether", "Tether systems", list_rows(db, marked_systems(db, TETHER_KEY))),
                        ("kickout", "Kick-out station systems", list_rows(db, marked_systems(db, KICKOUT_KEY))),
                        ("jammed", "Jammed systems", list_rows(db, [sid for sid in jam if sid not in inc]))),
            "incursions": list_rows(db, inc),
            "kickout": __import__("app.services.kickout", fromlist=["status"]).status(db),
            "alliances": ", ".join(str(a) for a in sorted(customers._json(db, customers.ALLIANCES_KEY, []) or [])),
            "serving": sorted(customers.our_alliances(db)),
            "corps_only": customers.corps_only(db),
            "orders": __import__("app.services.hauling_v2.status_board", fromlist=["orders"]).orders(db),
            "alt_requests": __import__("app.services.hauling_v2.alt_links", fromlist=["pending"]).pending(db),
            "site": _site(db),
            "cherry": ", ".join(customers._json(db, customers.CHERRY_KEY, None) or customers.DEFAULT_CHERRY),
            "block_message": customers.default_block_message(db)}


def save_served(db: Session, form) -> None:
    ids = [int(a) for a in str(form.get("alliances", "")).replace(",", " ").split() if a.isdigit()]
    jump._set_json(db, customers.ALLIANCES_KEY, ids)
    jump._set_json(db, customers.SCOPE_KEY, "corps" if str(form.get("scope", "")) == "corps" else "alliance")
    cherry = [c.strip() for c in str(form.get("cherry", "")).split(",") if c.strip()]
    jump._set_json(db, customers.CHERRY_KEY, cherry or customers.DEFAULT_CHERRY)




def _site(db: Session) -> dict:
    """The customer hauling site, for Setup: is it on, how much of a flight its map shows, who signed in."""
    from sqlalchemy import func

    from app.config import get_settings
    from app.models import HaulWebCustomer
    from app.services.hauling_v2 import portal
    people = []
    for w in db.scalars(select(HaulWebCustomer).order_by(HaulWebCustomer.last_seen.desc())):
        group = customers.group_of(db, "character", w.character_id, w.corporation_id)
        user = portal.discord_behind(db, w)
        raised = customers.quote_markup(db, user.discord_user_id) if user is not None else None
        if not raised and group is not None and (group.markup_max or 0) > 0:
            raised = (group.markup_min or 0.0, group.markup_max)
        people.append({"id": w.character_id, "name": w.character_name, "first": w.first_seen, "last": w.last_seen,
                       "customer": group.display_name if group is not None else "", "group_id": group.id if group else None,
                       "raise": f"{raised[0] * 100:g}-{raised[1] * 100:g}" if raised else "",
                       "blocked": bool(group is not None and group.quotes_blocked)})
    return {"ready": get_settings().link_ready, "detail": portal.map_detail(db), "choices": portal.MAP_CHOICES,
            "customers": len(people), "people": people}
