"""Audit batch 5 (Cherry contracts and the Orchard's orders)."""
import asyncio
from datetime import datetime, timedelta, timezone

from tests.test_blueprints_esi import fake  # noqa: F401 (fixture)
from tests.test_cherry import ALDOIS, BP_NAGLFAR, _aldois, _contract, _fill, sde  # noqa: F401 (fixture)

KEY = f"cherry:contracts:{ALDOIS}"


def _fake_esi(monkeypatch, db_rows, items):
    """The tracked character's list from a fake ESI that also leaves its "nothing changed" marker."""
    from app.db import utcnow
    from app.esi import client as esi, resolver
    from app.models import SyncState

    async def token(_db, _cid):
        return "tok"

    async def listing(db, key, path, **_k):
        state = db.get(SyncState, key) or SyncState(key=key)
        db.add(state)
        state.etag, state.expires_at = "E1", utcnow() + timedelta(minutes=5)
        return esi.EsiResult(data=db_rows, not_modified=False, expires_at=state.expires_at)

    async def get(path, **_k):
        got = items[path]
        if isinstance(got, Exception):
            raise got
        return got

    async def names(_db, _ids):
        return {}
    monkeypatch.setattr(esi, "access_token", token)
    monkeypatch.setattr(esi, "get_cached_paged", listing)
    monkeypatch.setattr(esi, "get", get)
    monkeypatch.setattr(resolver, "resolve_names", names)


def test_a_failed_item_lookup_makes_the_next_sync_read_the_list_again(db, sde, monkeypatch):  # noqa: F811
    from app.esi import client as esi
    from app.models import CherryContract, SyncState
    from app.services import cherry_contracts as cc
    _fill(db, "Box 1", "Naglfar Blueprint\t1\nNaglfar Blueprint\t1")
    _aldois(db)
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [{**_contract(1, "outstanding", later), "assignee_id": 555}]
    path = f"/characters/{ALDOIS}/contracts/1/items/"
    items = {path: esi.EsiError(502, "bad gateway")}
    _fake_esi(monkeypatch, rows, items)
    asyncio.run(cc.sync_contracts())
    db.expire_all()
    state = db.get(SyncState, KEY)
    assert state.etag is None and state.expires_at is None                       # not "nothing changed": read again
    assert db.get(CherryContract, 1).items == []
    items[path] = [{"type_id": BP_NAGLFAR, "quantity": 1, "is_included": True, "is_blueprint_copy": True}]
    asyncio.run(cc.sync_contracts())
    db.expire_all()
    assert db.get(SyncState, KEY).etag == "E1"                                   # stored: the marker is kept now
    assert [i.type_id for i in db.get(CherryContract, 1).items] == [BP_NAGLFAR]
    assert cc.deductions(db) == {(BP_NAGLFAR, "bpc"): 1}


def test_a_contract_that_is_gone_for_good_does_not_cause_endless_rereads(db, sde, monkeypatch):  # noqa: F811
    from app.esi import client as esi
    from app.models import SyncState
    from app.services import cherry_contracts as cc
    _aldois(db)
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _fake_esi(monkeypatch, [_contract(1, "outstanding", later)],
              {f"/characters/{ALDOIS}/contracts/1/items/": esi.EsiError(404, "not found")})
    asyncio.run(cc.sync_contracts())
    db.expire_all()
    assert db.get(SyncState, KEY).etag == "E1"


def test_orders_are_filled_on_every_sync_whichever_list_changed(db, sde, monkeypatch):  # noqa: F811
    from app.esi import client as esi
    from app.services import cherry_contracts as cc, orchard
    _aldois(db)
    seen = []
    monkeypatch.setattr(orchard, "auto_fill", lambda _db: seen.append(1) or 0)

    async def token(_db, _cid):
        return "tok"

    async def unchanged(db, key, path, **_k):
        return esi.EsiResult(data=None, not_modified=True, expires_at=None)
    monkeypatch.setattr(esi, "access_token", token)
    monkeypatch.setattr(esi, "get_cached_paged", unchanged)
    asyncio.run(cc.sync_contracts())
    assert seen == [1]                                                           # his own list unchanged: still run


def test_the_relevance_pass_runs_once_while_nothing_changed(db, sde, monkeypatch):  # noqa: F811
    from app.models import CherryContract, CherryContractItem
    from app.services import cherry, cherry_contracts as cc
    passes = []
    real = cherry.type_names
    monkeypatch.setattr(cherry, "type_names", lambda d, ids: passes.append(1) or real(d, ids))
    c = CherryContract(contract_id=1, date_issued=datetime.now(timezone.utc), status="outstanding")
    c.items = [CherryContractItem(type_id=BP_NAGLFAR, quantity=1, kind="item")]
    db.add(c)
    db.commit()
    for _ in range(4):
        cc.deductions(db)
    assert len(passes) == 1 and db.get(CherryContract, 1).relevant               # worked out once, right answer
    c2 = CherryContract(contract_id=2, date_issued=datetime.now(timezone.utc), status="outstanding")
    c2.items = [CherryContractItem(type_id=BP_NAGLFAR, quantity=1, kind="item")]
    db.add(c2)
    db.commit()
    cc.deductions(db)
    assert len(passes) == 2                                                      # a new contract: looked at again
    cc.refresh_relevance(db, force=True)
    assert len(passes) == 3                                                      # the sync always does it in full


def test_an_odd_digit_in_a_threshold_is_ignored_not_a_crash(db):
    from starlette.datastructures import FormData

    from app.services import cherry
    cherry.save_settings(db, FormData([("th_parts_y", "²"), ("th_parts_o", "12"), ("th_parts_r", "9" * 40)]))
    got = cherry.thresholds(db)
    assert 12 in got["parts"] and all(isinstance(n, int) and n < 10 ** 9 for n in got["parts"])
