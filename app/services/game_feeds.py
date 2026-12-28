"""What the game itself offers once a character grants the "game" scopes (sso.GAME_SCOPES):

- its mining ledger (30 days of what it mined, by day, ore and system), kept so the figures
  outlast ESI's window;
- the game's own notifications worth acting on (a structure low on fuel or under attack, a
  moon extraction), shown in Home's "Needs you" list and never sent to Discord;
- two buttons that reach into the running client: set the autopilot's destination, and open
  an item's market window.

Both feeds are read on a schedule and cached by ESI's own expiry; no page load asks ESI.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.db import session_scope, utcnow
from app.esi import client as esi
from app.models import Character, EsiToken, GameNotification, MapSystem, MiningEntry

log = logging.getLogger(__name__)

SCOPE_MINING = "esi-industry.read_character_mining.v1"
SCOPE_NOTES = "esi-characters.read_notifications.v1"
SCOPE_WAYPOINT = "esi-ui.write_waypoint.v1"
SCOPE_WINDOW = "esi-ui.open_window.v1"

KEEP_NOTES_DAYS = 14          # stored notifications older than this are dropped
SHOW_NOTES_DAYS = 3           # and only the last few days are worth a row
# The game's notification types worth a row: (pill, words, tone).
WATCHED = {
    "StructureFuelAlert": ("Fuel", "Structure low on fuel", "front"),
    "StructureLowReagentsAlert": ("Fuel", "Structure low on reagents", "front"),
    "StructureNoReagentsAlert": ("Fuel", "Structure out of reagents", "cap"),
    "StructureServicesOffline": ("Fuel", "Structure services went offline", "cap"),
    "StructureWentLowPower": ("Fuel", "Structure went low power", "cap"),
    "TowerResourceAlertMsg": ("Fuel", "Starbase low on fuel", "front"),
    "StructureUnderAttack": ("Attack", "Structure under attack", "cap"),
    "StructureLostShields": ("Attack", "Structure lost its shields", "cap"),
    "StructureLostArmor": ("Attack", "Structure lost its armor", "cap"),
    "StructureDestroyed": ("Attack", "Structure destroyed", "cap"),
    "TowerAlertMsg": ("Attack", "Starbase under attack", "cap"),
    "MoonminingExtractionStarted": ("Moon", "Moon extraction started", ""),
    "MoonminingExtractionFinished": ("Moon", "Moon chunk ready to fracture", "front"),
    "MoonminingAutomaticFracture": ("Moon", "Moon chunk fractured by itself", "front"),
    "MoonminingLaserFired": ("Moon", "Moon chunk fractured", "front"),
    "MoonminingExtractionCancelled": ("Moon", "Moon extraction cancelled", ""),
}


def _tokens(db: Session, scope: str) -> list[EsiToken]:
    return [t for t in db.scalars(select(EsiToken).where(EsiToken.is_valid.is_(True))) if scope in t.scope_set]


def _dt(v) -> datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)


# ------------------------------------------------------------------ mining ledger

def store_mining(db: Session, character_id: int, rows: list[dict]) -> int:
    """Keep these ledger lines. A day's line is replaced by its newer, larger figure; lines
    ESI no longer sends (older than 30 days) stay as they were. Returns how many changed."""
    have = {(m.day, m.solar_system_id, m.type_id): m for m in db.scalars(
        select(MiningEntry).where(MiningEntry.character_id == character_id))}
    changed = 0
    for r in rows or []:
        key = (str(r["date"])[:10], int(r["solar_system_id"]), int(r["type_id"]))
        qty = int(r.get("quantity") or 0)
        row = have.get(key)
        if row is None:
            db.add(MiningEntry(character_id=character_id, day=key[0], solar_system_id=key[1], type_id=key[2],
                               quantity=qty))
            changed += 1
        elif row.quantity != qty:
            row.quantity, row.updated_at = qty, utcnow()
            changed += 1
    return changed


async def sync_mining() -> None:
    """Every character that shares its mining ledger: read it when ESI has a new one."""
    with session_scope() as db:
        ids = [t.character_id for t in _tokens(db, SCOPE_MINING)]
    for cid in ids:
        with session_scope() as db:
            try:
                token = await esi.access_token(db, cid)
                res = await esi.get_cached_paged(db, f"mining:{cid}", f"/characters/{cid}/mining", token=token)
                if not res.not_modified:
                    store_mining(db, cid, res.data or [])
                db.commit()
            except (esi.EsiError, esi.NoValidToken) as e:
                log.info("Mining ledger for %s unavailable: %s", cid, e)
                db.commit()


def mining_view(db: Session, days: int = 30, character_id: int = 0) -> dict:
    """The ledger over the last `days` (0 = everything kept), for one character or all: totals
    by character, by ore and by day, with each ore valued at today's Jita sell price and its
    volume. Ore names and volumes come from the item data; a missing price counts as 0."""
    from app.services import prices
    from app.services.assets import type_names
    q = select(MiningEntry)
    if days:
        q = q.where(MiningEntry.day >= (utcnow() - timedelta(days=days - 1)).strftime("%Y-%m-%d"))
    if character_id:
        q = q.where(MiningEntry.character_id == character_id)
    rows = list(db.scalars(q))
    types = {r.type_id for r in rows}
    names = {**(type_names(db, types) if types else {}), **_sde_names(db, types)}
    price = prices.jita_sell(db, types) if types else {}
    vol = _volumes(db, types)
    who = {c.character_id: c.name for c in db.scalars(select(Character))}
    systems = {s.system_id: s.name for s in db.scalars(
        select(MapSystem).where(MapSystem.system_id.in_({r.solar_system_id for r in rows})))} if rows else {}

    def bucket() -> dict:
        return {"units": 0, "isk": 0.0, "m3": 0.0}

    by_char, by_ore, by_day, by_sys = {}, {}, {}, {}
    total = bucket()
    for r in rows:
        isk, m3 = r.quantity * price.get(r.type_id, 0.0), r.quantity * vol.get(r.type_id, 0.0)
        for box, key in ((by_char, r.character_id), (by_ore, r.type_id), (by_day, r.day), (by_sys, r.solar_system_id)):
            b = box.setdefault(key, bucket())
            b["units"] += r.quantity
            b["isk"] += isk
            b["m3"] += m3
        total["units"] += r.quantity
        total["isk"] += isk
        total["m3"] += m3
    ore_by_char: dict[int, dict[int, int]] = {}
    for r in rows:
        ore_by_char.setdefault(r.character_id, {})
        ore_by_char[r.character_id][r.type_id] = ore_by_char[r.character_id].get(r.type_id, 0) + r.quantity

    def top_ore(cid: int) -> str:
        mine = ore_by_char.get(cid) or {}
        best = max(mine, key=lambda t: mine[t] * price.get(t, 0.0), default=None)
        return names.get(best, "") if best else ""

    return {
        "total": total, "days_mined": len(by_day),
        "chars": sorted(({"id": c, "name": who.get(c, str(c)), "top": top_ore(c), **b} for c, b in by_char.items()),
                        key=lambda x: -x["isk"]),
        "ores": sorted(({"type_id": t, "name": names.get(t, str(t)), "price": price.get(t), **b}
                        for t, b in by_ore.items()), key=lambda x: -x["isk"]),
        "by_day": sorted(({"day": d, **b} for d, b in by_day.items()), key=lambda x: x["day"], reverse=True),
        "systems": sorted(({"name": systems.get(s, str(s)), **b} for s, b in by_sys.items()), key=lambda x: -x["isk"]),
        "unpriced": sorted(names.get(t, str(t)) for t in types if not price.get(t)),
        "miners": sorted(({"id": c, "name": who.get(c, str(c))} for c in set(db.scalars(select(MiningEntry.character_id).distinct()))),
                         key=lambda x: x["name"]),
        "sharing": len(_tokens(db, SCOPE_MINING)),
    }


def _sde_names(db: Session, type_ids: set[int]) -> dict[int, str]:
    from app.models.manufacturing import SdeType
    if not type_ids:
        return {}
    return {t.type_id: t.name for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(type_ids)))}


def _volumes(db: Session, type_ids: set[int]) -> dict[int, float]:
    """m³ a unit (CCP's static data); an item it does not list counts as 0."""
    from app.models.manufacturing import SdeType
    if not type_ids:
        return {}
    return {t.type_id: float(t.volume or 0.0) for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(type_ids)))}


# ------------------------------------------------------------------ the game's notifications

def parse_text(text: str) -> dict:
    """The notification's small "key: value" body. Only top-level whole numbers are kept: that
    is where the system, the structure and the moon are named."""
    out: dict[str, int] = {}
    for line in (text or "").splitlines():
        if line[:1] in (" ", "-", "\t") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        v = v.strip()
        if v.lstrip("-").isdigit():
            out[k.strip()] = int(v)
    return out


def store_notifications(db: Session, character_id: int, rows: list[dict]) -> int:
    """Keep the watched kinds not kept yet (one notification reaches several characters under
    the same id: it is kept once). Returns how many were added."""
    rows = [r for r in rows or [] if r.get("type") in WATCHED]
    if not rows:
        return 0
    have = set(db.scalars(select(GameNotification.notification_id).where(
        GameNotification.notification_id.in_([int(r["notification_id"]) for r in rows]))))
    floor = utcnow() - timedelta(days=KEEP_NOTES_DAYS)
    added = 0
    for r in rows:
        nid, when = int(r["notification_id"]), _dt(r["timestamp"])
        if nid in have or when < floor:
            continue
        have.add(nid)
        db.add(GameNotification(notification_id=nid, character_id=character_id, type=r["type"], timestamp=when,
                                text=str(r.get("text") or "")[:4000]))
        added += 1
    return added


async def sync_notifications() -> None:
    """Every character that shares its notifications: read them when ESI has a new list."""
    with session_scope() as db:
        ids = [t.character_id for t in _tokens(db, SCOPE_NOTES)]
        db.execute(delete(GameNotification).where(
            GameNotification.timestamp < utcnow() - timedelta(days=KEEP_NOTES_DAYS)))
    for cid in ids:
        with session_scope() as db:
            try:
                token = await esi.access_token(db, cid)
                res = await esi.get_cached_paged(db, f"gamenotes:{cid}", f"/characters/{cid}/notifications",
                                                 token=token, paged=False)
                if not res.not_modified:
                    store_notifications(db, cid, res.data or [])
                db.commit()
            except (esi.EsiError, esi.NoValidToken) as e:
                log.info("Notifications for %s unavailable: %s", cid, e)
                db.commit()


def _ago(when: datetime, now: datetime) -> str:
    mins = max(0, int((now - _dt(when)).total_seconds() // 60))
    if mins < 60:
        return f"{mins}m ago"
    return f"{mins // 60}h ago" if mins < 48 * 60 else f"{mins // 1440}d ago"


def open_rows(db: Session, now: datetime | None = None) -> list[dict]:
    """The notifications of the last few days you have not marked as seen, newest first, as
    rows for Home's "Needs you" list."""
    now = now or utcnow()
    notes = list(db.scalars(select(GameNotification).where(
        GameNotification.dismissed_at.is_(None), GameNotification.timestamp >= now - timedelta(days=SHOW_NOTES_DAYS))
        .order_by(GameNotification.timestamp.desc()).limit(12)))
    if not notes:
        return []
    bodies = {n.notification_id: parse_text(n.text) for n in notes}
    sys_ids = {b.get("solarsystemID") or b.get("solarSystemID") for b in bodies.values()} - {None}
    systems = {s.system_id: s.name for s in db.scalars(select(MapSystem).where(MapSystem.system_id.in_(sys_ids)))} \
        if sys_ids else {}
    who = {c.character_id: c.name for c in db.scalars(
        select(Character).where(Character.character_id.in_({n.character_id for n in notes})))}
    rows = []
    for n in notes:
        pill, words, tone = WATCHED.get(n.type, ("Game", n.type, ""))
        b = bodies[n.notification_id]
        system = systems.get(b.get("solarsystemID") or b.get("solarSystemID"), "")
        rows.append({"kind": pill, "tone": tone, "text": " · ".join(x for x in (words, system, _ago(n.timestamp, now)) if x),
                     "href": "", "chip": "Seen", "post": f"/game/notifications/{n.notification_id}/seen",
                     "tip": [words, [["Told", who.get(n.character_id, str(n.character_id)), ""],
                                     ["When", _dt(n.timestamp).strftime("%Y-%m-%d %H:%M"), "EVE time"]]
                             + ([["System", system, ""]] if system else [])]})
    return rows


def mark_seen(db: Session, notification_id: int) -> bool:
    row = db.get(GameNotification, notification_id)
    if row is None:
        return False
    row.dismissed_at = row.dismissed_at or utcnow()
    return True


# ------------------------------------------------------------------ buttons into the client

def pilots(db: Session) -> list[dict]:
    """Characters whose client the buttons can reach: [{id, name, waypoint, window}]."""
    out = []
    for t in db.scalars(select(EsiToken).where(EsiToken.is_valid.is_(True))):
        have = t.scope_set
        if SCOPE_WAYPOINT in have or SCOPE_WINDOW in have:
            out.append({"id": t.character_id, "name": t.character.name if t.character else str(t.character_id),
                        "waypoint": SCOPE_WAYPOINT in have, "window": SCOPE_WINDOW in have,
                        "sees_online": SCOPE_ONLINE in have})
    return sorted(out, key=lambda p: p["name"])


def pick_pilot(db: Session, scope: str, *, names: list[str] | None = None, prefer: int | None = None) -> dict | None:
    """Whose client to send to: one of the named pilots (a haul's own pilots, in order) when
    it can take the button, else the character you are signed in as, else the first that can."""
    key = "waypoint" if scope == SCOPE_WAYPOINT else "window"
    able = [p for p in pilots(db) if p[key]]
    for n in names or []:
        for p in able:
            if p["name"].lower() == (n or "").strip().lower():
                return p
    return next((p for p in able if p["id"] == prefer), None) or (able[0] if able else None)


SCOPE_ONLINE = "esi-location.read_online.v1"
ONLINE_FRESH = 60                    # seconds: ESI itself keeps the answer that long
_online_kept: dict[int, tuple[float, dict]] = {}


def forget_online() -> None:
    _online_kept.clear()


async def _online(db: Session, ids: list[int]) -> dict[int, dict]:
    """Which of these characters has a client running: {id: {online, login, logout}}. One short
    ESI call each, together, kept for a minute; a character that cannot be asked is left out."""
    import asyncio
    import time
    now = time.monotonic()
    out = {c: v for c, (at, v) in _online_kept.items() if c in ids and now - at < ONLINE_FRESH}
    ask = []
    for cid in [c for c in ids if c not in out]:
        try:
            ask.append((cid, await esi.access_token(db, cid)))
        except Exception:  # noqa: BLE001 — a token that cannot be had is a character not asked
            continue

    async def one(cid: int, token: str):
        try:
            return cid, await esi.get(f"/characters/{cid}/online", token=token) or {}
        except Exception:  # noqa: BLE001 — never in the way of the button itself
            return cid, None
    for cid, got in await asyncio.gather(*(one(c, t) for c, t in ask)):
        if got is None:
            continue
        out[cid] = {"online": bool(got.get("online")), "login": str(got.get("last_login") or ""),
                    "logout": str(got.get("last_logout") or "")}
        _online_kept[cid] = (now, out[cid])
    return out


async def active_pilot(db: Session, scope: str, *, names: list[str] | None = None, prefer: int | None = None) -> dict | None:
    """Whose client to send to: the one that is running. With several running, a haul's own
    pilot first, then the client logged in most recently (the game does not say which window
    was used last). With none running, as pick_pilot: the haul's pilot, the character you are
    signed in as, else whoever was on last."""
    key = "waypoint" if scope == SCOPE_WAYPOINT else "window"
    able = [p for p in pilots(db) if p[key]]
    if len(able) < 2:
        return able[0] if able else None
    seen = await _online(db, [p["id"] for p in able if p["sees_online"]])
    named = [(n or "").strip().lower() for n in names or []]

    def rank(p: dict) -> int:
        return named.index(p["name"].lower()) if p["name"].lower() in named else len(named)
    on = [p for p in able if (seen.get(p["id"]) or {}).get("online")]
    if on:
        on.sort(key=lambda p: seen[p["id"]]["login"], reverse=True)
        return sorted(on, key=rank)[0]
    for n in named:
        for p in able:
            if p["name"].lower() == n:
                return p
    mine = next((p for p in able if p["id"] == prefer), None)
    if mine is not None:
        return mine
    off = sorted((p for p in able if (seen.get(p["id"]) or {}).get("logout")),
                 key=lambda p: seen[p["id"]]["logout"], reverse=True)
    return off[0] if off else able[0]


async def _ui(db: Session, character_id: int, path: str, params: dict) -> None:
    """One call into the running client. ESI answers 204 with nothing to read."""
    token = await esi.access_token(db, character_id)
    resp = await esi._send("POST", path, token=token, params=params)
    if resp.status_code not in (200, 204):
        raise esi.EsiError(resp.status_code, resp.text[:300])


async def set_destination(db: Session, character_id: int, destination_id: int, *, clear: bool = True) -> None:
    """Point this character's autopilot at a system, station or structure."""
    await _ui(db, character_id, "/ui/autopilot/waypoint/", {
        "add_to_beginning": "false", "clear_other_waypoints": "true" if clear else "false",
        "destination_id": int(destination_id)})


async def open_market(db: Session, character_id: int, type_id: int) -> None:
    """Open this item's market window in this character's client."""
    await _ui(db, character_id, "/ui/openwindow/marketdetails/", {"type_id": int(type_id)})


def system_id(db: Session, name: str) -> int | None:
    return db.scalar(select(MapSystem.system_id).where(func.lower(MapSystem.name) == (name or "").strip().lower()))
