import pytest
"""Bulk hauling jobs: item-exchange contracts assigned to the corp."""
import asyncio
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_contract_sync import CORP, raw_contract
from tests.test_db_locking import seeded  # noqa: F401 (fixture)

ISSUER = 90000777
LY = 9_460_730_472_580_800


def _iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def bulk_raw(cid, loc, minutes_ago=30, status="outstanding", issuer=ISSUER, **over):
    now = datetime.now(timezone.utc)
    fields = dict(contract_id=cid, type="item_exchange", status=status, issuer_id=issuer,
                  start_location_id=loc, end_location_id=loc, price=0.0, reward=0.0,
                  collateral=0.0, volume=50_000.0, days_to_complete=0, title="C-N",
                  date_issued=_iso(now - timedelta(minutes=minutes_ago)))
    fields.update(over)
    return raw_contract(**fields)


def _map(db):
    """Two hubs and two pickup systems: P1 is near C-N4OD, P2 near AC2E-3."""
    from app.models import Location, MapSystem
    for sid, name, x in ((1, "AC2E-3", 0), (2, "C-N4OD", 10), (11, "LJ-TZW", 12), (12, "Y-2ANO", 1)):
        db.add(MapSystem(system_id=sid, name=name, constellation_id=1, region_id=1,
                         region_name="Fountain", security=-0.2, x=x * LY, y=0.0, z=0.0))
    for loc, sid, name in ((5001, 11, "LJ-TZW - Keepstar"), (5002, 12, "Y-2ANO - Fortizar")):
        db.add(Location(location_id=loc, kind="structure", name=name, system_id=sid,
                        system_name=name.split(" ")[0]))
    db.commit()


REQUESTER = "Small Industries Services"


def _store(db, rows, authorize=True):
    """Store contracts; the test requester is named and on the authorized list."""
    from app.models import Customer
    from app.services import bulk
    from app.services.contract_sync import store_batch
    out = store_batch(db, CORP, rows, {})
    cust = db.get(Customer, ISSUER)
    if cust is not None and not cust.name:
        cust.name = REQUESTER
    if authorize:
        bulk.save_requesters(db, REQUESTER)
    db.commit()
    return out


def test_many_bulk_contracts_are_not_spam_and_send_no_courier_alerts(db):
    from app.models import Customer, Notification
    rows = [bulk_raw(2000 + i, 5001) for i in range(14)]
    _store(db, rows)
    cust = db.get(Customer, ISSUER)
    assert not cust.muted                                   # 14 at once is normal for bulk
    kinds = set(db.scalars(select(Notification.kind)))
    assert not kinds & {"new_contract", "spam_detected"}


def test_grouping_by_issuer_within_two_hours(db):
    from app.models import BulkJob, Contract
    from app.services import bulk
    _store(db, [bulk_raw(1, 5001, 10), bulk_raw(2, 5002, 90),        # same job (80 min apart)
                bulk_raw(3, 5001, 400),                              # 5h earlier: its own job
                bulk_raw(4, 5001, 20, issuer=90000888)])             # someone else
    bulk.assign_jobs(db, list(db.scalars(select(Contract))))
    db.commit()
    jobs = db.scalars(select(BulkJob)).all()
    sizes = sorted(len(j.contracts) for j in jobs)
    assert sizes == [1, 1, 2]
    two = next(j for j in jobs if len(j.contracts) == 2)
    assert {c.contract_id for c in two.contracts} == {1, 2} and two.price_mode == "after"


def test_after_sync_reads_items_values_them_picks_hub_and_notifies(db, monkeypatch):
    from app.esi import client as esi
    from app.models import BulkJob, Contract, ContractItem, Notification
    from app.services import bulk, prefs, prices
    _map(db)
    prefs.save(db, {"kind_bulk_job": "1"})
    db.commit()
    _store(db, [bulk_raw(1, 5001, 30, status="finished"), bulk_raw(2, 5001, 20),
                bulk_raw(3, 5002, 25)])

    async def get(path, token=None, params=None):
        cid = int(path.rstrip("/").split("/")[-2])
        return [{"record_id": cid * 10 + 1, "type_id": 34, "quantity": 1_000_000, "is_included": True},
                {"record_id": cid * 10 + 2, "type_id": 23919, "quantity": 1, "raw_quantity": -2,
                 "is_included": True}]

    async def fuzz(type_ids):
        return {34: (4.0, 4.5), 23919: (2e9, 2.1e9)}

    async def names(db, ids):
        return {}
    monkeypatch.setattr(esi, "get", get)
    monkeypatch.setattr(prices, "_fuzzwork", fuzz)
    monkeypatch.setattr(bulk.resolver, "resolve_names", names)
    asyncio.run(bulk.after_sync(CORP, "tok"))

    db.expire_all()
    assert db.query(ContractItem).count() == 6
    c1 = db.get(Contract, 1)
    assert c1.value_isk == 4_000_000                     # the blueprint copy counts as 0
    job = db.scalars(select(BulkJob)).one()
    assert job.status == "accepted"                      # contract 1 is in our hands
    # 100k m3 picked up at LJ-TZW (2 LY from C-N4OD) vs 50k at Y-2ANO (1 LY from AC2E-3).
    assert job.dest_system_id == 2
    assert job.exposure_isk == 4_000_000                 # only the accepted contract
    note = db.scalars(select(Notification).where(Notification.kind == "bulk_job")).one()
    assert "3 contracts" in note.line and "price after" in note.line
    # Its goods aren't ours: Materials must not count them.
    assert bulk.reserved_quantities(db) == {34: 1_000_000, 23919: 1}


def test_materials_leave_out_goods_from_open_bulk_jobs(db):
    from app.models import Asset, Contract, ContractItem, TypeInfo
    from app.services import bulk
    from app.services.assets import material_lines
    _store(db, [bulk_raw(1, 5001, 30, status="finished")])
    db.add(ContractItem(record_id=1, contract_id=1, type_id=34, quantity=600, is_included=True))
    db.add(TypeInfo(type_id=34, name="Tritanium", group_id=18, category_id=4))
    db.add(Asset(item_id=1, owner_type="corporation", owner_id=CORP, type_id=34, quantity=1000,
                 location_id=5001, location_flag="CorpSAG1", site_id=5001))
    bulk.assign_jobs(db, list(db.scalars(select(Contract))))
    db.commit()
    _sections, every = material_lines(db, "all")
    trit = next(ln for ln in every if ln.type_id == 34)
    assert trit.quantity == 400                     # 1,000 held - 600 someone else's


def test_bulk_pages_and_editing(client, seeded):
    from app.models import BulkJob, Contract
    from app.services import bulk
    _map(seeded)
    _store(seeded, [bulk_raw(1, 5001, 30), bulk_raw(2, 5002, 20, reward=500_000_000.0)])
    bulk.assign_jobs(seeded, list(seeded.scalars(select(Contract))))
    seeded.commit()
    job = seeded.scalars(select(BulkJob)).one()

    html = client.get("/contracts").text
    assert "<h1>Hauls</h1>" in html and ">Couriers</a>" in html and "Bulk jobs" in html
    assert f"/contracts/bulk/{job.id}" in html and job.code in html   # bulk jobs listed with couriers
    assert client.get("/contracts/bulk", follow_redirects=False).status_code == 303
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "LJ-TZW" in page and "Y-2ANO" in page and "C-N4OD" in page and job.code in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = client.post(f"/contracts/bulk/{job.id}", data={
        "csrf": csrf, "status": "delivered", "dest": "1", "agreed": "", "collateral": "40b",
        "title": "Small Industries Nov", "notes": ""}, follow_redirects=False)
    assert r.status_code == 303
    seeded.expire_all()
    job = seeded.get(BulkJob, job.id)
    assert (job.status, job.dest_system_id, job.dest_override) == ("delivered", 1, True)
    assert job.return_collateral_isk == 40e9 and job.delivered_at and job.exposure_isk == 0


def test_isk_text():
    from app.web.routes.bulk import _isk
    assert _isk("1.8b") == 1.8e9 and _isk("250m") == 250e6 and _isk("12,500,000") == 12.5e6
    assert _isk("") is None and _isk("abc") is None


def test_fuzzwork_parsing():
    from app.services.prices import parse_fuzzwork
    data = {"34": {"buy": {"percentile": "4.10", "max": "4.20"}, "sell": {"percentile": "4.5"}},
            "35": {"buy": {"percentile": "0", "max": "9.9"}, "sell": {}}, "x": {}}
    assert parse_fuzzwork(data) == {34: (4.1, 4.5), 35: (9.9, None)}


def test_exposure_and_hauled_across_couriers_and_bulk(client, seeded):
    from app.models import BulkJob, Contract
    from app.services import bulk, exposure
    from app.db import utcnow
    now = datetime.now(timezone.utc)
    # A courier in transit (3B collateral) and one delivered (2B).
    _store(seeded, [raw_contract(contract_id=10, status="in_progress", collateral=3e9,
                                 date_accepted=_iso(now - timedelta(hours=5))),
                    raw_contract(contract_id=11, status="finished", collateral=2e9,
                                 date_accepted=_iso(now - timedelta(days=2)),
                                 date_completed=_iso(now - timedelta(days=1)))])
    # A bulk job: one contract accepted (goods worth 40B in our hands), one still outstanding.
    _store(seeded, [bulk_raw(1, 5001, 30, status="finished",
                             date_completed=_iso(now - timedelta(minutes=20))),
                    bulk_raw(2, 5001, 25)])
    bulk.assign_jobs(seeded, list(seeded.scalars(select(Contract).where(
        Contract.type == "item_exchange"))))
    seeded.get(Contract, 1).value_isk = 40e9
    seeded.get(Contract, 2).value_isk = 5e9
    seeded.commit()
    e = exposure.summary(seeded, utcnow())
    assert e.now == 43e9 and e.couriers == 1 and e.jobs == 1
    assert e.hauled_all == 2e9
    assert e.daily[-1]["isk"] == 43e9
    per = exposure.per_customer(seeded)[ISSUER]
    assert per["exposure"] == 40e9 and per["bulk_jobs"] == 1

    # Deliver the job with a 45B return collateral: exposure drops, hauled grows by it.
    job = seeded.scalars(select(BulkJob)).one()
    job.status, job.delivered_at, job.return_collateral_isk = "delivered", utcnow(), 45e9
    seeded.commit()
    e = exposure.summary(seeded, utcnow())
    assert e.now == 3e9 and e.hauled_all == 47e9

    dash = client.get("/hauling").text
    assert "In transit · exposure now" in dash and "Collateral / value moved" in dash and "exp-bar" in dash
    assert "/hauling/revenue" in dash and "all time" in dash
    for what in ("exposure", "delivered", "moved", "collateral"):
        assert f"/hauling/breakdown?what={what}" in dash
    # Drill-downs: what each number is made of.
    page = client.get("/hauling/breakdown?what=exposure").text
    assert "/contracts/10" in page and "3.00B" in page and "/contracts/11" not in page
    page = client.get("/hauling/breakdown?what=collateral&period=all").text
    assert "/contracts/11" in page and "/contracts/bulk/" in page and "47.00B" in page
    page = client.get("/hauling/breakdown?what=moved").text
    assert "/contracts/11" in page
    cust = client.get(f"/customers/{ISSUER}").text
    assert "Bulk jobs" in cust and "Collateral hauled" in cust
    lst = client.get("/customers").text            # bulk-only customer is listed
    assert f"/customers/{ISSUER}" in lst and "In hand now" in lst


def test_only_real_haul_requests_become_jobs_and_dead_jobs_close(db, monkeypatch):
    """Earlier every item exchange became a job: deleted/expired ones, members' donations
    to the corp, and buyback-style contracts the corp pays for. Now only 0-ISK requests
    from outside the corp count, and jobs whose contracts all went away close."""
    from app.esi import client as esi
    from app.models import BulkJob, Contract
    from app.services import bulk
    now = datetime.now(timezone.utc)
    _store(db, [bulk_raw(1, 5001, 30),                                     # real request
                bulk_raw(2, 5001, 30, issuer=90000901, issuer_corporation_id=CORP),  # member
                bulk_raw(3, 5001, 30, issuer=90000902, price=5e8),          # corp buys
                bulk_raw(4, 5001, 30, issuer=90000903, status="deleted"),   # withdrawn
                bulk_raw(5, 5001, 30, issuer=90000904,                       # expired
                         date_expired=_iso(now - timedelta(hours=1)))])

    async def get(path, token=None, params=None):
        return []
    monkeypatch.setattr(esi, "get", get)
    from app.models import Customer
    for cid in (90000903, 90000904):
        db.get(Customer, cid).corporation_name = "Gotime Industries"
    bulk.save_requesters(db, f"{REQUESTER}\nGotime Industries")
    db.commit()
    # Simulate an older version having grouped everything into jobs.
    bulk.assign_jobs(db, list(db.scalars(select(Contract))))
    db.commit()
    asyncio.run(bulk.after_sync(CORP, "tok"))
    db.expire_all()
    jobs = {j.issuer_id: j for j in db.scalars(select(BulkJob))}
    assert set(jobs) == {ISSUER, 90000903, 90000904}       # member + buyback dropped
    assert jobs[ISSUER].status == "new"
    assert jobs[90000903].status == "closed" and jobs[90000904].status == "closed"
    assert jobs[90000904].live == [] and len(jobs[90000904].withdrawn) == 1


def test_dashboard_counts_bulk_work_and_new_sticker(client, seeded):
    from app.models import Contract
    from app.services import bulk
    _map(seeded)
    _store(seeded, [bulk_raw(1, 5001, 30), bulk_raw(2, 5002, 20)])
    bulk.assign_jobs(seeded, list(seeded.scalars(select(Contract))))
    seeded.commit()
    dash = client.get("/hauling").text
    assert "2 bulk</a>" in dash and "<h2>Bulk jobs" in dash and "1 new" in dash
    assert "open courier contracts hidden" not in dash      # not a blocked-issuer count
    assert "exp-y" in dash and "today" in dash and "info-dot" in dash
    tabs = client.get("/contracts").text
    assert "Waiting to accept" in tabs


def test_warning_window_is_set_on_the_notifications_page(client, seeded):
    from app.services import prefs
    page = client.get("/settings/notifications").text
    assert "EXPIRY_WARNING_HOURS" not in page and 'name="expiry_hours"' in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    client.post("/settings/notifications", data={"csrf": csrf, "expiry_hours": "36"})
    prefs.invalidate()
    assert prefs.expiry_hours(seeded) == 36



def test_only_authorized_requesters_market_sales_are_not_returns_and_no_retry_loop(db, monkeypatch):
    """Your haulers' hand-offs and anyone not on the list never become jobs; a market sale
    to a requester isn't a 'return'; a contract ESI has no items for is asked about once."""
    from app.esi import client as esi
    from app.models import BulkJob, Contract, Customer, Notification
    from app.services import bulk, prefs
    prefs.save(db, {"kind_bulk_job": "1"})
    now = datetime.now(timezone.utc)
    _store(db, [bulk_raw(1, 5001, 30),                                   # Small Industries
                bulk_raw(2, 5001, 30, issuer=91000001),                  # a hauler alt
                bulk_raw(3, 5001, 30, issuer=91000002, status="finished")])  # anyone else
    db.get(Customer, 91000001).name = "Nyxx Cesaille"
    db.commit()
    calls = []

    async def get(path, token=None, params=None):
        calls.append(path)
        raise esi.EsiError(404, '{"error":"Contract not found!"}')
    monkeypatch.setattr(esi, "get", get)
    asyncio.run(bulk.after_sync(CORP, "tok"))
    asyncio.run(bulk.after_sync(CORP, "tok"))
    assert calls == ["/corporations/98000001/contracts/1/items"]      # once, then remembered
    jobs = db.scalars(select(BulkJob)).all()
    assert [j.issuer_id for j in jobs] == [ISSUER]
    # A job with contracts still to accept, issued now: one alert.
    assert db.scalars(select(Notification).where(Notification.kind == "bulk_job")).all()

    # A market sale to Small Industries while nothing is in our hands: not a return.
    sale = {"contract_id": 900, "type": "item_exchange", "status": "finished", "price": 9e9,
            "issuer_id": 2112000001, "issuer_corporation_id": CORP, "for_corporation": True,
            "assignee_id": ISSUER, "date_issued": _iso(now), "date_completed": _iso(now)}
    assert bulk.match_returns(db, CORP, [sale]) == 0
    db.commit()
    job = db.scalars(select(BulkJob)).one()
    assert job.status == "new" and job.paid_at is None and job.earned_isk == 0

    # Remove the requester: their job goes, with its earnings and collateral.
    bulk.save_requesters(db, "Gotime Industries")
    db.commit()
    asyncio.run(bulk.after_sync(CORP, "tok"))
    assert db.scalars(select(BulkJob)).all() == []


def test_old_jobs_do_not_alert(db, monkeypatch):
    from app.esi import client as esi
    from app.models import Notification
    from app.services import bulk, prefs
    prefs.save(db, {"kind_bulk_job": "1"})
    _store(db, [bulk_raw(1, 5001, 60 * 24 * 5, status="finished")])    # 5 days old, accepted

    async def get(path, token=None, params=None):
        return []
    monkeypatch.setattr(esi, "get", get)
    asyncio.run(bulk.after_sync(CORP, "tok"))
    assert not db.scalars(select(Notification).where(Notification.kind == "bulk_job")).all()


def test_requesters_are_saved_from_the_page(client, seeded):
    from app.services import bulk
    page = client.get("/contracts?kind=bulk").text
    assert "Bulk intake settings" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = client.post("/contracts/bulk/requesters", data={"csrf": csrf,
                    "names": "Small Industries Services\ngotime industries\nGotime Industries"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert bulk.requesters(seeded) == ["Small Industries Services", "gotime industries"]


GOTIME_CORP = 98700010


def _gotime_job(db, monkeypatch):
    """A Gotime Industries job, accepted on Nov 12; items endpoint returns nothing."""
    from app.esi import client as esi
    from app.models import Customer
    from app.services import bulk
    _store(db, [bulk_raw(1, 5001, 60 * 24 * 16, status="finished", issuer=90000555,
                         issuer_corporation_id=GOTIME_CORP,
                         date_completed="2026-11-12T04:30:00Z")], authorize=False)
    cust = db.get(Customer, 90000555)
    cust.name, cust.corporation_id, cust.corporation_name = "Gotime 3", GOTIME_CORP, "Gotime Industries"
    bulk.save_requesters(db, "Gotime Industries")
    db.commit()

    async def get(path, token=None, params=None):
        return []
    monkeypatch.setattr(esi, "get", get)


def _ret(cid, assignee, status="finished", price=0.0):
    return {"contract_id": cid, "type": "item_exchange", "status": status, "price": price,
            "issuer_id": 2112000001, "issuer_corporation_id": CORP, "for_corporation": True,
            "assignee_id": assignee, "date_issued": "2026-11-12T04:37:00Z",
            "date_completed": "2026-11-12T04:37:00Z" if status == "finished" else None}


def test_similar_items_back_to_the_requester_are_not_linked_any_more(db, monkeypatch):
    """The 29 Nov bug: a corp contract to the requester with similar items was taken as
    the job's return. Automatic linking is off now; phase 2 links by job code."""
    from app.models import BulkJob
    from app.services import bulk
    _gotime_job(db, monkeypatch)
    bulk.remember_issued(db, CORP, [_ret(4242, GOTIME_CORP)])
    db.commit()
    asyncio.run(bulk.after_sync(CORP, "tok"))
    job = db.scalars(select(BulkJob)).one()
    assert job.return_contract_id is None and job.status != "delivered" and job.code


@pytest.mark.skip(reason="automatic return linking is off; phase 2 links by job code")
def test_return_to_the_requesters_corp_marks_the_job_delivered(db, monkeypatch):
    """As in game: issued by Conserve Mass, Private to Gotime Industries, accepted by
    Zero gotime 10 (another Gotime character), 0 ISK."""
    from app.models import BulkJob
    from app.services import bulk
    _gotime_job(db, monkeypatch)
    bulk.remember_issued(db, CORP, [_ret(4242, GOTIME_CORP)])
    db.commit()
    asyncio.run(bulk.after_sync(CORP, "tok"))
    job = db.scalars(select(BulkJob)).one()
    assert (job.status, job.return_contract_id, job.return_status) == ("delivered", 4242, "finished")
    assert job.paid_at is None                       # 0 ISK return: delivered, not paid


@pytest.mark.skip(reason="automatic return linking is off; phase 2 links by job code")
def test_return_to_another_character_in_the_requesters_corp(db, monkeypatch):
    from app.esi import client as esi
    from app.models import BulkJob
    from app.services import bulk
    _gotime_job(db, monkeypatch)

    async def post(path, json, token=None):
        assert path == "/characters/affiliation"
        return [{"character_id": 95000010, "corporation_id": GOTIME_CORP}]
    monkeypatch.setattr(esi, "post", post)
    bulk.remember_issued(db, CORP, [_ret(4243, 95000010, price=750e6)])   # to Zero gotime 10
    db.commit()
    asyncio.run(bulk.after_sync(CORP, "tok"))
    job = db.scalars(select(BulkJob)).one()
    assert job.status == "delivered" and job.paid_at and job.earned_isk == 750e6


@pytest.mark.skip(reason="return links are rebuilt in phase 2 (job codes)")
def test_return_contract_linked_by_hand(client, seeded, monkeypatch):
    from app.models import BulkJob
    from app.services import bulk
    _gotime_job(seeded, monkeypatch)
    asyncio.run(bulk.after_sync(CORP, "tok"))
    bulk.remember_issued(seeded, CORP, [_ret(5000, 123456789)])            # unrelated recipient
    seeded.commit()
    job = seeded.scalars(select(BulkJob)).one()
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "Return contract #" in page and ">completed</span>" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    client.post(f"/contracts/bulk/{job.id}", data={"csrf": csrf, "status": job.status, "dest": "auto",
                                                   "agreed": "", "collateral": "", "title": "",
                                                   "notes": "", "return_id": "#5000"})
    seeded.expire_all()
    job = seeded.get(BulkJob, job.id)
    assert (job.return_contract_id, job.return_status, job.status) == (5000, "finished", "delivered")


@pytest.mark.skip(reason="automatic return linking is off; phase 2 links by job code")
def test_upfront_job_earns_at_acceptance_and_zero_isk_return_delivers(db, monkeypatch):
    """Gotime: 100M reward on the contract, hauled, returned for 0 ISK. The 100M counts
    (when accepted) and the job is delivered."""
    from app.models import BulkJob, Contract
    from app.services import bulk, home, revenue
    _gotime_job(db, monkeypatch)
    db.get(Contract, 1).reward_isk = 100e6
    db.commit()
    asyncio.run(bulk.after_sync(CORP, "tok"))
    since = datetime(2026, 11, 1, tzinfo=timezone.utc)
    assert home.bulk_earnings(db, since) == [(datetime(2026, 11, 12, 4, 30, tzinfo=timezone.utc), 100e6)]
    bulk.remember_issued(db, CORP, [_ret(4242, GOTIME_CORP)])
    db.commit()
    asyncio.run(bulk.after_sync(CORP, "tok"))
    job = db.scalars(select(BulkJob)).one()
    assert job.status == "delivered" and job.earned_isk == 100e6
    rows = revenue.lines(db, since)
    assert [(r.kind, r.isk) for r in rows] == [("upfront", 100e6)]
    assert revenue.moved(db)[0] == job.m3


def _sis_job_with_items(db, monkeypatch, return_items):
    """A Small Industries job (accepted) holding Tritanium + Pyerite; our contracts' items
    come from return_items."""
    from app.esi import client as esi
    from app.services import bulk
    _store(db, [bulk_raw(1, 5001, 60 * 24 * 3, status="finished",
                         date_completed=_iso(datetime.now(timezone.utc) - timedelta(days=3)))])

    async def get(path, token=None, params=None):
        if path.endswith("/contracts/1/items"):
            return [{"record_id": 1, "type_id": 34, "quantity": 1000, "is_included": True},
                    {"record_id": 2, "type_id": 35, "quantity": 500, "is_included": True}]
        cid = int(path.split("/")[-2])
        return [{"record_id": 9, "type_id": t, "quantity": 1, "is_included": True}
                for t in return_items.get(cid, [])]
    monkeypatch.setattr(esi, "get", get)

    async def post(path, json, token=None):
        return []
    monkeypatch.setattr(esi, "post", post)

    async def ensure(ids):
        return None
    monkeypatch.setattr(bulk.prices, "ensure", ensure)

    async def names(db, ids):
        return None
    monkeypatch.setattr(bulk.resolver, "resolve_names", names)
    asyncio.run(bulk.after_sync(CORP, "tok"))


@pytest.mark.skip(reason="automatic return linking is off; phase 2 links by job code")
def test_return_must_carry_the_jobs_goods(db, monkeypatch):
    """A sale of other items to Small Industries isn't the job's return; the item exchange
    carrying the job's goods is, and its price is what we earned."""
    from app.models import BulkJob
    from app.services import bulk
    now = datetime.now(timezone.utc)
    _sis_job_with_items(db, monkeypatch, {800: [99999], 801: [34, 35]})
    job = db.scalars(select(BulkJob)).one()
    assert job.status == "accepted"
    sale = dict(_ret(800, ISSUER, price=2e9), date_issued=_iso(now - timedelta(hours=2)),
                date_completed=_iso(now - timedelta(hours=1)))
    back = dict(_ret(801, ISSUER, price=1.5e9), date_issued=_iso(now - timedelta(hours=1)),
                date_completed=_iso(now))
    bulk.remember_issued(db, CORP, [sale, back])
    db.commit()
    asyncio.run(bulk.after_sync(CORP, "tok"))
    db.expire_all()
    job = db.scalars(select(BulkJob)).one()
    assert (job.return_contract_id, job.status, job.earned_isk) == (801, "delivered", 1.5e9)


def test_revenue_page_lists_every_item(client, seeded):
    from app.models import BulkJob, Contract
    from app.services import bulk
    now = datetime.now(timezone.utc)
    _store(seeded, [raw_contract(contract_id=11, status="finished", reward=30e6, collateral=2e9,
                                 date_accepted=_iso(now - timedelta(days=2)),
                                 date_completed=_iso(now - timedelta(days=1)))])
    _store(seeded, [bulk_raw(1, 5001, 60 * 24 * 2, status="finished",
                             date_completed=_iso(now - timedelta(days=2)))])
    bulk.assign_jobs(seeded, list(seeded.scalars(select(Contract).where(
        Contract.type == "item_exchange"))))
    job = seeded.scalars(select(BulkJob)).one()
    job.status, job.delivered_at, job.agreed_reward_isk, job.paid_at = "delivered", now, 2.32e9, now
    seeded.commit()
    page = client.get("/hauling/revenue").text
    assert "Every item counted" in page and "Bulk · paid on return" in page
    assert "2.35B" in page or "2,350,000,000" in page or "2.35b" in page.lower()
    assert client.get("/hauling/revenue?days=0").status_code == 200


def test_affiliation_lookup_skips_non_characters_and_isolates_bad_ids(monkeypatch, db):
    """ESI rejects the whole affiliation request if any id isn't a character."""
    from app.esi import client as esi
    from app.services import bulk
    calls = []

    async def post(path, json, token=None):
        calls.append(list(json))
        if 95000666 in json:
            raise esi.EsiError(400, '{"error":"Invalid character ID"}')
        return [{"character_id": i, "corporation_id": 98700010} for i in json]
    monkeypatch.setattr(esi, "post", post)
    ids = {98700010, 99000001, 95000010, 95000666, 2112000001}
    out = asyncio.run(bulk._affiliations(ids))
    assert all(98_000_000 > i or i >= 2_100_000_000 for c in calls for i in c)   # no corps/alliances
    assert out[95000010] == 98700010 and out[2112000001] == 98700010 and out[95000666] == 0
    n = len(calls)
    asyncio.run(bulk._affiliations(ids))          # all remembered: no more calls
    assert len(calls) == n


def test_job_is_named_after_the_requesters_corporation(client, seeded, monkeypatch):
    from app.models import BulkJob, Customer
    _gotime_job(seeded, monkeypatch)
    asyncio.run(__import__("app.services.bulk", fromlist=["x"]).after_sync(CORP, "tok"))
    job = seeded.scalars(select(BulkJob)).one()
    # Contracted personally: the character's name.
    assert job.requester == "Gotime 3" and "Gotime 3" in client.get("/contracts?kind=bulk").text
    # Contracted on behalf of the corp: the corporation's name, issuer shown as "via".
    import json as _json
    for c in job.contracts:
        c.raw_json = _json.dumps(dict(_json.loads(c.raw_json), for_corporation=True))
    seeded.commit()
    assert job.requester == "Gotime Industries" and job.issuer_name == "Gotime 3"
    assert "Gotime Industries" in client.get("/contracts?kind=bulk").text
    assert "via Gotime 3" in client.get("/contracts?kind=bulk").text
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "<h1>Gotime Industries</h1>" in page and "via Gotime 3" in page


def test_job_stages_follow_the_goods_until_paid():
    from datetime import datetime, timezone

    from app.models import BulkJob, Contract
    from app.services.bulk import contract_stage, job_stage
    t = datetime(2026, 11, 29, tzinfo=timezone.utc)
    mk = lambda cid, st: Contract(contract_id=cid, status=st, type="item_exchange", issuer_id=1,
                                  date_issued=t)
    job = BulkJob(issuer_id=1, corporation_id=1, first_issued_at=t, last_issued_at=t, status="new")
    a, b = mk(1, "outstanding"), mk(2, "outstanding")
    job.contracts = [a, b]
    assert job_stage(job) == "open"
    a.status = b.status = "finished"            # accepted in game: EVE says finished
    job.status = "accepted"
    assert job_stage(job) == "outstanding" and contract_stage(a, job) == "outstanding"
    job.return_contract_id, job.return_status = 99, "outstanding"
    assert job_stage(job) == "contracted"
    job.return_status = "expired"               # they didn't take it: back to outstanding
    assert job_stage(job) == "outstanding"
    job.return_status, job.paid_at, job.status = "finished", t, "delivered"
    assert job_stage(job) == "completed"
    c = mk(3, "outstanding"); job.contracts.append(c)
    assert contract_stage(c, job) == "open"     # one not accepted yet stays open
