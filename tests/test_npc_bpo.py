import asyncio

from app.models import Location
from app.models.industry import Blueprint
from app.models.jump import MapGate, MapSystem
from app.services import invention_scan as scan, jump, npc_bpo


def _sys(db, sid, name, rid, rname):
    db.add(MapSystem(system_id=sid, name=name, constellation_id=1, region_id=rid, region_name=rname,
                     security=0.5, x=0, y=0, z=0))


def test_owned_map_prefers_original(db):
    db.add(Blueprint(item_id=1, owner_type="character", owner_id=1, type_id=10, quantity=-1,
                     material_efficiency=0, time_efficiency=0, runs=-1, location_id=1, location_flag="Hangar"))
    db.add(Blueprint(item_id=2, owner_type="character", owner_id=1, type_id=10, quantity=-2,
                     material_efficiency=0, time_efficiency=0, runs=5, location_id=1, location_flag="Hangar"))
    db.add(Blueprint(item_id=3, owner_type="character", owner_id=1, type_id=11, quantity=-2,
                     material_efficiency=0, time_efficiency=0, runs=5, location_id=1, location_flag="Hangar"))
    db.commit()
    assert scan.owned_map(db) == {10: "BPO", 11: "BPC"}


def test_nearest_npc_original_is_found_by_jumps_and_player_orders_are_ignored(db, monkeypatch):
    # home 1 -- 2 -- 3 ; region A holds 1 and 2, region B holds 3
    for sid, n, rid, rn in ((1, "Home", 100, "Fountain"), (2, "Mid", 100, "Fountain"), (3, "Far", 200, "Delve")):
        _sys(db, sid, n, rid, rn)
    for a, b in ((1, 2), (2, 1), (2, 3), (3, 2)):
        db.add(MapGate(from_id=a, to_id=b))
    db.add(Location(location_id=555, name="Far VII - Market", system_id=3, system_name="Far", kind="station"))
    db.commit()
    jump._ADJ.clear(); npc_bpo._cache.clear()
    home = db.get(MapSystem, 1)
    monkeypatch.setattr(npc_bpo, "home_system", lambda _db: home)
    calls = []

    async def fake_get(path, *, token=None, params=None):
        calls.append(path)
        if "/100/" in path:
            return [{"is_buy_order": False, "duration": 90, "price": 1.0, "system_id": 2, "location_id": 9, "volume_remain": 1}]  # a player
        return [{"is_buy_order": False, "duration": 365, "price": 250_000.0, "system_id": 3, "location_id": 555, "volume_remain": 4},
                {"is_buy_order": False, "duration": 365, "price": 9.0, "system_id": 3, "location_id": 555, "volume_remain": 4, "issued": "x"}]
    monkeypatch.setattr(npc_bpo.esi, "get", fake_get)
    from app.db import session_scope
    res = asyncio.run(npc_bpo.offers(session_scope, 777))
    assert res["offers"][0]["system"] == "Far" and res["offers"][0]["jumps"] == 2 and res["offers"][0]["price"] == 9.0
    assert res["offers"][0]["station"] == "Far VII - Market" and len(res["offers"]) == 2
    asyncio.run(npc_bpo.offers(session_scope, 777))
    assert len(calls) == 2                       # the second look came from the cache


def test_no_gate_map_says_so(db, monkeypatch):
    _sys(db, 1, "Home", 100, "Fountain"); db.commit()
    jump._ADJ.clear(); npc_bpo._cache.clear()
    monkeypatch.setattr(npc_bpo, "home_system", lambda _db: db.get(MapSystem, 1))
    from app.db import session_scope
    res = asyncio.run(npc_bpo.offers(session_scope, 5))
    assert res["offers"] == [] and "gate map" in res["note"]
