"""Hauling v2 fuel: the isotopes aboard each jump freighter, how fast they go, and where
the spare ones sit.

Everything comes from the asset sync the app already runs, so nothing here calls ESI:

- aboard:   isotopes of the hull's own kind inside the hull (fuel bay, hold, or a can in it)
- reserves: every other isotope stack the app can see, on any linked character or corp,
            in any hangar, container or other ship
- burn:     each sync the amount aboard is noted when it changed; what went down between
            two notes was burnt (top-ups never count against it)
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import Asset, AssetNode, Character, Corporation, EntityName, Location, MapSystem
from app.services import jump
from app.services.hauling_v2.fleet import Pilot
from app.services.places import is_system

LOW_KEY = "hv2:fuel_low"                  # warn when a hull has fewer isotopes than this aboard
LOG_KEY = "hv2:fuel_log"                  # {character id: [[iso time, units aboard], ...]}
DEFAULT_LOW = 100_000                     # about four full-range loaded jumps in a Nomad
KEEP_DAYS = 90
KEEP_POINTS = 600


def low_under(db: Session) -> int:
    try:
        return max(0, int(jump._get_json(db, LOW_KEY, DEFAULT_LOW)))
    except (TypeError, ValueError):
        return DEFAULT_LOW


def set_low_under(db: Session, units: float) -> None:
    jump._set_json(db, LOW_KEY, max(0, int(units)))


# ------------------------------------------------------------------ where the isotopes are

def _hull_of(a: Asset, hulls: dict[int, int]) -> int | None:
    """The character whose jump freighter this stack is inside, if any."""
    if a.location_id in hulls:
        return hulls[a.location_id]
    for part in (a.container_path or "").strip(",").split(","):
        if part.isdigit() and int(part) in hulls:
            return hulls[int(part)]
    return None


def stacks(db: Session, pilots: list[Pilot]) -> list[dict]:
    """Every isotope stack the app can see, grouped by where it sits: the kind, how many,
    whose it is, the system and station, the container or ship it is in, and `aboard`
    (a pilot's id) when it is inside that pilot's jump freighter and is the kind it burns."""
    hulls = {p.profile.ship_item_id: p.id for p in pilots if p.profile.ship_item_id}
    burns = {p.id: p.fuel_type for p in pilots}
    grouped: dict[tuple, dict] = {}
    for a in db.scalars(select(Asset).where(Asset.type_id.in_(list(jump.ISOTOPES)))):
        pid = _hull_of(a, hulls)
        if pid is not None and burns.get(pid) != a.type_id:
            pid = None                     # the wrong isotope for this hull: cargo, not fuel
        key = (a.type_id, a.owner_type, a.owner_id, a.site_id, a.container_id, pid)
        row = grouped.setdefault(key, {"type_id": a.type_id, "units": 0, "owner_type": a.owner_type,
                                       "owner_id": a.owner_id, "site_id": a.site_id,
                                       "container_id": a.container_id, "aboard": pid})
        row["units"] += a.quantity
    out = list(grouped.values())
    names: dict[tuple, str] = {}
    for row in out:
        row["isotope"] = jump.ISOTOPES.get(row["type_id"], "Isotopes").replace(" Isotopes", "")
        okey = (row["owner_type"], row["owner_id"])
        if okey not in names:
            who = db.get(Character if row["owner_type"] == "character" else Corporation, row["owner_id"])
            names[okey] = (who.name if who is not None and who.name else str(row["owner_id"]))
        row["owner"] = names[okey]
        site = row["site_id"]
        if is_system(site):
            ms = db.get(MapSystem, site)
            row["system"], row["site"] = (ms.name if ms else str(site)), "In space"
        else:
            loc = db.get(Location, site)
            row["system"] = (loc.system_name if loc is not None and loc.system_name else "?")
            row["site"] = (loc.name if loc is not None and loc.name else "Unknown structure")
        row["box"] = ""
        if row["container_id"]:
            node = db.get(AssetNode, row["container_id"])
            kind = db.get(EntityName, node.type_id) if node is not None else None
            row["box"] = (node.name if node is not None and node.name else None) or (kind.name if kind else "Container")
    return sorted(out, key=lambda r: -r["units"])


# ------------------------------------------------------------------ the burn log

def _log(db: Session) -> dict[str, list]:
    data = jump._get_json(db, LOG_KEY, {}) or {}
    return data if isinstance(data, dict) else {}


def record(db: Session, aboard: dict[int, int | None], now: datetime | None = None) -> bool:
    """Note what each hull has aboard, when it differs from the last note. Returns whether
    anything was written."""
    now = now or utcnow()
    log = _log(db)
    cutoff = (now - timedelta(days=KEEP_DAYS)).isoformat()
    changed = False
    for cid, units in aboard.items():
        if units is None:
            continue
        points = log.setdefault(str(cid), [])
        if points and points[-1][1] == units:
            continue
        points.append([now.isoformat(), int(units)])
        kept = [p for p in points if p[0] >= cutoff][-KEEP_POINTS:]
        log[str(cid)] = kept or points[-1:]
        changed = True
    if changed:
        jump._set_json(db, LOG_KEY, log)
    return changed


def drops(points: list, since: datetime) -> list[tuple[datetime, int]]:
    """Each burn seen since `since`: (when the sync saw it, isotopes gone). One sync can hold
    several jumps; top-ups between two notes hide the burn they overlap."""
    edge = since.isoformat()
    return [(datetime.fromisoformat(b[0]), a[1] - b[1]) for a, b in zip(points, points[1:])
            if b[0] >= edge and a[1] > b[1]]


def day_start(db: Session, now: datetime) -> tuple[datetime, str]:
    """Start of today (UTC, naive) and how to label times: midnight in the time zone saved on
    Notifications, else EVE time (UTC)."""
    from zoneinfo import ZoneInfo

    from app.services import prefs
    tz = prefs.reminder_clock(db)[0]
    try:
        zone = ZoneInfo(tz) if tz else None
    except Exception:  # noqa: BLE001
        zone = None
    if zone is None:
        return now.replace(hour=0, minute=0, second=0, microsecond=0), "EVE"
    local = now.replace(tzinfo=ZoneInfo("UTC")).astimezone(zone)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(ZoneInfo("UTC")).replace(tzinfo=None), tz


def _clock(at: datetime, tz: str) -> str:
    from zoneinfo import ZoneInfo
    if tz == "EVE":
        return at.strftime("%H:%M")
    return at.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo(tz)).strftime("%H:%M")


def burnt(points: list, since: datetime) -> int:
    """Isotopes burnt since `since`: every drop between two notes, top-ups ignored."""
    edge = since.isoformat()
    return sum(max(0, a[1] - b[1]) for a, b in zip(points, points[1:]) if b[0] >= edge)


# ------------------------------------------------------------------ the picture

def status(db: Session, pilots: list[Pilot], now: datetime | None = None) -> dict:
    """{'pilots': one row per pilot (aboard, range, low, burn, days left, where to refuel),
    'reserves': the stacks not aboard a hull, 'totals': spare isotopes by kind, 'low_under'}."""
    now = now or utcnow()
    limit = low_under(db)
    rows = stacks(db, pilots)
    log = _log(db)
    reserves = [r for r in rows if r["aboard"] is None]
    start, tz = day_start(db, now)
    out = []
    for p in pilots:
        known = bool(p.profile.ship_item_id)
        units = sum(r["units"] for r in rows if r["aboard"] == p.id) if known else None
        points = log.get(str(p.id), [])
        week, month = burnt(points, now - timedelta(days=7)), burnt(points, now - timedelta(days=30))
        today = [{"at": _clock(at, tz), "units": u} for at, u in drops(points, start)]
        first = datetime.fromisoformat(points[0][0]) if points else None
        days_logged = max(1.0, min(30.0, (now - first).total_seconds() / 86400)) if first else 0.0
        per_day = month / days_logged if days_logged else 0.0
        spare = [r for r in reserves if r["type_id"] == p.fuel_type]
        here = [r for r in spare if p.system and r["system"] == p.system]
        loaded, empty = p.per_ly(0), p.per_ly(jump.LOW_SLOTS)
        out.append({
            "id": p.id, "name": p.name, "hull": p.hull, "isotope": jump.ISOTOPES.get(p.fuel_type or 0, "Isotopes"),
            "units": units, "low": units is not None and units < limit,
            "ly_loaded": units / loaded if units is not None and loaded else None,
            "ly_empty": units / empty if units is not None and empty else None,
            "today": sum(d["units"] for d in today), "today_burns": today,
            "week": week, "month": month, "per_day": per_day, "logged": bool(points),
            "days_left": units / per_day if units and per_day > 0 else None,
            "spare": sum(r["units"] for r in spare),
            "refuel": (here or spare)[0] if (here or spare) else None})
    totals: dict[str, int] = {}
    for r in reserves:
        totals[r["isotope"]] = totals.get(r["isotope"], 0) + r["units"]
    return {"pilots": out, "reserves": reserves, "totals": sorted(totals.items()), "low_under": limit,
            "clock": "EVE time" if tz == "EVE" else "your time"}


def aboard(db: Session, pilots: list[Pilot]) -> dict[int, int | None]:
    """{pilot id: isotopes aboard, or None when its hull isn't known from assets}."""
    rows = stacks(db, pilots)
    return {p.id: (sum(r["units"] for r in rows if r["aboard"] == p.id) if p.profile.ship_item_id else None)
            for p in pilots}


def needs(run: dict, have: dict[int, int | None]) -> list[dict]:
    """What a planned run burns per hull next to what that hull has aboard."""
    need: dict[int, dict] = {}
    for plan in run["plans"]:
        for leg in plan.legs:
            row = need.setdefault(leg.pilot_id, {"id": leg.pilot_id, "name": leg.pilot, "need": 0})
            row["need"] += leg.isotopes
    for row in need.values():
        row["aboard"] = have.get(row["id"])
        row["short"] = max(0, row["need"] - row["aboard"]) if row["aboard"] is not None else 0
    return list(need.values())


def note_after_sync(db: Session) -> bool:
    """Called when the asset sync finishes: one note per hull whose fuel changed."""
    from app.services.hauling_v2 import fleet, pricing
    pilots = fleet.detect(db, pricing.load_settings(db))
    return record(db, aboard(db, pilots)) if pilots else False
