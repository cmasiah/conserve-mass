"""Hauling v2 phase 7 (first half): the private credit ledger. A customer's own couriers
flown together are noted when the run is booked; a payout by hand is noted as a refund."""
import pytest

from app.services.hauling_v2 import board, credit, customers, quoting
from tests.test_assets import client  # noqa: F401 (fixture: signed in, csrf "t")
from tests.test_hauling_v2_center import _contract, center  # noqa: F401

M = 1_000_000


@pytest.fixture()
def paired(center):  # noqa: F811
    """Regular has two couriers (1: A -> C-N4OD, 8: D -> B); Second has one (2)."""
    db, _job = center
    _contract(db, 8, frm=105, to=103, volume=120_000, reward=65 * M)
    db.commit()
    return db


def test_a_customers_own_couriers_flown_together_are_noted_once(paired):
    db = paired
    from app.models import Contract, HaulCreditEntry
    from sqlalchemy import select
    run = board.plan_selection(db, [], [1, 2, 8])
    assert board.book(db, run, 80 * M) == 3
    (entry,) = credit.record_run(db, run, 80 * M)
    db.commit()
    who = customers.profile_of(db, db.get(Contract, 1))
    assert who.group_id == entry.group_id and not who.trusted               # held by the customer; nothing else changed
    assert (entry.kind, entry.job_ref, entry.amount, entry.paid) == ("recorded", "couriers:1+8", 0.0, 125 * M)
    share = (run["job_fuel"]["courier:1"] + run["job_fuel"]["courier:8"]) / sum(run["job_fuel"].values())
    assert entry.fuel_flown == pytest.approx(80 * M * share)
    planner, _stand_in = quoting.planner_for(db)
    from app.services.hauling_v2.planner import Courier
    jobs = [Courier("a", 2, 4, 100_000), Courier("b", 5, 3, 120_000)]
    alone = sum(planner.standalone(j).isk for j in jobs)
    assert entry.fuel_saved == pytest.approx(alone - planner.couriers(jobs, from_home=True).isk) and entry.fuel_saved > 0
    apart = sum(quoting.courier(db, a, b, m3)[0].total for a, b, m3 in (("A", "C-N4OD", 100_000), ("D", "B", 120_000)))
    assert 0 < entry.paired_quote <= apart                                    # a shared trip never quotes higher
    assert credit.record_run(db, run, 80 * M) == []                           # the same run again: nothing new
    assert len(db.scalars(select(HaulCreditEntry)).all()) == 1                # Second's single courier: no entry
    solo = board.plan_selection(db, [], [2])
    assert credit.record_run(db, solo, 10 * M) == []


def test_booking_from_the_page_records_the_pairing_and_the_ledger_shows_it_privately(client, paired):  # noqa: F811
    db = paired
    from app.models import HaulCreditEntry
    from sqlalchemy import select
    r = client.post("/hauling-v2/book", data={"csrf": "t", "courier": [1, 8], "fuel": "40m"}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    (entry,) = db.scalars(select(HaulCreditEntry)).all()
    assert entry.job_ref == "couriers:1+8" and entry.fuel_flown == pytest.approx(40 * M)
    (row,) = credit.summary(db)
    assert (row["who"], row["runs"], row["refunded"]) == ("Regular", 1, 0.0) and row["saved"] == entry.fuel_saved
    page = client.get("/hauling-v2/ledger").text
    assert 'id="credit"' in page and "recorded only" in page and "Refunded in ISK" in page and "Regular · 1 run" in page
    assert client.post("/hauling-v2/ledger/refund", data={"group_id": entry.group_id, "amount": "5m"},
                       follow_redirects=False).status_code == 403
    client.post("/hauling-v2/ledger/refund", data={"csrf": "t", "group_id": entry.group_id, "amount": "5m", "note": "thanks"})
    db.expire_all()
    assert credit.summary(db)[0]["refunded"] == 5 * M
    assert "5.00M refunded" in client.get("/hauling-v2/ledger").text
    client.post("/hauling-v2/ledger/refund", data={"csrf": "t", "group_id": 999, "amount": "5m"})
    client.post("/hauling-v2/ledger/refund", data={"csrf": "t", "group_id": entry.group_id, "amount": "nothing"})
    db.expire_all()
    assert len(db.scalars(select(HaulCreditEntry)).all()) == 2
