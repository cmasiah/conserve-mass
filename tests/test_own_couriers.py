"""Your own couriers prove which legs of a bulk job are hauled, even when every pickup holds the same item."""
from datetime import timedelta

import pytest

from app.db import utcnow
from tests.test_hauling_v2_center import HOME, _contract, center  # noqa: F401 (fixture)

TRIT, PILOT = 34, 777


def _iso(minutes_ago):
    return (utcnow() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _courier(cid, frm, m3, status="finished", to=104, ago=20, **kw):
    return {"contract_id": cid, "type": "courier", "status": status, "start_location_id": frm, "end_location_id": to, "volume": m3,
            "date_issued": _iso(ago), "issuer_id": PILOT, "issuer_corporation_id": HOME, **kw}


@pytest.fixture()
def trit(center):  # noqa: F811
    """Tritanium from A (300k m³) and B (200k) accepted, D (100k) not yet, all to C-N4OD."""
    db, _job = center
    from app.models import ContractItem, EntityName, Setting
    from app.services import hauls, jump
    from app.services.bulk_plan import VOLUMES_KEY
    db.merge(EntityName(entity_id=TRIT, name="Tritanium", category="inventory_type"))
    jump._set_json(db, VOLUMES_KEY, {str(TRIT): 0.01})
    db.add(Setting(key=f"division:{HOME}:3", value="Hauling"))
    job = None
    for cid, frm, m3, st in ((61, 102, 300_000, "finished"), (62, 103, 200_000, "finished"), (63, 105, 100_000, "outstanding")):
        c = _contract(db, cid, issuer=9007, name="Gotime", corp=5007, kind="item_exchange", frm=frm, volume=m3, status=st, minutes=60)
        db.add(ContractItem(record_id=900 + cid, contract_id=cid, type_id=TRIT, quantity=m3 * 100, is_included=True))
        job = hauls.take_in(db, c, job)
    job.dest_system_id, job.status = 4, "accepted"
    db.commit()
    return db, job


def _fly(db, *rows):
    from app.services import own_couriers
    own_couriers.remember(db, list(rows), HOME, {PILOT})
    db.commit()
    db.expire_all()


def test_a_delivered_leg_is_the_one_flown_not_the_oldest(trit):
    db, job = trit
    from app.services import bulk, hauls, own_couriers
    from app.services.hauling_v2 import board
    # B is flown first, wrapped; nothing ever shows in the Hauling division.
    _fly(db, _courier(1, 103, 150_000), _courier(2, 103, 50_000))
    assert own_couriers.delivered(db, job) == {62: 1.0}
    assert board._contract_left(db, job) == {61: pytest.approx(300_000), 62: 0.0, 63: pytest.approx(100_000)}
    _hub, stops, _p = board._job_stops(db, job)
    assert 3 not in stops and stops[2] == pytest.approx(300_000)               # only A is still planned
    assert {p["system"]: round(p["there_pct"], 3) for p in hauls.pickups(db, job)} == {"A": 0.0, "B": 1.0, "D": 0.0}
    sm = hauls.summary(db, job)
    assert sm["m3_hauled"] == pytest.approx(200_000) and sm["stage"] == "collecting"
    assert bulk.check_arrivals() == 1                                            # and the job is being hauled
    db.expire_all()
    assert job.status == "hauling" and "1/3 HAULED" in board._job_card(db, job)[1]["pills"]


def test_part_of_a_leg_and_the_same_goods_in_the_division_count_once(trit):
    db, job = trit
    from app.models import Asset
    from app.services import hauls
    from app.services.hauling_v2 import board
    _fly(db, _courier(1, 103, 150_000), _courier(2, 103, 50_000, status="in_progress"))
    assert board._contract_left(db, job)[62] == pytest.approx(50_000)
    # The delivered load is unpacked into the Hauling division: still 150k, not taken off A as well.
    db.add(Asset(item_id=880021, owner_type="corporation", owner_id=HOME, type_id=TRIT, quantity=15_000_000,
                 location_id=104, site_id=104, division="CorpSAG3"))
    db.commit()
    left = board._contract_left(db, job)
    assert left[61] == pytest.approx(300_000) and left[62] == pytest.approx(50_000)
    assert hauls.summary(db, job)["m3_hauled"] == pytest.approx(150_000)


def test_only_your_own_couriers_on_that_leg_after_accepting_count(trit):
    db, job = trit
    from app.services import own_couriers
    _fly(db, _courier(1, 103, 200_000, issuer_id=5, issuer_corporation_id=6),       # a customer's
         _courier(2, 103, 200_000, ago=600),                                        # before the goods were yours
         _courier(3, 103, 200_000, to=105),                                         # to somewhere else
         _courier(4, 103, 200_000, status="outstanding"), _courier(5, 103, 200_000, status="failed"))
    assert own_couriers.delivered(db, job) == {}


def test_two_jobs_from_one_station_share_the_loads(trit):
    db, job = trit
    from app.models import ContractItem
    from app.services import hauls, own_couriers
    c = _contract(db, 64, issuer=9008, name="Other", corp=5008, kind="item_exchange", frm=103, volume=80_000, status="finished", minutes=50)
    db.add(ContractItem(record_id=964, contract_id=64, type_id=TRIT, quantity=8_000_000, is_included=True))
    other = hauls.take_in(db, c, None)
    other.dest_system_id = 4
    db.commit()
    _fly(db, _courier(1, 103, 220_000))
    assert own_couriers.delivered(db, job) == {62: 1.0}
    assert own_couriers.delivered(db, other) == {64: pytest.approx(0.25)}


def test_the_job_page_says_which_station_is_delivered(trit, client_for):
    db, job = trit
    _fly(db, _courier(1, 103, 200_000), _courier(2, 102, 150_000))
    page = client_for.get(f"/contracts/bulk/{job.id}").text
    assert ">Delivered</i>" in page and "50% delivered" in page and page.count(">Done?<") == 1       # nothing left to tick at B


@pytest.fixture()
def client_for(trit):
    from fastapi.testclient import TestClient
    from starlette.requests import Request

    from app.main import app

    async def fake_login(request: Request):
        request.session["user"] = {"character_id": 9001, "name": "Owner"}
        return {"ok": True}
    app.add_api_route("/__test/login", fake_login)
    c = TestClient(app)
    c.get("/__test/login")
    try:
        yield c
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/__test/login"]


def test_the_corp_list_is_read_whole_once_for_couriers_already_flown(db, monkeypatch):
    """After the update the list hasn't changed, so ESI would answer "not modified": it's asked afresh once."""
    import asyncio
    from app.models import Corporation, Setting, SyncState
    from app.services import contract_sync, own_couriers
    from tests.test_blueprints_esi import ALL_SCOPES, _add_char
    asked = []
    corp = db.get(Corporation, HOME) or db.query(Corporation).first()
    _add_char(db, PILOT, "Pilot", ALL_SCOPES, corp=HOME)
    db.flush()
    corp.sync_character_id = PILOT
    db.add(SyncState(key=f"corp_contracts:{corp.corporation_id}", etag="old", expires_at=utcnow() + timedelta(minutes=5)))
    db.commit()

    async def token(_db, _cid):
        return "t"

    async def paged(d, key, path, **kw):
        st = d.get(SyncState, key)
        asked.append(st.etag)
        st.etag = "new"
        from app.esi.client import EsiResult
        return EsiResult(data=[_courier(1, 103, 5.0, issuer_corporation_id=corp.corporation_id, assignee_id=1)],
                         not_modified=False, expires_at=None)

    async def nothing(*a, **kw):
        return None
    monkeypatch.setattr(contract_sync.esi, "access_token", token)
    monkeypatch.setattr(contract_sync.esi, "get_cached_paged", paged)
    from app.services import bulk
    monkeypatch.setattr(bulk, "after_sync", nothing)
    asyncio.run(contract_sync.sync_corporation_contracts())
    asyncio.run(contract_sync.sync_corporation_contracts())
    db.expire_all()
    assert asked == [None, "new"] and db.get(Setting, own_couriers.READ_KEY) and "\"contract_id\": 1" in db.get(Setting, own_couriers.KEY).value


def _assets(db, *rows, age=10):
    """(site, units, division, owner type) as the corp's list shows them, made `age` minutes ago."""
    from app.models import Asset, SyncState
    for i, (site, qty, div, kind) in enumerate(rows):
        db.add(Asset(item_id=881000 + i, owner_type=kind, owner_id=HOME if kind == "corporation" else PILOT, type_id=TRIT,
                     quantity=qty, location_id=site, site_id=site, division=div))
    st = db.get(SyncState, f"assetsync:corp:{HOME}") or SyncState(key=f"assetsync:corp:{HOME}")
    st.last_success_at, st.expires_at = utcnow() - timedelta(minutes=age), utcnow() + timedelta(minutes=60 - age)
    db.add(st)
    db.commit()
    db.expire_all()


def test_a_leg_flown_in_the_hold_is_the_one_its_station_is_empty_of(trit):
    """No courier: B's Tritanium was flown loose and put in the Hauling division. A is the older
    contract, but its Tritanium is still sitting there, so B is the leg that's done."""
    db, job = trit
    from app.services import hauls
    from app.services.hauling_v2 import board
    db.get(type(job.live[0]), 61).date_issued -= timedelta(minutes=5)                 # A is the oldest
    _assets(db, (104, 20_000_000, "CorpSAG3", "corporation"), (102, 30_000_000, "CorpSAG3", "corporation"))
    assert board._contract_left(db, job) == {61: pytest.approx(300_000), 62: 0.0, 63: pytest.approx(100_000)}
    assert {p["system"]: round(p["there_pct"], 3) for p in hauls.pickups(db, job)} == {"A": 0.0, "B": 1.0, "D": 0.0}


def test_couriers_and_loose_loads_in_one_job(trit):
    """A by courier (its goods unpacked in the Hauling division too), B in the hold: both done."""
    db, job = trit
    from app.services import hauls
    from app.services.hauling_v2 import board
    _fly(db, _courier(1, 102, 300_000))
    _assets(db, (104, 50_000_000, "CorpSAG3", "corporation"))
    assert board._contract_left(db, job) == {61: 0.0, 62: 0.0, 63: pytest.approx(100_000)}
    assert hauls.summary(db, job)["m3_hauled"] == pytest.approx(500_000)


def test_assets_older_than_the_contract_say_nothing_about_its_station(trit):
    db, job = trit
    from app.services import hauls
    _assets(db, (104, 20_000_000, "CorpSAG3", "corporation"), age=59)
    for c in job.live:
        c.date_completed = utcnow() - timedelta(minutes=30)
    db.commit()
    assert hauls.still_at_pickups(db, job) == {}


def test_assets_are_read_as_soon_as_esi_has_a_new_list(db):
    from app.models import SyncState
    from app.services.assets import due
    now = utcnow()
    for key, ok, exp, err in (("fresh", 30, 30, None), ("ran out", 61, -1, None), ("failed", 5, None, "503"), ("failed long ago", 20, None, "503")):
        db.add(SyncState(key=key, last_attempt_at=now - timedelta(minutes=ok), last_success_at=now - timedelta(minutes=ok), last_error=err,
                         expires_at=now + timedelta(minutes=exp) if exp is not None else None))
    db.commit()
    assert [due(db, k) for k in ("fresh", "ran out", "failed", "failed long ago", "never read")] == [False, True, False, True, True]


def test_two_half_hauled_legs_are_split_as_their_stations_show(trit):
    db, job = trit
    from app.services.hauling_v2 import board
    # 100k of A's 300k and 50k of B's 200k are gone; 150k is in the Hauling division.
    _assets(db, (104, 15_000_000, "CorpSAG3", "corporation"), (102, 20_000_000, "CorpSAG3", "corporation"), (103, 15_000_000, "", "character"))
    left = board._contract_left(db, job)
    assert left[61] == pytest.approx(200_000) and left[62] == pytest.approx(150_000)


def test_a_settled_leg_keeps_its_goods_while_the_next_one_is_in_the_air(trit):
    """As flown: B is hauled in full, A (the older contract, same item) is half lifted, then all
    of it is off the station but not landed. B's Tritanium is never handed to A."""
    db, job = trit
    from app.models import Asset
    from app.services import bulk, hauls
    from app.services.hauling_v2 import board
    db.get(type(job.live[0]), 61).date_issued -= timedelta(minutes=5)
    _assets(db, (104, 20_000_000, "CorpSAG3", "corporation"), (102, 12_000_000, "", "character"))         # 180k of A's 300k in the air
    assert board._contract_left(db, job)[62] == 0.0 and board._contract_left(db, job)[61] == pytest.approx(300_000)
    bulk.check_arrivals()
    db.expire_all()
    assert hauls.settled(db) == {62}
    db.delete(db.get(Asset, 881001))                                                                       # the rest is lifted too
    db.commit()
    db.expire_all()
    assert board._contract_left(db, job) == {61: pytest.approx(300_000), 62: 0.0, 63: pytest.approx(100_000)}
    db.get(Asset, 881000).quantity = 32_000_000                                                            # 120k of A lands
    db.commit()
    db.expire_all()
    assert board._contract_left(db, job)[61] == pytest.approx(180_000)


def test_a_real_job_with_one_leg_in_the_hold_one_by_courier_and_one_half_lifted(trit):
    """495.9M, 255.9M and 178.9M Tritanium from three stations. The second was flown loose into the
    Hauling division, the third landed in the corp's deliveries, the first (oldest) is 186.5M short
    of empty and still in the air: exactly the second and third are done."""
    db, job = trit
    from app.models import Asset
    from app.services import bulk
    from app.services.hauling_v2 import board
    for c, units in zip(sorted(job.live, key=lambda c: c.contract_id), (495_863_293, 255_942_607, 178_937_893)):
        c.volume_m3, c.items[0].quantity, c.status = units / 100, units, "finished"
        c.date_issued = utcnow() - timedelta(minutes=200 - c.contract_id)
    db.commit()
    _assets(db, (104, 255_942_607, "CorpSAG3", "corporation"), (104, 178_937_893, "", "corporation"), (102, 186_529_981, "", "character"))
    db.get(Asset, 881001).location_flag = "CorpDeliveries"
    db.commit()
    assert board._contract_left(db, job) == {61: pytest.approx(4_958_632.93), 62: 0.0, 63: 0.0}
    bulk.check_arrivals()
    db.expire_all()
    assert board._contract_left(db, job) == {61: pytest.approx(4_958_632.93), 62: 0.0, 63: 0.0}


def test_the_amounts_tell_which_of_several_emptied_stations_have_landed(trit):
    """All three stations empty, the smallest load still in the air: what's there is exactly the
    other two, so those are done, though one of them was once taken for the third."""
    db, job = trit
    from app.services import bulk, hauls, jump
    from app.services.hauling_v2 import board
    for c, units in zip(sorted(job.live, key=lambda c: c.contract_id), (75_871_700, 255_942_607, 178_937_893)):
        c.volume_m3, c.items[0].quantity, c.status = units / 100, units, "finished"
        c.date_issued = utcnow() - timedelta(minutes=200 - c.contract_id)             # the one in the air is the oldest
    db.commit()
    jump._set_json(db, hauls.SETTLED_KEY, [61])                                       # credited wrongly before
    _assets(db, (104, 434_880_500, "CorpSAG3", "corporation"))
    assert board._contract_left(db, job) == {61: pytest.approx(758_717), 62: 0.0, 63: 0.0}
    bulk.check_arrivals()
    db.expire_all()
    assert hauls.settled(db) == {62, 63}
