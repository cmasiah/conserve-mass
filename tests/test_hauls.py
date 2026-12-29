"""Hauls redesign, phase 1: intake (20-minute sliding groups, inbox, move / split /
merge / not a haul, regroup), the item ledger, pickups and the Hauls pages."""
from pathlib import Path
import asyncio
import re

from sqlalchemy import select

from tests.test_bulk import ISSUER, _map, _store, bulk_raw
from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_contract_sync import CORP
from tests.test_db_locking import seeded  # noqa: F401 (fixture)
from tests._bulk_jobs import assign_jobs


def _sync(db, monkeypatch, items=None):
    """Run the bulk part of contract sync with ESI stubbed: items per contract id."""
    from app.esi import client as esi
    from app.services import bulk

    async def get(path, token=None, params=None):
        cid = int(path.rstrip("/").split("/")[-2])
        return (items or {}).get(cid, [])

    async def post(path, json, token=None):          # affiliation lookups: nobody known
        return []
    monkeypatch.setattr(esi, "get", get)
    monkeypatch.setattr(esi, "post", post)
    asyncio.run(bulk.after_sync(CORP, "tok"))
    db.expire_all()


def _jobs(db):
    from app.models import BulkJob
    return db.scalars(select(BulkJob).order_by(BulkJob.id)).all()


def _csrf(client):
    return re.search(r'name="csrf" value="([^"]+)"', client.get("/contracts").text).group(1)


def test_a_burst_is_one_job_and_a_20_minute_gap_starts_another(db, monkeypatch):
    _map(db)
    # 14 contracts over 10 minutes (one job), then two more 40 and 41 minutes later.
    rows = [bulk_raw(100 + i, 5001, minutes_ago=120 - i * 0.7) for i in range(14)]
    rows += [bulk_raw(200, 5002, minutes_ago=70), bulk_raw(201, 5002, minutes_ago=69)]
    _store(db, rows)
    _sync(db, monkeypatch)
    jobs = _jobs(db)
    assert [len(j.contracts) for j in jobs] == [14, 2]
    assert all(re.fullmatch(r"[A-Z2-9]{4}-[A-Z2-9]{4}", j.code) and not j.code.startswith("CM") for j in jobs) and jobs[0].code != jobs[1].code


def test_sliding_window_chains_contracts_and_other_requesters_stay_apart(db, monkeypatch):
    _map(db)
    # Each 15 minutes after the last: one job spanning 45 minutes. Another requester: own job.
    _store(db, [bulk_raw(1, 5001, 60), bulk_raw(2, 5001, 45), bulk_raw(3, 5001, 30), bulk_raw(4, 5001, 15)])
    _store(db, [bulk_raw(9, 5002, 40, issuer=90000999)], authorize=False)
    from app.models import Customer
    from app.services import bulk
    db.get(Customer, 90000999).name = "Other Hauler Client"
    bulk.save_requesters(db, "Small Industries Services\nOther Hauler Client")
    db.commit()
    _sync(db, monkeypatch)
    assert sorted(len(j.contracts) for j in _jobs(db)) == [1, 4]


def test_paid_item_exchange_waits_in_the_inbox_until_taken_in(client, seeded, monkeypatch):
    from app.models import Contract
    _map(seeded)
    _store(seeded, [bulk_raw(1, 5001, 30), bulk_raw(2, 5002, 25, price=2_000_000.0)])
    _sync(seeded, monkeypatch)
    assert [len(j.contracts) for j in _jobs(seeded)] == [1]          # the paid one isn't grouped
    page = client.get("/contracts?view=inbox").text
    assert "/hauls/contract/2/take" in page and "asks 2" in page
    csrf = _csrf(client)
    job = _jobs(seeded)[0]
    client.post("/hauls/contract/2/take", data={"csrf": csrf, "target": str(job.id)})
    seeded.expire_all()
    assert seeded.get(Contract, 2).job_id == job.id and seeded.get(Contract, 2).haul_mark == "haul"
    _sync(seeded, monkeypatch)                                     # sync keeps your choice
    assert seeded.get(Contract, 2).job_id == job.id
    assert "/hauls/contract/2/take" not in client.get("/contracts?view=inbox").text


def test_inbox_contract_accepted_in_game_leaves_the_inbox(client, seeded, monkeypatch):
    from app.models import Contract
    _map(seeded)
    _store(seeded, [bulk_raw(1, 5001, 30), bulk_raw(2, 5002, 25, price=2_000_000.0)])
    _sync(seeded, monkeypatch)
    assert "/hauls/contract/2/take" in client.get("/contracts?view=inbox").text
    seeded.get(Contract, 2).status = "finished"
    seeded.commit()
    assert "/hauls/contract/2/take" not in client.get("/contracts?view=inbox").text


def test_split_move_merge_and_not_a_haul(client, seeded, monkeypatch):
    from app.models import BulkJob, Contract
    _map(seeded)
    _store(seeded, [bulk_raw(1, 5001, 30), bulk_raw(2, 5001, 29), bulk_raw(3, 5002, 28)])
    _sync(seeded, monkeypatch)
    csrf = _csrf(client)
    client.post("/hauls/contract/3/move", data={"csrf": csrf, "target": "new"})      # split off
    seeded.expire_all()
    a, b = _jobs(seeded)
    assert len(a.contracts) == 2 and [c.contract_id for c in b.contracts] == [3] and b.code != a.code
    client.post(f"/hauls/{b.id}/merge", data={"csrf": csrf, "into": a.id})          # merge back
    seeded.expire_all()
    assert len(_jobs(seeded)) == 1 and len(seeded.get(BulkJob, a.id).contracts) == 3
    client.post("/hauls/contract/1/not-haul", data={"csrf": csrf})
    seeded.expire_all()
    c1 = seeded.get(Contract, 1)
    assert c1.job_id is None and c1.haul_mark == "not_haul"
    _sync(seeded, monkeypatch)                                     # never grouped again
    assert seeded.get(Contract, 1).job_id is None
    assert "/hauls/contract/1/take" not in client.get("/contracts?view=inbox").text


def test_regroup_rebuilds_open_jobs_with_the_20_minute_rule(client, seeded, monkeypatch):
    """Old jobs were grouped over 2 hours: regroup splits them, keeping the first code."""
    from app.models import Contract
    _map(seeded)
    _store(seeded, [bulk_raw(1, 5001, 100), bulk_raw(2, 5001, 99), bulk_raw(3, 5002, 40)])
    assign_jobs(seeded, list(seeded.scalars(select(Contract))))    # the old 2-hour rule
    seeded.commit()
    old = _jobs(seeded)
    assert len(old) == 1
    code = old[0].code
    client.post("/hauls/regroup", data={"csrf": _csrf(client)})
    seeded.expire_all()
    jobs = _jobs(seeded)
    assert sorted(len(j.contracts) for j in jobs) == [1, 2]
    assert next(j for j in jobs if len(j.contracts) == 2).code == code


def test_ledger_counts_items_across_contracts_and_pickups_track_hauling(client, seeded, monkeypatch):
    from app.models import Asset, EntityName
    _map(seeded)
    seeded.add(EntityName(entity_id=12068, name="Afterburner II", category="inventory_type"))
    seeded.add(EntityName(entity_id=438, name="Microwarpdrive", category="inventory_type"))
    seeded.commit()
    _store(seeded, [bulk_raw(1, 5001, 30, status="finished"), bulk_raw(2, 5002, 29, status="finished"),
                    bulk_raw(3, 5002, 28)])
    ab = lambda n, rec: {"record_id": rec, "type_id": 12068, "quantity": n, "is_included": True}
    mwd = lambda n, rec: {"record_id": rec, "type_id": 438, "quantity": n, "is_included": True}
    _sync(seeded, monkeypatch, {1: [ab(4000, 11), mwd(50, 12)], 2: [ab(2000, 21)], 3: [mwd(25, 31)]})
    job = _jobs(seeded)[0]
    from app.services import hauls
    lines = {ln["name"]: ln for ln in hauls.ledger(seeded, job)}
    assert lines["Afterburner II"]["received"] == 6000 and lines["Afterburner II"]["hauled"] == 0
    assert lines["Microwarpdrive"]["received"] == 50 and lines["Microwarpdrive"]["awaiting"] == 25
    s = hauls.summary(seeded, job)
    assert (s["accepted"], s["contracts"], s["places"], s["stage"]) == (2, 3, 2, "collecting")
    # Corp assets: the afterburners still sit at the Keepstar.
    seeded.add(Asset(item_id=9001, owner_type="corporation", owner_id=CORP, type_id=12068,
                     quantity=4000, location_id=5001, site_id=5001))
    seeded.commit()
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "Afterburner II" in page and "6,000" in page and job.code in page
    # Sync Now refreshes these parts in place (no page reload), so they must be marked.
    for part in ("stage", "kpis", "pickups", "deliveries", "items", "returns"):
        assert f'data-live="{part}"' in page
    client.post(f"/hauls/{job.id}/pickup", data={"csrf": _csrf(client), "location_id": 5001, "on": 1})
    seeded.expire_all()
    job = _jobs(seeded)[0]
    lines = {ln["name"]: ln for ln in hauls.ledger(seeded, job)}
    assert lines["Afterburner II"]["hauled"] == 4000 and lines["Microwarpdrive"]["hauled"] == 50
    assert job.status == "hauling"
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "Assets still show 4,000 units there" in page            # your tick vs the assets
    seeded.query(Asset).delete()
    seeded.add(Asset(item_id=9002, owner_type="corporation", owner_id=CORP, type_id=34,
                     quantity=1, location_id=1, site_id=1))
    seeded.commit()
    assert "Assets: nothing left there" in client.get(f"/contracts/bulk/{job.id}").text


def test_hauls_page_lists_couriers_and_bulk_jobs_together(client, seeded, monkeypatch):
    from tests.test_contract_sync import raw_contract
    _map(seeded)
    _store(seeded, [raw_contract(contract_id=50, status="in_progress"), bulk_raw(1, 5001, 30)])
    _sync(seeded, monkeypatch)
    html = client.get("/contracts").text
    assert "stage-ongoing" in html and ">Ongoing<" in html          # the courier
    assert "stage-waiting" in html and _jobs(seeded)[0].code in html  # the bulk job
    assert "/contracts/50" not in client.get("/contracts?kind=bulk").text
    assert _jobs(seeded)[0].code not in client.get("/contracts?kind=courier").text


def test_job_edit_sets_name_destination_and_price(client, seeded, monkeypatch):
    _map(seeded)
    _store(seeded, [bulk_raw(1, 5001, 30)])
    _sync(seeded, monkeypatch)
    job = _jobs(seeded)[0]
    client.post(f"/hauls/{job.id}/edit", data={"csrf": _csrf(client), "title": "Nyx 0 Nov 30",
                                               "dest": "1", "price_type": "quote", "agreed": "1.2b",
                                               "notes": "C-N hub"})
    seeded.expire_all()
    job = _jobs(seeded)[0]
    assert (job.title, job.dest_system_id, job.price_type, job.agreed_reward_isk) == ("Nyx 0 Nov 30", 1, "quote", 1.2e9)
    assert ISSUER == job.issuer_id


# ------------------------------------------------------------------ phase 2: returns

def test_job_codes_are_found_anywhere_in_the_description():
    from app.services.hauls import codes_in
    assert codes_in("tyvm for using us CM-YPTV") == ["CM-YPTV"]
    assert codes_in("cm-yptv tyvm!") == ["CM-YPTV"]
    assert codes_in("CM-YPTV LBGI-2 Fortizar") == ["CM-YPTV"]
    assert codes_in("(CM-YPTV), thanks") == ["CM-YPTV"]
    assert codes_in("CM-YPTVtyvm") == [] and codes_in("XCM-YPTV") == [] and codes_in(None) == []
    assert codes_in("CM-YPTV + CM-AB23 CM-YPTV") == ["CM-YPTV", "CM-AB23"]
    assert codes_in("thanks 7QK3-WX4P!") == ["7QK3-WX4P"] and codes_in("7qk3-wx4p tyvm") == ["7QK3-WX4P"]
    assert codes_in("LBGI-2 Fortizar, ABCD-EFGH, Y-2ANO") == []         # no digit: not a code
    assert codes_in("7QK3-WX4Pz") == [] and codes_in("Z7QK3-WX4P") == []


def _ret(cid, title="", status="outstanding", price=0.0, assignee=ISSUER, when="2099-01-01T00:00:00Z", **over):
    return {"contract_id": cid, "type": "item_exchange", "status": status, "title": title,
            "issuer_corporation_id": CORP, "for_corporation": True, "assignee_id": assignee,
            "price": price, "date_issued": when, **over}


def _issued(db, rows):
    from app.services import bulk
    bulk.remember_issued(db, CORP, rows)
    db.commit()


def _job_with_goods(db, monkeypatch):
    """One job: 6,000 afterburners and 50 MWDs accepted across two contracts."""
    _map(db)
    _store(db, [bulk_raw(1, 5001, 30, status="finished"), bulk_raw(2, 5002, 29, status="finished")])
    items = {1: [{"record_id": 11, "type_id": 12068, "quantity": 4000}, {"record_id": 12, "type_id": 438, "quantity": 50}],
             2: [{"record_id": 21, "type_id": 12068, "quantity": 2000}]}
    _sync(db, monkeypatch, items)
    return _jobs(db)[0], items


def test_returns_with_the_code_link_count_items_and_close_the_job(client, seeded, monkeypatch):
    from app.models import BulkJob
    from app.services import hauls
    from app.services.home import bulk_earnings
    from datetime import datetime, timezone
    job, items = _job_with_goods(seeded, monkeypatch)
    code = job.code
    # Two returns with the code (500-item limit): 2,000 ABs now, the rest later.
    _issued(seeded, [_ret(800, f"tyvm for using us {code}", price=600e6),
                     _ret(801, "unrelated sale", assignee=12345)])
    items.update({800: [{"record_id": 81, "type_id": 12068, "quantity": 2000}]})
    _sync(seeded, monkeypatch, items)
    job = seeded.get(BulkJob, job.id)
    assert [(r.contract_id, r.how) for r in job.returns] == [(800, "code")]
    lines = {ln["type_id"]: ln for ln in hauls.ledger(seeded, job)}
    assert lines[12068]["returned"] == 2000 and round(lines[12068]["returned_pct"], 2) == 0.33
    s = hauls.summary(seeded, job)
    assert s["stage"] == "collecting" and s["returns_open"] == 1      # partly back, rest still out
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "#800" in page and "by code" in page and "Not all returned" in page and "short</i>" in page
    # The rest goes back in a second contract; they accept both: delivered and paid.
    _issued(seeded, [_ret(800, f"{code}", status="finished", price=600e6, date_completed="2099-01-02T00:00:00Z"),
                     _ret(802, f"{code} part 2", status="finished", price=400e6, date_completed="2099-01-03T00:00:00Z")])
    items.update({802: [{"record_id": 82, "type_id": 12068, "quantity": 4000}, {"record_id": 83, "type_id": 438, "quantity": 50}]})
    _sync(seeded, monkeypatch, items)
    job = seeded.get(BulkJob, job.id)
    assert job.status == "delivered" and job.earned_isk == 1e9 and job.paid_at
    assert bulk_earnings(seeded, datetime(2000, 1, 1, tzinfo=timezone.utc)) == [(job.paid_at, 1e9)]
    assert hauls.summary(seeded, job)["stage"] == "closed"


def test_partial_returns_never_close_the_job(seeded, monkeypatch):
    from app.models import BulkJob
    job, items = _job_with_goods(seeded, monkeypatch)
    _issued(seeded, [_ret(800, job.code, status="finished", price=5e8, date_completed="2099-01-02T00:00:00Z")])
    items[800] = [{"record_id": 81, "type_id": 12068, "quantity": 6000}]       # no MWDs
    _sync(seeded, monkeypatch, items)
    job = seeded.get(BulkJob, job.id)
    assert job.status != "delivered" and job.paid_at is None


def test_a_courier_without_a_code_is_only_suggested(client, seeded, monkeypatch):
    from app.models import BulkJob
    from app.services import hauls
    job, items = _job_with_goods(seeded, monkeypatch)
    # A courier to them is never matched on its own (only item exchanges are): suggested.
    _issued(seeded, [_ret(900, "here you go", type="courier"), _ret(901, "for someone else", assignee=12345)])
    _sync(seeded, monkeypatch, items)
    job = seeded.get(BulkJob, job.id)
    assert job.returns == [] and [r["contract_id"] for r in hauls.suggestions(seeded, job)] == [900]
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "Possible returns" in page and f"/hauls/{job.id}/returns/900/dismiss" in page
    csrf = _csrf(client)
    client.post(f"/hauls/{job.id}/returns/link", data={"csrf": csrf, "contract": "#900"})
    seeded.expire_all()
    job = seeded.get(BulkJob, job.id)
    assert [(r.contract_id, r.how, r.status) for r in job.returns] == [(900, "manual", "outstanding")]
    assert hauls.suggestions(seeded, job) == []


def _at_drop(db, job, cid):
    from app.models import BulkReturn
    from app.services import hauls
    ret = db.get(BulkReturn, cid)
    ret.system_id = sorted(hauls.drop_systems(job))[0]
    db.commit()
    return ret


def test_a_return_without_the_code_is_matched_to_the_requesters_job(client, seeded, monkeypatch):
    """Forgot the code: an item exchange to the requester, after their job came in, while
    that's their one open job, is linked anyway, and its items checked."""
    from app.models import BulkJob
    from app.services import hauls
    job, items = _job_with_goods(seeded, monkeypatch)
    _issued(seeded, [_ret(910, "")])
    items[910] = [{"record_id": 91, "type_id": 12068, "quantity": 6000},
                  {"record_id": 92, "type_id": 438, "quantity": 50}]
    _sync(seeded, monkeypatch, items)
    job = seeded.get(BulkJob, job.id)
    assert [(r.contract_id, r.how) for r in job.returns] == [(910, "match")]
    assert hauls.verify(seeded, job)["issues"] == ["loading"]      # where it was made: next sync
    _at_drop(seeded, job, 910)
    v = hauls.verify(seeded, job)
    assert v["issues"] == [] and v["ok"]
    assert hauls.summary(seeded, job)["stage"] == "contracted"
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "matched" in page and "Exact match" in page


def test_a_matched_sale_with_nothing_from_the_job_is_unlinked(seeded, monkeypatch):
    from app.models import BulkJob
    from app.services import hauls
    job, items = _job_with_goods(seeded, monkeypatch)
    _issued(seeded, [_ret(911, "a PLEX for you", price=3e9)])
    items[911] = [{"record_id": 93, "type_id": 44992, "quantity": 1}]
    _sync(seeded, monkeypatch, items)
    _sync(seeded, monkeypatch, items)              # and it stays off
    job = seeded.get(BulkJob, job.id)
    assert job.returns == [] and hauls.suggestions(seeded, job) == []


def test_extra_items_in_a_return_warn_at_once(client, seeded, monkeypatch):
    """Something contracted back that was never part of the job (or more than came in):
    flagged on the job, the Contracts list, and a DM straight away (once)."""
    from sqlalchemy import select
    from app.models import BulkJob, Notification
    from app.services import hauls
    job, items = _job_with_goods(seeded, monkeypatch)
    _issued(seeded, [_ret(920, job.code)])
    items[920] = [{"record_id": 94, "type_id": 12068, "quantity": 6100},     # 100 too many
                  {"record_id": 95, "type_id": 438, "quantity": 50},
                  {"record_id": 96, "type_id": 44992, "quantity": 1}]         # never in the job
    _sync(seeded, monkeypatch, items)
    job = seeded.get(BulkJob, job.id)
    v = hauls.verify(seeded, job)
    assert "extra" in v["issues"] and not v["ok"]
    extra = {ln["type_id"]: ln["extra"] for ln in v["extra"]}
    assert extra == {12068: 100, 44992: 1}
    dms = seeded.scalars(select(Notification).where(Notification.kind == "return_mismatch")).all()
    assert len(dms) == 1 and job.code in dms[0].body and "Not in the job" in dms[0].body
    _sync(seeded, monkeypatch, items)
    assert len(seeded.scalars(select(Notification).where(Notification.kind == "return_mismatch")).all()) == 1
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "Extra items returned" in page and "not in this job" in page and "+100 extra" in page
    assert "Extra items returned" in client.get("/contracts?kind=bulk").text


def test_a_return_made_away_from_the_drop_off_is_flagged(seeded, monkeypatch):
    from app.models import BulkJob
    from app.services import hauls
    job, items = _job_with_goods(seeded, monkeypatch)
    _issued(seeded, [_ret(930, job.code)])
    items[930] = [{"record_id": 97, "type_id": 12068, "quantity": 6000},
                  {"record_id": 98, "type_id": 438, "quantity": 50}]
    _sync(seeded, monkeypatch, items)
    job = seeded.get(BulkJob, job.id)
    ret = _at_drop(seeded, job, 930)
    assert hauls.verify(seeded, job)["ok"]
    ret.system_id = 30000001                       # somewhere the job never asked for
    seeded.flush()
    v = hauls.verify(seeded, job)
    assert "place" in v["issues"] and {ln["type_id"] for ln in v["away"]} == {12068, 438}


def test_a_return_from_a_personal_hangar_counts(seeded, monkeypatch):
    """A return a character made themselves (not for the corp) is read with their login."""
    from app.esi import client as esi
    from app.models import BulkJob
    from app.services import bulk, hauls
    job, items = _job_with_goods(seeded, monkeypatch)
    bulk.remember_personal(seeded, [{"contract_id": 940, "type": "item_exchange", "status": "outstanding",
                                     "issuer_id": 90000001, "assignee_id": ISSUER, "for_corporation": False,
                                     "title": job.code, "price": 0, "date_issued": "2099-01-01T00:00:00Z"}])
    seeded.commit()
    paths = []

    async def get(path, token=None, params=None):
        paths.append(path)
        if path.startswith("/characters/90000001/contracts/940/items"):
            return [{"record_id": 1, "type_id": 12068, "quantity": 6000},
                    {"record_id": 2, "type_id": 438, "quantity": 50}]
        return []

    async def post(path, json, token=None):
        return []

    async def token(db, cid):
        return "chartok"
    monkeypatch.setattr(esi, "get", get)
    monkeypatch.setattr(esi, "post", post)
    monkeypatch.setattr(esi, "access_token", token)
    asyncio.run(bulk.process_returns(CORP, "tok"))
    seeded.expire_all()
    job = seeded.get(BulkJob, job.id)
    assert [r.contract_id for r in job.returns] == [940]
    assert any(p.startswith("/characters/90000001/") for p in paths)
    _at_drop(seeded, job, 940)
    assert hauls.verify(seeded, job)["ok"]


def test_not_this_job_and_unlink_stick(client, seeded, monkeypatch):
    from app.models import BulkJob
    from app.services import hauls
    job, items = _job_with_goods(seeded, monkeypatch)
    _issued(seeded, [_ret(900, "here you go"), _ret(901, f"{job.code} oops wrong job")])
    _sync(seeded, monkeypatch, items)
    csrf = _csrf(client)
    client.post(f"/hauls/{job.id}/returns/900/dismiss", data={"csrf": csrf})
    client.post(f"/hauls/{job.id}/returns/901/unlink", data={"csrf": csrf})
    _sync(seeded, monkeypatch, items)
    job = seeded.get(BulkJob, job.id)
    assert job.returns == [] and hauls.suggestions(seeded, job) == []


def test_a_contract_with_two_codes_is_no_jobs_return_but_its_price_is_shared(client, seeded, monkeypatch):
    from app.models import BulkJob
    job, items = _job_with_goods(seeded, monkeypatch)
    _issued(seeded, [_ret(950, f"{job.code} and CM-ZZZZ")])
    _sync(seeded, monkeypatch, items)
    job = seeded.get(BulkJob, job.id)
    assert job.returns == []                                  # no one job's return: its items are not counted
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "carries several codes" in page and "Paid together with another job" in page   # ...but its price is shared



def test_corp_issued_contracts_show_the_corporation_everywhere(client, seeded, monkeypatch):
    """In game a corp contract shows the corp; the character behind it is only 'via'."""
    import json
    from app.models import Contract, Customer, EntityName
    _map(seeded)
    _store(seeded, [bulk_raw(1, 5001, 30, price=5e6, issuer_corporation_id=98700099)])
    c = seeded.get(Contract, 1)
    c.raw_json = json.dumps(dict(json.loads(c.raw_json), for_corporation=True))
    seeded.get(Customer, ISSUER).name = "Nyx 0"
    seeded.add(EntityName(entity_id=98700099, name="Small Industries Services", category="corporation"))
    seeded.commit()
    assert (c.from_name, c.via_name) == ("Small Industries Services", "Nyx 0")
    inbox = client.get("/contracts?view=inbox").text
    assert "Small Industries Services" in inbox and "via Nyx 0" in inbox
    # Personal contracts stay the character's.
    c.raw_json = json.dumps(dict(json.loads(c.raw_json), for_corporation=False))
    seeded.commit()
    assert (c.from_name, c.via_name) == ("Nyx 0", None)


def test_only_returns_made_at_the_destination_count_as_hauled(client, seeded, monkeypatch):
    """Contracted back at C-N4OD (the destination): hauled. Contracted back at the pickup
    station: returned, not hauled (given back)."""
    from app.models import BulkJob, Location
    from app.services import hauls
    job, items = _job_with_goods(seeded, monkeypatch)
    seeded.add(Location(location_id=6000, kind="structure", name="C-N4OD - Fort", system_id=2, system_name="C-N4OD"))
    job.dest_system_id = 2
    seeded.commit()
    # 2,000 ABs back at the destination, 1,000 back at the LJ-TZW pickup.
    _issued(seeded, [_ret(800, job.code, start_location_id=6000), _ret(801, job.code, start_location_id=5001)])
    items.update({800: [{"record_id": 81, "type_id": 12068, "quantity": 2000}],
                  801: [{"record_id": 82, "type_id": 12068, "quantity": 1000}]})
    _sync(seeded, monkeypatch, items)
    job = seeded.get(BulkJob, job.id)
    ab = {ln["type_id"]: ln for ln in hauls.ledger(seeded, job)}[12068]
    assert ab["returned"] == 3000 and ab["at_dest"] == 2000 and ab["hauled"] == 2000
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "C-N4OD · hauled" in page and "LJ-TZW · not hauled" in page
    s = hauls.summary(seeded, job)
    assert 0 < s["m3_hauled"] < s["m3"]


def test_deleted_return_is_not_counted_and_full_returns_await_acceptance(client, seeded, monkeypatch):
    """Deleted and re-issued: only the live contract counts. All back but not accepted
    yet: 'Contracted back · awaiting acceptance'."""
    from app.models import BulkJob
    from app.services import hauls
    job, items = _job_with_goods(seeded, monkeypatch)
    all_goods = [{"record_id": 81, "type_id": 12068, "quantity": 6000}, {"record_id": 82, "type_id": 438, "quantity": 50}]
    _issued(seeded, [_ret(800, job.code, status="deleted"), _ret(801, job.code, price=9e8)])
    items.update({800: all_goods, 801: [dict(r, record_id=r["record_id"] + 10) for r in all_goods]})
    _sync(seeded, monkeypatch, items)
    job = seeded.get(BulkJob, job.id)
    ab = {ln["type_id"]: ln for ln in hauls.ledger(seeded, job)}[12068]
    assert ab["returned"] == 6000                              # not 12,000
    s = hauls.summary(seeded, job)
    assert s["stage"] == "contracted" and hauls.STAGES["contracted"].startswith("Contracted back")
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "not counted" in page and ">Remove</button>" in page and f'data-clip="{job.code}">{job.code}</b>' in page


def test_unlisted_requester_pings_once_and_can_be_trusted_in_one_click(client, seeded, monkeypatch):
    from app.models import Notification
    _map(seeded)
    _store(seeded, [bulk_raw(1, 5001, 30), bulk_raw(2, 5001, 25), bulk_raw(3, 5002, 20)], authorize=False)
    _flush_inbox(seeded, monkeypatch, {})
    pings = [n for n in seeded.scalars(select(Notification)) if n.ref.startswith("inbox:")]
    assert len(pings) == 1                                            # three contracts, one ping
    assert "3 new contracts" in pings[0].title
    assert not _jobs(seeded)
    page = client.get("/contracts?view=inbox").text
    assert "Trust Small Industries Services" in page and "take in 3" in page
    csrf = _csrf(client)
    r = client.post("/hauls/inbox/trust", data={"csrf": csrf, "name": "Small Industries Services"},
                    follow_redirects=False)
    assert r.status_code == 303
    seeded.expire_all()
    from app.services.hauling_v2 import customers
    assert customers.group_of(seeded, "character", ISSUER).trusted        # their customer record, trusted
    jobs = _jobs(seeded)
    assert [len(j.contracts) for j in jobs] == [3]
    assert "Trust Small" not in client.get("/contracts?view=inbox").text


def test_undoing_a_station_sticks_automatic_ticks_happen_once(client, seeded, monkeypatch):
    """A delivered / contracted-back job ticks its stations itself, once. Undo one and it
    stays undone; the others are not touched."""
    from app.models import BulkJob
    from app.services import hauls
    job, _items = _job_with_goods(seeded, monkeypatch)
    job = seeded.get(BulkJob, job.id)
    job.status = "delivered"
    n = hauls.auto_clear(seeded, job)
    seeded.commit()
    assert n >= 2 and job.pickups_auto
    done = sorted(hauls.cleared(job))
    hauls.set_cleared(seeded, job, done[0], False)
    seeded.commit()
    assert hauls.auto_clear(seeded, seeded.get(BulkJob, job.id)) == 0
    assert hauls.cleared(seeded.get(BulkJob, job.id)) == set(done[1:])

def test_a_return_at_any_of_the_jobs_drop_offs_counts_as_hauled(client, seeded, monkeypatch):
    """A job can deliver to several systems: a return contracted at a contract's own
    drop-off counts as hauled, not just one at the job's main destination."""
    from app.models import BulkJob, Location
    from app.services import hauls
    job, items = _job_with_goods(seeded, monkeypatch)
    seeded.add(Location(location_id=6000, kind="structure", name="C-N4OD - Fort", system_id=2, system_name="C-N4OD"))
    job.dest_system_id = 2
    for c in seeded.get(BulkJob, job.id).live:         # the LJ-TZW goods are bound for LJ-TZW (system 11)
        c.drop_system_id = 11
    seeded.commit()
    _issued(seeded, [_ret(801, job.code, start_location_id=5001)])
    items.update({801: [{"record_id": 82, "type_id": 12068, "quantity": 1000}]})
    _sync(seeded, monkeypatch, items)
    job = seeded.get(BulkJob, job.id)
    ret = job.returns[0]
    assert ret.system_id in hauls.drop_systems(job) and hauls.at_destination(job, ret)

def test_each_delivery_tracks_items_to_its_own_drop_off(client, seeded, monkeypatch):
    """Asked quantities per drop-off; arrival counts from returns made there, or from corp
    assets there once the pickup is ticked loaded (stock already there doesn't count)."""
    from app.models import Asset, BulkJob, EntityName, Location
    from app.services import hauls
    _map(seeded)
    seeded.add(EntityName(entity_id=12068, name="Afterburner II", category="inventory_type"))
    seeded.add(EntityName(entity_id=438, name="Microwarpdrive", category="inventory_type"))
    seeded.add(Location(location_id=6000, kind="structure", name="C-N4OD - Fort", system_id=2, system_name="C-N4OD"))
    seeded.commit()
    _store(seeded, [bulk_raw(1, 5001, 30, status="finished"), bulk_raw(2, 5002, 29, status="finished")])
    ab = lambda n, rec: {"record_id": rec, "type_id": 12068, "quantity": n, "is_included": True}
    mwd = lambda n, rec: {"record_id": rec, "type_id": 438, "quantity": n, "is_included": True}
    items = {1: [ab(4000, 11), mwd(50, 12)], 2: [ab(2000, 21)]}
    _sync(seeded, monkeypatch, items)
    job = _jobs(seeded)[0]
    job.dest_system_id = 2
    seeded.commit()

    def row(name):
        (leg,) = hauls.legs(seeded, seeded.get(BulkJob, job.id))
        return leg, {r["name"]: r for r in leg["rows"]}[name]
    leg, ab_row = row("Afterburner II")
    assert leg["drop"] == "C-N4OD" and ab_row["received"] == 6000 and ab_row["at_dest"] == 0 and ab_row["short"] == 6000
    # Stock that was already at the destination does not count until the goods are loaded.
    seeded.add(Asset(item_id=9001, owner_type="corporation", owner_id=CORP, type_id=12068,
                     quantity=6000, location_id=6000, site_id=6000))
    seeded.add(Asset(item_id=9002, owner_type="corporation", owner_id=CORP, type_id=438,
                     quantity=50, location_id=6000, site_id=6000))
    seeded.commit()
    assert row("Afterburner II")[1]["at_dest"] == 0
    for loc in (5001, 5002):
        client.post(f"/hauls/{job.id}/pickup", data={"csrf": _csrf(client), "location_id": loc, "on": 1})
    seeded.expire_all()
    leg, ab_row = row("Afterburner II")
    assert ab_row["at_dest"] == 6000 and row("Microwarpdrive")[1]["at_dest"] == 50 and leg["at_dest_pct"] > 0.99
    assert ab_row["returned"] == 0 and leg["returned_pct"] == 0
    # A return made at the destination covers 2,000 of them; one made at a pickup does not count there.
    _issued(seeded, [_ret(800, job.code, start_location_id=6000), _ret(801, job.code, start_location_id=5001)])
    items.update({800: [{"record_id": 81, "type_id": 12068, "quantity": 2000}],
                  801: [{"record_id": 82, "type_id": 438, "quantity": 50}]})
    _sync(seeded, monkeypatch, items)
    seeded.expire_all()
    leg, ab_row = row("Afterburner II")
    assert ab_row["returned"] == 2000 and row("Microwarpdrive")[1]["returned"] == 0
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "Deliveries" in page and "C-N4OD" in page and "Contracted back" in page


def test_sidebar_number_counts_couriers_one_per_bulk_job_and_each_inbox_contract(db, monkeypatch):
    """2 couriers + 14 linked hauls (1 job) + 4 paid orders in the inbox = 7."""
    from app.services import hauls
    from tests.test_contract_sync import raw_contract
    _map(db)
    rows = [raw_contract(contract_id=900), raw_contract(contract_id=901)]               # couriers
    rows += [bulk_raw(100 + i, 5001, 30 - i) for i in range(14)]                         # one burst = one job
    rows += [bulk_raw(200 + i, 5002, 20, price=1_000_000.0) for i in range(4)]           # paid: inbox
    _store(db, rows)
    _sync(db, monkeypatch)
    assert len(_jobs(db)) == 1
    assert hauls.waiting_count(db) == 2 + 1 + 4


def _flush_inbox(db, monkeypatch, items):
    from app.esi import client as esi
    from app.services import inbox_alerts

    async def get(path, token=None, params=None):
        return items.get(int(path.rstrip("/").split("/")[-2]), [])

    async def noop(*a, **k):
        return None
    monkeypatch.setattr(esi, "get", get)
    monkeypatch.setattr(inbox_alerts.prices, "ensure", noop)
    asyncio.run(inbox_alerts.flush(CORP, "tok"))
    db.expire_all()


def test_inbox_dm_says_what_is_in_the_contract_and_cuts_long_lists(db, monkeypatch):
    from app.models import EntityName, MarketPrice, Notification
    _map(db)
    _store(db, [bulk_raw(1, 5001, 30, price=2_000_000.0, title="WTS minerals")], authorize=False)
    for t, n in ((34, "Tritanium"), (35, "Pyerite")):
        db.merge(EntityName(entity_id=t, name=n, category="inventory_type"))
    db.merge(MarketPrice(type_id=34, jita_sell=5.0, source="test"))
    db.commit()
    stuff = [{"record_id": 100, "type_id": 34, "quantity": 1_000_000, "is_included": True}] + [
        {"record_id": 101 + i, "type_id": 35, "quantity": 10 + i, "is_included": True} for i in range(10)]
    _flush_inbox(db, monkeypatch, {1: stuff})
    n = db.scalars(select(Notification).where(Notification.kind == "inbox_contract")).one()
    assert "**Note:** WTS minerals" in n.body and "• **1,000,000×** Tritanium" in n.body
    assert "• **145×** Pyerite" in n.body                     # 10 stacks of one type: one line
    assert "2 item types" in n.body
    assert "**You pay:** 2.00M ISK" in n.body and "≈ 5.00M ISK at Jita sell" in n.body
    assert "**Expires:**" in n.body


def test_inbox_contract_opens_in_the_ore_pop_up(client, seeded):
    from app.models import Contract, ContractItem
    _map(seeded)
    _store(seeded, [bulk_raw(1, 5001, 30, price=1_574_910_000.0)])
    c = seeded.get(Contract, 1)
    seeded.add_all([ContractItem(record_id=9001, contract_id=c.contract_id, type_id=34, quantity=250_000_000),
                    ContractItem(record_id=9002, contract_id=c.contract_id, type_id=35, quantity=1_000_000)])
    seeded.commit()
    page = client.get("/contracts?view=inbox").text
    assert 'data-pop="/contracts/1/window"' in page and "cwin" not in page and ">View</button>" not in page
    assert "Inbox" in client.get("/contracts?view=active").text
    plain = client.get("/contracts").text                             # the Inbox is always on the page
    assert "needs a decision" in plain and "asks 1" in plain and 'class="ore-hud hv hv-page"' in plain
    assert "Haul planner" not in plain and 'k-l">Waiting on you</span>' in plain
    html = client.get(f"/contracts/{c.contract_id}/window").text
    assert 'class="ore-pop"' in html and "Item exchange" in html and "You pay" in html and "1.57B" in html
    assert "You get" in html and "250,000,000" in html and "1,000,000" in html
    assert "<html" not in html and "title=" not in html and "data-pop-close" in html
    assert client.get("/contracts/999/window").status_code == 404


def test_the_old_contract_page_is_retired_for_the_pop_up(client, seeded):
    from app.models import Contract
    _map(seeded)
    _store(seeded, [bulk_raw(1, 5001, 30, price=2_000_000.0)])
    r = client.get("/contracts/1", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/contracts?open=1"
    page = client.get("/contracts?open=1").text
    assert 'data-pop-auto="/contracts/1/window"' in page
    assert "data-pop-auto" not in client.get("/contracts?open=999").text          # unknown: nothing opens
    assert client.post("/contracts/1", data={"work_status": "delivered"}).status_code in (404, 405)
    assert seeded.get(Contract, 1) is not None
    assert not Path("app/web/templates/contract_detail.html").exists()


def test_contracts_opens_on_inbox_then_couriers_when_nothing_else_is_open(client, seeded, monkeypatch):
    _map(seeded)
    _store(seeded, [bulk_raw(1, 5001, 30, price=2_000_000.0)])
    _sync(seeded, monkeypatch)
    assert "asks 2" in client.get("/contracts").text                      # the inbox shows whatever the list filter
    assert "asks 2" in client.get("/contracts?view=done").text


def test_the_customer_is_told_once_everything_is_contracted_back_not_when_they_accept(seeded, monkeypatch):
    """Their goods waiting at the drop-off in return contracts is the moment to tell them:
    not a partial return, not while the return is still being read, and not again when they
    accept it."""
    from sqlalchemy import select
    from app.models import BulkJob, HaulCustomerDM, HaulDiscordUser
    job, items = _job_with_goods(seeded, monkeypatch)
    seeded.add(HaulDiscordUser(discord_user_id=555, character_id=job.issuer_id, character_name="Requester"))
    seeded.commit()
    dms = lambda: [(d.discord_user_id, d.title) for d in seeded.scalars(select(HaulCustomerDM))]   # noqa: E731
    _issued(seeded, [_ret(800, job.code)])
    items[800] = [{"record_id": 81, "type_id": 12068, "quantity": 2000}]                 # a third of it
    _sync(seeded, monkeypatch, items)
    _at_drop(seeded, seeded.get(BulkJob, job.id), 800)
    _sync(seeded, monkeypatch, items)
    assert dms() == []                                                                   # short: not yet
    _issued(seeded, [_ret(800, job.code), _ret(801, f"{job.code} rest")])
    items[801] = [{"record_id": 82, "type_id": 12068, "quantity": 4000}, {"record_id": 83, "type_id": 438, "quantity": 50}]
    _sync(seeded, monkeypatch, items)
    assert dms() == []                                                                   # where 801 was made: being read
    _at_drop(seeded, seeded.get(BulkJob, job.id), 801)
    _sync(seeded, monkeypatch, items)
    assert dms() == [(555, "📦 Ready to accept")]
    dm = seeded.scalar(select(HaulCustomerDM))
    assert "accept the contract in game" in dm.body
    _sync(seeded, monkeypatch, items)
    _issued(seeded, [_ret(800, job.code, status="finished", date_completed="2099-01-02T00:00:00Z"),
                     _ret(801, job.code, status="finished", date_completed="2099-01-02T00:00:00Z")])
    _sync(seeded, monkeypatch, items)
    assert seeded.get(BulkJob, job.id).status == "delivered" and dms() == [(555, "📦 Ready to accept")]   # accepting: nothing more


def test_jobs_already_collected_are_never_told_they_are_ready(seeded, monkeypatch):
    from sqlalchemy import select
    from app.models import BulkJob, HaulCustomerDM, HaulDiscordUser
    from app.services import hauls
    job, items = _job_with_goods(seeded, monkeypatch)
    seeded.add(HaulDiscordUser(discord_user_id=556, character_id=job.issuer_id, character_name="Requester"))
    _issued(seeded, [_ret(810, job.code, status="finished", date_completed="2099-01-02T00:00:00Z")])
    items[810] = [{"record_id": 91, "type_id": 12068, "quantity": 6000}, {"record_id": 92, "type_id": 438, "quantity": 50}]
    _sync(seeded, monkeypatch, items)
    _at_drop(seeded, seeded.get(BulkJob, job.id), 810)
    _sync(seeded, monkeypatch, items)
    assert seeded.get(BulkJob, job.id).status == "delivered"
    assert hauls.tell_contracted_back(seeded, seeded.get(BulkJob, job.id)) == 0
    assert list(seeded.scalars(select(HaulCustomerDM))) == []


def test_an_item_type_esi_missed_gets_its_volume_on_a_later_sync(seeded, monkeypatch):
    """One failed lookup used to leave a type at 0 m³ for good, so a job's m³ came up short
    (Ueganite in an 812k m³ ore job read as 572k). Missing volumes are asked for again on each
    sync, and CCP's static data fills in meanwhile."""
    import asyncio
    from app.esi import client as esi
    from app.models import BulkJob
    from app.models.manufacturing import SdeType
    from app.services import bulk, hauls
    from app.services.bulk_plan import VOLUMES_KEY
    from app.services.jump import _get_json, _set_json
    job, _items = _job_with_goods(seeded, monkeypatch)
    vols = {k: v for k, v in (_get_json(seeded, VOLUMES_KEY, {}) or {}).items() if k != "438"}
    _set_json(seeded, VOLUMES_KEY, vols)                                  # 438 never answered
    seeded.commit()
    m3 = lambda: {ln["type_id"]: ln["m3"] for ln in hauls.ledger(seeded, seeded.get(BulkJob, job.id))}   # noqa: E731
    assert m3()[438] == 0
    seeded.add(SdeType(type_id=438, name="Static", group_id=1, category_id=1, volume=2.0, packaged_volume=2.0))
    seeded.commit()
    assert m3()[438] == 50 * 2.0                                          # static data, meanwhile

    async def get(path, token=None, params=None):
        assert path == "/universe/types/438"
        return {"packaged_volume": 3.0}
    monkeypatch.setattr(esi, "get", get)
    asyncio.run(bulk._top_up_volumes())
    seeded.expire_all()
    assert m3()[438] == 50 * 3.0                                          # and ESI's, once it answers
