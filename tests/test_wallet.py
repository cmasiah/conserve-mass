from datetime import timedelta

import pytest

from app.db import utcnow
from tests.test_characters import client, seeded      # noqa: F401
from tests.test_manufacturing import _as_logged_in_pilot   # noqa: F401  (page runs as the test pilot)

PILOT, CORP = 2119000099, 98000001


def _seed(db):
    from app.models import WalletBalance, WalletJournal
    now = utcnow()
    rows = [(1, "character", PILOT, 0, 2, "market_transaction", 5e9, 15e9),
            (2, "character", PILOT, 0, 2, "transaction_tax", -1e8, 14.9e9),
            (3, "character", PILOT, 0, 1, "player_donation", -2e9, 12.9e9),
            (4, "corporation", CORP, 1, 3, "contract_reward", 3e9, 8e9),
            (5, "corporation", CORP, 1, 1, "industry_job_tax", -5e7, 7.95e9),
            (6, "corporation", CORP, 1, 1, "weird_new_thing", 1e6, 7.951e9)]
    for i, ot, oid, div, ago, ref, amt, bal in rows:
        db.add(WalletJournal(id=i, owner_type=ot, owner_id=oid, division=div, date=now - timedelta(days=ago),
                             ref_type=ref, amount=amt, balance=bal))
    db.add(WalletBalance(owner_type="character", owner_id=PILOT, division=0, at=now, balance=12.9e9))
    db.add(WalletBalance(owner_type="corporation", owner_id=CORP, division=1, at=now, balance=7.951e9))
    db.commit()


def test_refs_are_sorted_into_areas_and_roles():
    from app.services import wallet as w
    assert w.classify("contract_reward") == (w.HAUL, "flow")
    assert w.classify("brokers_fee") == (w.MARKET, "fee")
    assert w.classify("player_donation") == (w.TRANSFER, "transfer")
    assert w.classify("never_heard_of_it") == (w.OTHER, "flow")


def test_flows_split_gains_fees_and_transfers(db):
    from app.services import wallet as w
    _seed(db)
    f = w.flows(db, 30)
    assert f["gain"] == pytest.approx(5e9 + 3e9 + 1e6)           # market sale + hauling reward + unknown line
    assert f["fees"] == pytest.approx(1e8 + 5e7)
    assert f["transfers"] == pytest.approx(-2e9)                  # moved, not lost
    assert f["net"] == pytest.approx(f["gain"] - f["fees"])
    areas = {a["area"]: a for a in f["areas"]}
    # a contract reward with no known contract is contract trade, not hauling
    assert areas[w.TRADE]["gain"] == pytest.approx(3e9) and areas[w.MARKET]["fees"] == pytest.approx(1e8)
    assert w.flows(db, 30, "corporation")["gain"] == pytest.approx(3e9 + 1e6)
    assert [m["month"] for m in w.monthly(db)] and w.monthly(db)[-1]["fees"] > 0


def test_history_uses_journal_balances_and_snapshots(db):
    from app.services import wallet as w
    _seed(db)
    ws = w.wallets(db)
    assert w.totals(ws)["total"] == pytest.approx(12.9e9 + 7.951e9)
    pts = w.series(db, 7)
    assert pts[-1]["total"] == pytest.approx(12.9e9 + 7.951e9) and pts[-1]["personal"] == pytest.approx(12.9e9)
    assert pts[0]["total"] < pts[-1]["total"] or pts[0]["total"] != pts[-1]["total"]
    assert w.chart(pts)["ok"]


def test_wallet_page_renders_with_and_without_data(client, seeded):
    page = client.get("/wallet").text
    assert "No wallet data yet" in page
    _seed(seeded)
    page = client.get("/wallet?range=90d&who=all").text
    assert "Total ISK" in page and "Where it came from" in page and "Month by month" in page and "Contract trade" in page and 'id="wl-plot"' in page
    assert 'data-page-size="15"' in page and "Career" in page
    assert client.get("/wallet?who=corporation&range=7d").status_code == 200
    assert ">Wallet<" in client.get("/").text


def test_record_balance_keeps_changes_and_gaps_only(db):
    from app.services import market
    from app.models import WalletBalance
    assert market.record_balance(db, "character", PILOT, 0, 100.0)
    assert not market.record_balance(db, "character", PILOT, 0, 100.0)         # same, recent: no new row
    assert market.record_balance(db, "character", PILOT, 0, 150.0)
    db.commit()
    assert db.query(WalletBalance).count() == 2


def test_couriers_and_bulk_jobs_are_hauling_and_sales_are_contract_trade(db):
    from app.models import Contract, Corporation, Customer, WalletJournal
    from app.services import wallet as w
    now = utcnow()
    if db.get(Corporation, CORP) is None:
        db.add(Corporation(corporation_id=CORP, name="Corp"))
    db.add(Customer(character_id=1, name="Mate")); db.flush()
    db.add_all([Contract(contract_id=501, type="courier", status="finished", issuer_id=1, corporation_id=CORP,
                         date_issued=now, reward_isk=50e6),
                Contract(contract_id=502, type="item_exchange", status="finished", issuer_id=1, corporation_id=CORP,
                         date_issued=now, price_isk=900e6)])
    db.flush()
    for i, ref, ctx, amt in ((11, "contract_reward_deposited", 501, 50e6), (12, "contract_price_payment_corp", 502, 900e6),
                             (13, "contract_brokers_fee_corp", 502, -9e6)):
        db.add(WalletJournal(id=i, owner_type="corporation", owner_id=CORP, division=1, date=now - timedelta(hours=2),
                             ref_type=ref, amount=amt, balance=1e9, context_id=ctx, context_id_type="contract_id"))
    db.commit()
    areas = {a["area"]: a for a in w.flows(db, 30)["areas"]}
    assert areas[w.HAUL]["gain"] == pytest.approx(50e6)
    assert areas[w.TRADE]["gain"] == pytest.approx(900e6) and areas[w.TRADE]["fees"] == pytest.approx(9e6)
    j = {r["ref"]: r["area"] for r in w.journal(db, 30)}
    assert w.HAUL in j.values() and w.TRADE in j.values()
    day = w.day_moves(db, 30)
    assert any(dict(m["areas"]).get(w.TRADE) for m in day.values())
    data = w.chart_data(w.series(db, 7), day)
    assert {"d", "t", "p", "c", "in", "out", "a"} <= set(data[-1])
