"""Kick-out stations: NPC stations whose undock drops you outside docking range.

Whether a station kicks you out depends only on its model (its type), so the list comes from
CCP's static data: every NPC station with its type, and the six station types known to kick
out (from Signal Cartel's notes). In a system with several stations, the kick-out ones are
named so you know which NOT to dock at; a system whose every station kicks out is added to the
planner's kick-out systems, which routes go around."""
from __future__ import annotations

import json
import logging

from sqlalchemy.orm import Session

from app.db import session_scope, utcnow
from app.esi import client as esi
from app.services import jump

log = logging.getLogger(__name__)

KICKOUT_TYPES = {"Gallente Industrial Station", "Amarr Industrial Station", "Minmatar Trade Post",
                 "Minmatar Hub", "Minmatar Research Station", "Minmatar Station"}
STATIONS_KEY = "jump:npc_stations"       # {system_id: [[station_id, type_id], ...]}
TYPES_KEY = "jump:station_types"         # {type_id: name}
NAMES_KEY = "jump:station_names"         # {station_id: name}, filled as routes need them
STATUS_KEY = "jump:kickout_status"
SDE_STATIONS = "npcStations.jsonl"


def parse_stations(text: str) -> dict[int, list[tuple[int, int]]]:
    out: dict[int, list[tuple[int, int]]] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            out.setdefault(int(row["solarSystemID"]), []).append((int(row["_key"]), int(row["typeID"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def kickout_types(db: Session) -> set[int]:
    return {int(t) for t, n in (jump._get_json(db, TYPES_KEY, {}) or {}).items() if n in KICKOUT_TYPES}


def status(db: Session) -> dict:
    st = jump._get_json(db, STATUS_KEY, {}) or {}
    stations = jump._get_json(db, STATIONS_KEY, {}) or {}
    kick = kickout_types(db)
    st["stations"] = sum(len(v) for v in stations.values())
    st["kickout"] = sum(1 for v in stations.values() for _s, t in v if t in kick)
    return st


def all_kickout_systems(stations: dict, kick: set[int]) -> set[int]:
    return {int(sid) for sid, rows in stations.items() if rows and all(t in kick for _s, t in rows)}


async def import_stations() -> int:
    """Read every NPC station and its type from the static data; mark systems whose every
    station kicks out. Returns how many kick-out stations were found."""
    import httpx
    with session_scope() as db:
        jump._set_json(db, STATUS_KEY, {"state": "running"})
        db.commit()
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            r = await client.get(jump.SDE_LATEST_URL, headers={"User-Agent": "conserve-mass-ops"})
            r.raise_for_status()
        build = next((json.loads(x).get("buildNumber") for x in r.text.splitlines()
                      if x.strip() and json.loads(x).get("_key") == "sde"), None)
        if not build:
            raise ValueError("no static data build number")
        raw = await jump.fetch_zip_member(jump.SDE_ZIP_URL.format(build=build), SDE_STATIONS)
        stations = parse_stations(raw.decode("utf-8"))
        type_ids = sorted({t for rows in stations.values() for _s, t in rows})
        names: dict[int, str] = {}
        for i in range(0, len(type_ids), 900):
            for row in await esi.post("/universe/names", type_ids[i:i + 900]) or []:
                names[int(row["id"])] = row["name"]
        with session_scope() as db:
            jump._set_json(db, STATIONS_KEY, {str(k): v for k, v in stations.items()})
            jump._set_json(db, TYPES_KEY, {str(k): v for k, v in names.items()})
            kick = kickout_types(db)
            from app.services.hauling_v2.planner import KICKOUT_KEY
            marked = set(jump._get_json(db, KICKOUT_KEY, []) or []) | all_kickout_systems(stations, kick)
            jump._set_json(db, KICKOUT_KEY, sorted(marked))
            jump._GRAPHS.clear()
            n = sum(1 for rows in stations.values() for _s, t in rows if t in kick)
            jump._set_json(db, STATUS_KEY, {"state": "done", "build": build, "finished": utcnow().isoformat()})
            db.commit()
        return n
    except Exception as e:  # noqa: BLE001 — shown in Setup
        log.exception("Kick-out station import failed")
        with session_scope() as db:
            jump._set_json(db, STATUS_KEY, {"state": "failed", "error": str(e)[:200]})
            db.commit()
        return 0


def in_system(db: Session, system_id: int) -> dict:
    """{'kick': [station ids], 'safe': count, 'total': count} for one system."""
    rows = (jump._get_json(db, STATIONS_KEY, {}) or {}).get(str(system_id)) or []
    kick = kickout_types(db)
    bad = [s for s, t in rows if t in kick]
    return {"kick": bad, "safe": len(rows) - len(bad), "total": len(rows)}


async def names_for(db: Session, station_ids: list[int]) -> dict[int, str]:
    """Station names (cached for good; fetched from ESI the first time a route needs one)."""
    known = {int(k): v for k, v in (jump._get_json(db, NAMES_KEY, {}) or {}).items()}
    todo = [s for s in station_ids if s not in known]
    for sid in todo[:20]:
        try:
            info = await esi.get(f"/universe/stations/{sid}")
            if info and info.get("name"):
                known[sid] = info["name"]
        except Exception as e:  # noqa: BLE001 — an unnamed station still shows as one
            log.info("Station %s name not loaded: %s", sid, e)
    if todo:
        jump._set_json(db, NAMES_KEY, {str(k): v for k, v in known.items()})
        db.commit()
    return {s: known.get(s, f"Station {s}") for s in station_ids}
