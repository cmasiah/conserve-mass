"""Audit batch 7 (Jump planner, bulk jobs)."""
import asyncio
from datetime import timedelta

from sqlalchemy import event

CORP = 98000001


def _exchanges(db, n, start, age_days=0, status="finished"):
    from app.db import utcnow
    from app.models import Contract, ContractItem, Customer
    now = utcnow()
    for i in range(7):
        if db.get(Customer, 90000000 + i) is None:
            db.add(Customer(character_id=90000000 + i, name=f"C{i}", first_seen_at=now))
    for i in range(n):
        cid = start + i
        db.add(Contract(contract_id=cid, corporation_id=CORP, issuer_id=90000000 + i % 7, type="item_exchange",
                        status=status, date_issued=now - timedelta(days=age_days + i % 5), work_status="delivered",
                        first_seen_at=now, last_seen_at=now, price_isk=0))
        db.add(ContractItem(contract_id=cid, record_id=cid, type_id=34, quantity=100, is_included=True, is_singleton=False))
    db.commit()


def _statements(monkeypatch):
    from app.db import engine
    from app.services import bulk, prices

    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(bulk, "process_returns", nothing)
    monkeypatch.setattr(prices, "ensure", nothing)
    seen = [0]

    def on(*_a):
        seen[0] += 1
    event.listen(engine, "before_cursor_execute", on)
    try:
        asyncio.run(bulk.after_sync(CORP, "tok"))
    finally:
        event.remove(engine, "before_cursor_execute", on)
    return seen[0]


def test_the_bulk_step_no_longer_grows_with_the_contract_history(db, monkeypatch):
    _exchanges(db, 20, 1_000)                                   # this month's
    recent = _statements(monkeypatch)
    _exchanges(db, 500, 100_000, age_days=60)                   # half a year of settled history
    later = _statements(monkeypatch)
    assert later <= recent + 5, (recent, later)                 # was ~4 statements per stored contract


def test_only_contracts_that_can_still_change_are_looked_at(db):
    from app.db import utcnow
    from app.models import BulkJob, Contract
    from app.services import bulk
    _exchanges(db, 3, 1_000)                                     # recent
    _exchanges(db, 3, 2_000, age_days=90)                        # old and settled
    _exchanges(db, 1, 3_000, age_days=90, status="outstanding")  # old but still open
    _exchanges(db, 1, 4_000, age_days=90)                        # old, in an open job
    job = BulkJob(issuer_id=90000000, corporation_id=CORP, status="accepted", first_issued_at=utcnow(), last_issued_at=utcnow(),
                  created_at=utcnow(), code="AB2C-DE3F")
    db.add(job)
    db.flush()
    db.get(Contract, 4_000).job_id = job.id
    db.commit()
    got = {c.contract_id for c in bulk._live_exchanges(db, CORP)}
    assert got == {1_000, 1_001, 1_002, 3_000, 4_000}


def test_a_route_cannot_start_in_wormhole_space_but_can_leave_high_sec_and_pochven(db):
    from app.models import MapSystem
    from app.services import jump
    ly = jump.LY_M
    db.add_all([MapSystem(system_id=31_000_001, name="J100001", security=-1.0, constellation_id=1, region_id=11_000_001, x=0, y=0, z=0),
                MapSystem(system_id=30_000_142, name="Jita", security=0.95, constellation_id=2, region_id=10_000_002, x=0, y=0, z=0),
                MapSystem(system_id=30_000_200, name="Ahbazon", security=0.4, constellation_id=3, region_id=10_000_001, x=3 * ly, y=0, z=0),
                MapSystem(system_id=30_000_300, name="Pochven One", security=-1.0, constellation_id=4, region_id=jump.POCHVEN, x=-3 * ly, y=0, z=0)])
    db.commit()
    jump.clear_system_index()
    jump._GRAPHS.clear()
    p = jump.Profile(1, "JF", range_ly=10.0, fuel_per_ly=1000.0)
    wh = jump.plan_route(db, 31_000_001, 30_000_200, p)
    assert wh.error and "wormhole" in wh.error and not wh.legs
    out = jump.plan_route(db, 30_000_142, 30_000_200, p)                     # Jita out to a low-sec cyno
    assert not out.error and [leg.to.name for leg in out.legs] == ["Ahbazon"]
    leave = jump.plan_route(db, 30_000_300, 30_000_200, p)                   # out of Pochven: allowed
    assert not leave.error and [leg.to.name for leg in leave.legs] == ["Ahbazon"]
    into = jump.plan_route(db, 30_000_200, 30_000_300, p)                    # into Pochven: never a landing
    assert into.error or (into.landing is not None and into.landing.system_id != 30_000_300)
