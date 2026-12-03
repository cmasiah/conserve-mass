"""Pilots & ships: which jump freighters each pilot can fly and owns (with each hull's
fit), and where the pilot is right now (ESI location + ship, cached by CCP for ~5 s).

Location needs the optional location scopes (esi.sso.LOCATION_SCOPES). Without them the
planner works as before; the pilot card offers a re-link."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import session_scope, utcnow
from app.esi import client as esi
from app.esi import resolver
from app.esi.sso import LOCATION_SCOPES
from app.models import Asset, Character, CharacterSkill, EntityName, Location, MapSystem
from app.services import jump

log = logging.getLogger(__name__)

LIVE_FRESH = timedelta(seconds=20)      # don't ask again sooner (CCP caches 5 s anyway)
IMG = "https://images.evetech.net/types/{}/render?size=128"


def live_key(cid: int) -> str:
    return f"jump:live:{cid}"


def has_location_scope(char: Character | None) -> bool:
    return bool(char and char.token and char.token.is_valid
                and set(LOCATION_SCOPES[:2]) <= char.token.scope_set)


def live(db: Session, cid: int) -> dict | None:
    """Last known location of a pilot: {system, system_id, place, ship, ship_type_id,
    ship_item_id, in_jf, online, at}."""
    return jump._get_json(db, live_key(cid), None)


async def refresh_live(character_ids: list[int], force: bool = False) -> None:
    """Ask ESI where each pilot is and what they're flying. Network first, then short writes."""
    jfs: set[int] = set()
    todo = []
    with session_scope() as db:
        jfs = jump.jf_type_ids(db)
        for cid in character_ids:
            char = db.get(Character, cid)
            old = live(db, cid) or {}
            if not has_location_scope(char):
                continue
            at = old.get("at")
            if not force and at and utcnow() - _ts(at) < LIVE_FRESH:
                continue
            todo.append((cid, "esi-location.read_online.v1" in char.token.scope_set))

    async def one(cid: int, online_scope: bool):
        try:
            with session_scope() as db:
                token = await esi.access_token(db, cid)
            loc, ship, onl = await asyncio.gather(
                esi.get(f"/characters/{cid}/location", token=token),
                esi.get(f"/characters/{cid}/ship", token=token),
                esi.get(f"/characters/{cid}/online", token=token) if online_scope
                else asyncio.sleep(0, None))
            return cid, token, loc, ship, onl
        except (esi.EsiError, esi.NoValidToken) as e:
            log.info("Live location for %s failed: %s", cid, e)
            return None

    results = [r for r in await asyncio.gather(*(one(c, o) for c, o in todo)) if r]
    for cid, token, loc, ship, onl in results:
        with session_scope() as db:
            sid = loc.get("solar_system_id")
            ms = db.get(MapSystem, sid) if sid else None
            place_id = loc.get("structure_id") or loc.get("station_id")
            place = None
            if place_id:
                try:
                    pl = await resolver.resolve_location(db, place_id, token, source="jf-live")
                    place = pl.name if pl else None
                except esi.EsiError:
                    pass
            stid = ship.get("ship_type_id")
            await resolver.resolve_names(db, {stid} if stid else set())
            sname = db.scalar(select(EntityName.name).where(EntityName.entity_id == stid)) if stid else None
            jump._set_json(db, live_key(cid), {
                "system_id": sid, "system": ms.name if ms else (str(sid) if sid else None),
                "security": ms.security if ms else None,
                "place": place, "docked": bool(place_id),
                "ship_type_id": stid, "ship": sname, "ship_item_id": ship.get("ship_item_id"),
                "ship_label": ship.get("ship_name"), "in_jf": stid in jfs,
                "online": (onl or {}).get("online") if onl is not None else None,
                "at": utcnow().isoformat()})
            db.commit()


def _ts(v: str):
    from datetime import datetime
    t = datetime.fromisoformat(v)
    return t if t.tzinfo else t.replace(tzinfo=utcnow().tzinfo)


# ------------------------------------------------------------------ hangar

def _skill_ids(db: Session, cid: int) -> dict[int, int]:
    return {sid: lvl for sid, lvl in db.execute(select(
        CharacterSkill.skill_id, CharacterSkill.active_level).where(
        CharacterSkill.character_id == cid)).all()}


def _where(db: Session, a: Asset) -> str:
    loc = db.get(Location, a.site_id) if a.site_id else None
    if loc and loc.name:
        return loc.name
    ms = db.get(MapSystem, a.site_id) if a.site_id else None
    return ms.name if ms else "Unknown location"


def hangar(db: Session, cid: int, picked_item: int | None = None) -> list[dict]:
    """One entry per JF hull type: can this pilot fly it (and what's missing), and the
    hulls of it they own, each with where it is and its low-slot fit."""
    types = jump._get_json(db, "jump:jf_types", {}) or {}
    skills = _skill_ids(db, cid)
    owned = jump.owned_jfs(db, cid)
    now = live(db, cid) or {}
    out = []
    for name, tid in sorted(types.items()):
        base = jump._get_json(db, f"jump:ship:{tid}", None) or {}
        req = {int(k): v for k, v in (base.get("req") or {}).items()}
        names = dict(db.execute(select(EntityName.entity_id, EntityName.name).where(
            EntityName.entity_id.in_(list(req)))).all()) if req else {}
        missing = [(names.get(s, f"skill {s}"), lvl, skills.get(s, 0))
                   for s, lvl in req.items() if skills.get(s, 0) < lvl]
        hulls = []
        for a in (h for h in owned if h.type_id == tid):
            hulls.append({"item_id": a.item_id, "where": _where(db, a),
                          "packaged": not a.is_singleton,
                          "fit": jump.hull_fit(db, a.item_id) if a.is_singleton else None,
                          "flying": now.get("ship_item_id") == a.item_id,
                          "picked": picked_item == a.item_id})
        out.append({"type_id": tid, "name": name, "race": jump.RACE.get(name, ""),
                    "img": IMG.format(tid), "known": bool(req) or bool(base),
                    "can_fly": bool(req) and not missing and bool(skills),
                    "missing": missing, "hulls": hulls})
    return out


def fit_text(fit: dict | None) -> str:
    if not fit:
        return "packaged"
    parts = [f"{fit['economizer']} econ" if fit["economizer"] else "",
             f"{fit['ore']} ORE exp" if fit["ore"] else "",
             f"{fit['t2']} Exp II" if fit["t2"] else ""]
    return " · ".join(p for p in parts if p) or "low slots empty"


# ------------------------------------------------------------------ where the JFs are

def _system_of(db: Session, site_id: int | None) -> MapSystem | None:
    if not site_id:
        return None
    ms = db.get(MapSystem, site_id)
    if ms:
        return ms
    loc = db.get(Location, site_id)
    return db.get(MapSystem, loc.system_id) if loc and loc.system_id else None


def positions(db: Session, profiles) -> dict[int, dict]:
    """Where each pilot's JF is: the system they're flying it in (live), else where the
    picked/automatic hull sits in their assets. {cid: {system_id, system, how}}."""
    out = {}
    for p in profiles:
        lv = live(db, p.character_id) or {}
        if lv.get("in_jf") and lv.get("system_id"):
            out[p.character_id] = {"system_id": lv["system_id"], "system": lv["system"], "how": "flying"}
            continue
        hull = db.get(Asset, p.ship_item_id) if p.ship_item_id else None
        ms = _system_of(db, hull.site_id) if hull else None
        if ms:
            out[p.character_id] = {"system_id": ms.system_id, "system": ms.name, "how": "parked"}
    return out


def positions_label(pos: dict[int, dict]) -> str:
    """"C-N4OD ×3" or "C-N4OD ×2, 1DQ1-A"."""
    counts: dict[str, int] = {}
    for v in pos.values():
        counts[v["system"]] = counts.get(v["system"], 0) + 1
    return ", ".join(f"{n} ×{c}" if c > 1 else n for n, c in counts.items())
