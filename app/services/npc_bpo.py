"""Where to buy a Tech I blueprint original from an NPC: the nearest NPC-seeded sell order.

NPC-seeded market orders run for a year, player orders for at most 90 days, so a sell order
with a duration over 91 days is an NPC's. Regions are searched nearest first (by stargate
jumps from home); results are kept for a few hours so the page doesn't keep asking CCP."""
import asyncio
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.esi import client as esi
from app.models import Location
from app.models.jump import MapSystem
from app.services import jump

NPC_MIN_DURATION = 91
REGIONS_TO_SEARCH = 40      # nearest regions looked at, in batches (stops at the first that has one)
BATCH = 5
KEEP = 6 * 3600
_cache: dict[tuple[int, int], tuple[float, dict]] = {}


def home_system(db: Session) -> MapSystem | None:
    """The first manufacturing hub, which is where you build and haul from."""
    from app.services import mfg
    hubs = mfg.hub_systems(db)
    return hubs[0] if hubs else None


def _regions_by_distance(db: Session, dist: dict[int, int]) -> list[tuple[int, str, int]]:
    best: dict[int, tuple[str, int]] = {}
    for sid, rid, rname in db.execute(select(MapSystem.system_id, MapSystem.region_id, MapSystem.region_name)):
        if rid is None or sid not in dist:
            continue
        if rid not in best or dist[sid] < best[rid][1]:
            best[rid] = (rname or str(rid), dist[sid])
    return sorted(((rid, n, d) for rid, (n, d) in best.items()), key=lambda r: r[2])


async def _region_orders(region_id: int, type_id: int) -> list[dict]:
    try:
        rows = await esi.get(f"/markets/{region_id}/orders/", params={"order_type": "sell", "type_id": type_id})
    except esi.EsiError:
        return []
    return [r for r in rows or [] if not r.get("is_buy_order") and r.get("duration", 0) > NPC_MIN_DURATION]


async def offers(db_factory, bp_type_id: int) -> dict:
    """{'home', 'offers': [{system, region, jumps, price, station, volume}], 'note'}."""
    with db_factory() as db:
        home = home_system(db)
        if home is None:
            return {"home": None, "offers": [], "note": "No manufacturing hub is set, so there is nothing to measure distance from."}
        hit = _cache.get((bp_type_id, home.system_id))
        if hit and time.time() - hit[0] < KEEP:
            return hit[1]
        dist = jump.gate_distances(db, home.system_id, limit=150)
        if not dist:
            return {"home": home.name, "offers": [], "note": "Download the gate map on the Jump Planner first, so distances can be worked out."}
        regions = _regions_by_distance(db, dist)[:REGIONS_TO_SEARCH]
    found: list[dict] = []
    for i in range(0, len(regions), BATCH):
        chunk = regions[i:i + BATCH]
        got = await asyncio.gather(*(_region_orders(rid, bp_type_id) for rid, _n, _d in chunk))
        for (rid, rname, _d), orders in zip(chunk, got):
            for o in orders:
                found.append({**o, "_region": rname})
        if found:
            break                      # nearest regions first: no need to look further out
    out = []
    with db_factory() as db:
        names = {x.location_id: x.name for x in db.scalars(select(Location).where(Location.location_id.in_({o["location_id"] for o in found} or {0})))}
        sysn = {m.system_id: m.name for m in db.scalars(select(MapSystem).where(MapSystem.system_id.in_({o["system_id"] for o in found} or {0})))}
    for o in found:
        j = dist.get(o["system_id"])
        out.append({"system": sysn.get(o["system_id"], str(o["system_id"])), "region": o["_region"], "jumps": j,
                    "price": o["price"], "volume": o.get("volume_remain", 0),
                    "station": names.get(o["location_id"]) or f"Station {o['location_id']}"})
    out.sort(key=lambda r: (r["jumps"] if r["jumps"] is not None else 999, r["price"]))
    result = {"home": home.name, "offers": out[:4],
              "note": "" if out else f"No NPC is selling this within the {len(regions)} regions nearest {home.name}. It may be a blueprint NPCs never sell."}
    _cache[(bp_type_id, home.system_id)] = (time.time(), result)
    return result
