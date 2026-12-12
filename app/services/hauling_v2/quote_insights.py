"""Hauling v2: what became of the quotes the bot gave.

A quote is WON when the customer who asked (their character, or anyone and any corporation
in their customer group, alt corps included) issues a matching contract within WIN_DAYS:
a courier from the same pickup system to the same destination system, or, for a bulk quote,
any bulk job. It is LOST once WIN_DAYS pass without one, and OPEN until then.

Lost does not prove they went elsewhere: people price moves they never make. The point is
the pattern: who quotes a lot and never contracts, and which routes are asked and lost.

Quotes from before 0054 carry no fields; their label ("A → B · 1,000 m³ · Discord name") is
read instead and the name matched to a Discord account, so old history counts roughly.
"""
from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.models import BulkJob, Contract, HaulDiscordUser, HaulPriceSnapshot, Location, MapSystem
from app.services.hauling_v2 import customers

WIN_DAYS = 7
FLAG_DECIDED = 5            # flagged: at least this many decided quotes and none won
WON, LOST, OPEN = "won", "lost", "open"
_LABEL = re.compile(r"^(.+?) → (.+?) · ([\d,\.]+) m³ · Discord (.+?)(?: · randomized.*)?$")


def _when(dt):
    return dt.replace(tzinfo=None) if dt is not None and dt.tzinfo else dt


def _people(db: Session) -> tuple[dict[int, HaulDiscordUser], dict[str, HaulDiscordUser]]:
    users = db.scalars(select(HaulDiscordUser)).all()
    return {u.discord_user_id: u for u in users}, {(u.discord_name or "").lower(): u for u in users if u.discord_name}


def _issuers(db: Session, user: HaulDiscordUser | None, cache: dict) -> tuple[set[int], set[int]]:
    """(characters, corporations) whose contracts count for this person."""
    if user is None or not user.character_id:
        return set(), set()
    if user.character_id in cache:
        return cache[user.character_id]
    chars, corps = {user.character_id}, set()
    group = customers.group_of(db, "character", user.character_id, user.corporation_id)
    if group is not None:
        for m in group.members:
            (chars if m.kind == "character" else corps).add(int(m.entity_id))
    cache[user.character_id] = (chars, corps)
    return chars, corps


def rows(db: Session, days: int = 30) -> list[dict]:
    """Every Discord quote in the last `days`, newest first, with who asked and how it ended."""
    now = utcnow()
    since = now - timedelta(days=days)
    owner = get_settings().discord_owner_user_id
    snaps = db.scalars(select(HaulPriceSnapshot).where(HaulPriceSnapshot.source == "quote", HaulPriceSnapshot.created_at >= since)
                       .order_by(HaulPriceSnapshot.created_at.desc())).all()
    by_id, by_name = _people(db)
    out = []
    for s in snaps:
        if (s.data or "").find('"pinned": true') >= 0:             # a simulation kept on the Board, not a customer
            continue
        pickup, dest, m3, user = s.pickup, s.dest, s.m3, by_id.get(s.discord_user_id) if s.discord_user_id else None
        if not pickup:                                              # before 0054: read the label
            m = _LABEL.match(s.label or "")
            if not m:
                continue
            pickup, dest, m3 = m.group(1), m.group(2), float(m.group(3).replace(",", ""))
            who = m.group(4)
            user = by_id.get(int(who)) if who.isdigit() else by_name.get(who.lower())
        uid = user.discord_user_id if user else s.discord_user_id
        if owner and uid == owner:
            continue
        out.append({"snap": s, "at": s.created_at, "kind": s.kind, "pickup": pickup, "dest": dest, "m3": m3 or 0.0,
                    "collateral": s.collateral or 0.0, "you": s.price, "competitor": s.competitor,
                    "gap": (s.price / s.competitor - 1) if s.competitor else None, "user": user, "discord_user_id": uid,
                    "name": (user.character_name or user.discord_name) if user else (s.label.rsplit("Discord ", 1)[-1] if s.label else "?")})
    _decide(db, out, now)
    return out


def _decide(db: Session, out: list[dict], now) -> None:
    if not out:
        return
    first = min(r["at"] for r in out)
    sysname = dict(db.execute(select(Location.location_id, MapSystem.name).join(MapSystem, MapSystem.system_id == Location.system_id)).all())
    couriers = db.execute(select(Contract.issuer_id, Contract.issuer_corp_id, Contract.start_location_id, Contract.end_location_id,
                                 Contract.date_issued).where(Contract.type == "courier", Contract.date_issued >= first)).all()
    bulks = db.execute(select(BulkJob.issuer_id, BulkJob.corporation_id, BulkJob.first_issued_at).where(BulkJob.first_issued_at >= first)).all()
    cache: dict = {}
    window = timedelta(days=WIN_DAYS)
    for r in out:
        chars, corps = _issuers(db, r["user"], cache)
        t0, t1 = _when(r["at"]), _when(r["at"]) + window
        hit = False
        if chars or corps:
            if r["kind"] == "bulk":
                hit = any((i in chars or c in corps) and t0 <= _when(at) <= t1 for i, c, at in bulks)
            else:
                hit = any((i in chars or c in corps) and t0 <= _when(at) <= t1
                          and sysname.get(a) == r["pickup"] and sysname.get(b) == r["dest"] for i, c, a, b, at in couriers)
        r["status"] = WON if hit else (LOST if _when(now) > t1 else OPEN)


def _rate(won: int, lost: int) -> float | None:
    return won / (won + lost) if won + lost else None


def by_customer(db: Session, found: list[dict]) -> list[dict]:
    """One row per person who asked: their quotes, won, lost, and what is set on them now."""
    people: dict = {}
    for r in found:
        key = r["discord_user_id"] or r["name"]
        p = people.setdefault(key, {"key": key, "name": r["name"], "user": r["user"], "discord_user_id": r["discord_user_id"],
                                    "quotes": 0, "won": 0, "lost": 0, "open": 0, "asked": 0.0, "last": None, "last_route": ""})
        p["quotes"] += 1
        p[r["status"]] += 1
        p["asked"] += r["you"]
        if p["last"] is None or r["at"] > p["last"]:
            p["last"], p["last_route"] = r["at"], f"{r['pickup']} → {r['dest']}"
    for p in people.values():
        u = p["user"]
        p["rate"] = _rate(p["won"], p["lost"])
        p["flagged"] = p["won"] == 0 and p["won"] + p["lost"] >= FLAG_DECIDED
        p["blocked"] = bool(u and u.quotes_blocked)
        p["markup"] = customers.show_markup(u) if u else ""
        group = customers.group_of(db, "character", u.character_id, u.corporation_id) if u and u.character_id else None
        p["discount"] = round((group.discount or 0.0) * 100, 1) if group else 0.0
        p["character_id"] = u.character_id if u else None
    return sorted(people.values(), key=lambda p: (not p["flagged"], -p["quotes"]))


def by_route(found: list[dict]) -> list[dict]:
    """One row per pickup → destination: how often it is asked, won and lost, and your price against theirs."""
    routes: dict = {}
    for r in found:
        k = (r["pickup"], r["dest"])
        x = routes.setdefault(k, {"pickup": k[0], "dest": k[1], "quotes": 0, "won": 0, "lost": 0, "open": 0, "gaps": [], "m3": 0.0})
        x["quotes"] += 1
        x[r["status"]] += 1
        x["m3"] += r["m3"]
        if r["gap"] is not None:
            x["gaps"].append(r["gap"])
    for x in routes.values():
        x["rate"] = _rate(x["won"], x["lost"])
        x["gap"] = sum(x["gaps"]) / len(x["gaps"]) if x["gaps"] else None
    return sorted(routes.values(), key=lambda x: -x["quotes"])


def totals(found: list[dict], people: list[dict]) -> dict:
    won, lost = sum(r["status"] == WON for r in found), sum(r["status"] == LOST for r in found)
    return {"quotes": len(found), "won": won, "lost": lost, "open": sum(r["status"] == OPEN for r in found),
            "rate": _rate(won, lost), "flagged": sum(p["flagged"] for p in people), "people": len(people)}
