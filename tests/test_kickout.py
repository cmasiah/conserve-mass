"""Kick-out stations from the static data: which station not to dock at."""
import json

from app.services import jump, kickout


def test_kickout_stations_are_named_per_system_and_all_kickout_systems_are_avoided(db):
    text = "\n".join(json.dumps(r) for r in (
        {"_key": 60000001, "solarSystemID": 30000001, "typeID": 1529},     # Minmatar Trade Post: kicks out
        {"_key": 60000002, "solarSystemID": 30000001, "typeID": 1531},     # fine
        {"_key": 60000003, "solarSystemID": 30000001, "typeID": 1531},
        {"_key": 60000004, "solarSystemID": 30000002, "typeID": 1529}))    # only station kicks out
    st = kickout.parse_stations(text)
    assert st[30000001] == [(60000001, 1529), (60000002, 1531), (60000003, 1531)]
    jump._set_json(db, kickout.STATIONS_KEY, {str(k): v for k, v in st.items()})
    jump._set_json(db, kickout.TYPES_KEY, {"1529": "Minmatar Trade Post", "1531": "Caldari Logistics Station"})
    db.commit()
    assert kickout.in_system(db, 30000001) == {"kick": [60000001], "safe": 2, "total": 3}
    assert kickout.all_kickout_systems(st, kickout.kickout_types(db)) == {30000002}
    s = kickout.status(db)
    assert s["stations"] == 4 and s["kickout"] == 2


def test_the_import_reads_the_static_data_and_marks_systems(db, monkeypatch):
    import asyncio

    import httpx
    from app.services.hauling_v2.planner import KICKOUT_KEY

    class Resp:
        text = json.dumps({"_key": "sde", "buildNumber": 123})

        def raise_for_status(self):
            pass

    async def fake_get(self, url, **_kw):
        return Resp()
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    async def member(url, name):
        assert "123" in url and name == kickout.SDE_STATIONS
        return "\n".join(json.dumps(r) for r in ({"_key": 1, "solarSystemID": 7, "typeID": 50},
                                                 {"_key": 2, "solarSystemID": 8, "typeID": 51})).encode()
    monkeypatch.setattr(jump, "fetch_zip_member", member)

    async def names(path, ids, **_kw):
        return [{"id": 50, "name": "Amarr Industrial Station"}, {"id": 51, "name": "Caldari Station"}]
    monkeypatch.setattr(kickout.esi, "post", names)
    jump._set_json(db, KICKOUT_KEY, [99])
    db.commit()
    assert asyncio.run(kickout.import_stations()) == 1
    db.expire_all()
    assert jump._get_json(db, KICKOUT_KEY, []) == [7, 99] and kickout.status(db)["state"] == "done"
