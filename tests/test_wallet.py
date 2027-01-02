from datetime import timedelta

import pytest

from app.db import utcnow
from tests.test_characters import client, seeded      # noqa: F401
from tests.test_blueprints_esi import fake             # noqa: F401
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


# ------------------------------------------------------------------ orders and trades

def _closed(oid, state="expired", remain=0, days=80, **kw):
    at = (utcnow() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"order_id": oid, "type_id": 34, "location_id": 60003760, "region_id": 10000002, "price": 5.25,
            "volume_remain": remain, "volume_total": 1000, "issued": at, "duration": 30, "is_buy_order": True,
            "state": state, "is_corporation": False, **kw}


def test_closed_orders_are_kept_with_how_they_ended(db):
    from app.models import OrderRecord
    from app.services import market
    rows = [_closed(1), _closed(2, "cancelled", 400), _closed(3, "expired", 1000), _closed(4, is_corporation=True), _closed(1)]
    assert market.store_order_history(db, "character", PILOT, rows, CORP) == 4
    db.commit()
    got = {r.order_id: r for r in db.query(OrderRecord)}
    assert [got[i].state for i in (1, 2, 3)] == ["filled", "cancelled", "expired"]
    assert got[3].closed_at == got[3].issued + timedelta(days=30) and got[1].closed_at is None
    assert (got[4].owner_type, got[4].owner_id, got[4].character_id) == ("corporation", CORP, PILOT)
    assert market.store_order_history(db, "character", PILOT, rows, CORP) == 0         # again: nothing twice


def test_an_open_order_is_followed_until_it_closes(db):
    from app.models import OrderRecord
    from app.services import market
    first = _closed(7, remain=1000, days=60, duration=90)
    market.replace_orders(db, "character", PILOT, [first])
    market.record_open(db, "character", PILOT)
    placed = db.get(OrderRecord, 7).placed
    market.replace_orders(db, "character", PILOT, [_closed(7, remain=300, days=5, duration=90, price=6.0)])   # repriced
    market.record_open(db, "character", PILOT)
    rec = db.get(OrderRecord, 7)
    assert rec.placed == placed and rec.issued > placed and rec.price == 6.0 and rec.state == "open"
    market.replace_orders(db, "character", PILOT, [])
    market.record_open(db, "character", PILOT)
    assert rec.state == "closed" and rec.closed_at is not None
    market.store_order_history(db, "character", PILOT, [_closed(7, days=5, price=6.0)])
    assert rec.state == "filled" and rec.placed == placed
    market.replace_orders(db, "character", PILOT, [first])          # an older open list doesn't reopen it
    market.record_open(db, "character", PILOT)
    assert rec.state == "filled"


def test_an_old_buy_order_is_found_by_item_name(client, seeded):
    from app.models import EntityName, WalletTransaction
    from app.services import market, wallet as w
    db = seeded
    for tid, name in ((34, "Tritanium"), (35, "Pyerite")):
        if db.get(EntityName, tid) is None:
            db.add(EntityName(entity_id=tid, name=name, category="inventory_type"))
    market.store_order_history(db, "character", PILOT, [_closed(1), _closed(2, type_id=35, is_buy_order=False)])
    for i, qty in ((1, 600), (2, 400)):
        db.add(WalletTransaction(transaction_id=i, owner_type="character", owner_id=PILOT, division=0, type_id=34,
                                 date=utcnow() - timedelta(days=78), quantity=qty, unit_price=5.25, is_buy=True, location_id=60003760))
    db.commit()
    d = w.dealings(db, "trit", "buy")
    assert [r["name"] for r in d["orders"]] == ["Tritanium"] and d["orders"][0]["done"] == 1000
    assert d["orders"][0]["closed"] is not None                     # dated from the trades at its price
    assert [(t["qty"], t["n"]) for t in d["trades"]] == [(1000, 2)] and d["sums"][0]["avg"] == pytest.approx(5.25)
    assert not w.dealings(db, "trit", "sell")["orders"] and not w.dealings(db, "trit", scope="corporation")["orders"]
    page = client.get("/wallet?range=7d&item=trit&side=buy").text   # older than the period, still there
    assert "Tritanium" in page and "5.25" in page and "Pyerite" not in page and "side=buy" in page
    assert 'name="item" value="trit"' in page and "item=trit" in page and "Macro" not in page
    assert "Pyerite" in client.get("/wallet").text


def test_order_history_is_read_for_characters(db, fake):
    import asyncio
    from app.models import OrderRecord
    from app.services import market
    from tests import test_market as tm
    tm._add_char(db, tm.PILOT, "Trader", tm.ALL_SCOPES + tm.MORE)
    db.commit()
    fake({**tm._routes(), ("GET", f"/characters/{tm.PILOT}/orders/history"): [_closed(5)]})
    asyncio.run(market.sync_orders())
    db.expire_all()
    assert {r.order_id: r.state for r in db.query(OrderRecord)} == {5: "filled", 77: "open"}


def test_the_wallet_draws_a_first_screenful_and_every_open_order(client, seeded):
    """The page shows ten rows at a time but used to send up to 500 orders, 1,000 trades and
    500 journal lines. It sends the newest 100, 200 and 100, with "Load older" under each
    table. An order still open is always there, however old: those are the ones watched."""
    from app.models import OrderRecord, WalletJournal, WalletTransaction
    from app.services import wallet as w
    db, now = seeded, utcnow()
    for i in range(160):                                      # closed orders, newest first by number
        db.add(OrderRecord(order_id=1000 + i, owner_type="character", owner_id=PILOT, character_id=PILOT, type_id=34, location_id=60003760,
                           region_id=10000002, price=5.0, volume_remain=0, volume_total=10, is_buy=True, placed=now - timedelta(days=1 + i),
                           issued=now - timedelta(days=1 + i), state="filled", closed_at=now - timedelta(days=i)))
    for i in range(3):                                        # open buy orders older than every closed one
        db.add(OrderRecord(order_id=5000 + i, owner_type="character", owner_id=PILOT, character_id=PILOT, type_id=35, location_id=60003760,
                           region_id=10000002, price=9.0, volume_remain=50, volume_total=100, is_buy=True, placed=now - timedelta(days=400 + i),
                           issued=now - timedelta(days=400 + i), state="open"))
    for i in range(260):                                      # one trade a price, so each is its own line
        db.add(WalletTransaction(transaction_id=9000 + i, owner_type="character", owner_id=PILOT, division=0, type_id=34,
                                 date=now - timedelta(hours=i), quantity=1, unit_price=5.0 + i, is_buy=True, location_id=60003760))
    for i in range(140):
        db.add(WalletJournal(id=70000 + i, owner_type="character", owner_id=PILOT, division=0, date=now - timedelta(hours=i),
                             ref_type="market_transaction", amount=-1.0, balance=1000.0))
    db.commit()
    d = w.dealings(db)
    assert len(d["orders"]) == 103 and d["open_orders"] == 3 and d["more_orders"] and d["n_orders"] == 163
    assert {r["o"].order_id for r in d["orders"]} >= {5000, 5001, 5002}                 # every open order, though the oldest of all
    assert len(d["trades"]) == 200 and d["more_trades"]
    full = w.dealings(db, more=True)
    assert len(full["orders"]) == 163 and not full["more_orders"] and len(full["trades"]) == 260 and not full["more_trades"]
    page = client.get("/wallet?range=all").text
    orders = page.split('id="wallet-orders"')[1].split("</table>")[0]
    assert orders.count("<tr><td") == 103 and "3 open</i>" in page
    assert page.count("Load older</a>") == 3 and "more=1" in page                        # orders, trades, journal
    assert page.split('id="wallet-journal"')[1].split("</table>")[0].count("<tr><td") == 100
    older = client.get("/wallet?range=all&more=1").text
    assert older.split('id="wallet-orders"')[1].split("</table>")[0].count("<tr><td") == 163
    assert older.split('id="wallet-journal"')[1].split("</table>")[0].count("<tr><td") == 140 and "Load older</a>" not in older
    assert len(page) < len(older) * 0.75


def test_corp_blueprint_copies_counts_only_fees_for_the_blueprint_corps_jobs(client, db):
    """Wallet › Corp blueprint copies: the copying fees a character in the blueprint
    corporation paid for THAT corporation's copy jobs, month by month. Not counted: a copy of
    their own blueprint, a fee whose job the app never read (shown apart), and anything an
    alt-corporation character paid."""
    from app.models import Character, CherryCopyLog, Corporation, JobHistory, WalletJournal
    from app.services import cherry_contracts, wallet
    BP, ALT = 98000777, 98000888
    db.merge(Corporation(corporation_id=BP, name="Blueprint Holders"))
    from app.models import EntityName
    db.merge(EntityName(entity_id=BP, name="Blueprint Holders", category="corporation"))
    for cid, name, corp in ((501, "Main One", BP), (502, "Main Two", BP), (601, "Alt Builder", ALT)):
        db.merge(Character(character_id=cid, name=name, corporation_id=corp))
    cherry_contracts.choose(db, 501)                       # the tracked seller: their corporation holds the blueprints
    now = utcnow()

    def fee(i, who, isk, job, days=3, ref="copying"):
        db.add(WalletJournal(id=i, owner_type="character", owner_id=who, division=0, date=now - timedelta(days=days),
                             ref_type=ref, amount=-isk, context_id=job, context_id_type="industry_job_id"))

    def corp_job(jid, who):
        db.add(CherryCopyLog(job_id=jid, corporation_id=BP, installer_id=who, blueprint_type_id=1, runs=5, status="delivered",
                             start_date=now, end_date=now))
    corp_job(11, 501); corp_job(12, 501); corp_job(13, 502)
    db.add(JobHistory(job_id=14, owner_type="corporation", owner_id=BP, installer_id=502, activity_id=5, blueprint_type_id=1,
                      runs=1, status="delivered", start_date=now, end_date=now))             # read as a tracked corporation's job
    db.add(JobHistory(job_id=15, owner_type="character", owner_id=501, installer_id=501, activity_id=5, blueprint_type_id=1,
                      runs=1, status="delivered", start_date=now, end_date=now))             # their own blueprint
    fee(1, 501, 3e6, 11); fee(2, 501, 2e6, 12, days=70); fee(3, 502, 1e6, 13); fee(4, 502, 4e6, 14)
    fee(5, 501, 9e6, 15)                                   # own blueprint: not a corp copy
    fee(6, 501, 7e6, 99)                                   # job never read: shown apart, not counted
    fee(7, 601, 8e6, 11)                                   # an alt-corporation character: never counted
    fee(8, 501, 5e6, 11, ref="manufacturing")              # not a copying fee
    db.commit()
    got = wallet.corp_copies(db)
    assert (got["isk"], got["jobs"], got["corp"]) == (10e6, 4, "Blueprint Holders")
    assert [(c["name"], c["isk"], c["jobs"]) for c in got["chars"]] == [("Main One", 5e6, 2), ("Main Two", 5e6, 2)]
    assert got["own"] == {"isk": 9e6, "n": 1} and got["unmatched"] == {"isk": 7e6, "n": 1}
    assert len(got["months"]) >= 2 and sum(m["isk"] for m in got["months"]) == 10e6 and got["months"][0]["month"] >= got["months"][-1]["month"]
    page = client.get("/wallet").text
    panel = page.split('id="corp-copies"')[1].split("</section>")[0]
    assert "Corp blueprint copies" in panel and "Main One" in panel and "Main Two" in panel and "Alt Builder" not in panel
    assert "4 copy jobs" in panel and "1 unmatched" in panel and "1 own" in panel


def test_a_purchase_off_the_market_is_a_trade_and_not_an_order(client, seeded):
    """EVE files an on-the-spot purchase as an order that lasts 0 days. One whose trades are
    kept is in Trades once; one from before they were kept is listed there from the order."""
    from app.models import EntityName, WalletTransaction
    from app.services import market, wallet as w
    db = seeded
    for tid, name in ((34, "Tritanium"), (35, "Pyerite"), (36, "Mexallon")):
        if db.get(EntityName, tid) is None:
            db.add(EntityName(entity_id=tid, name=name, category="inventory_type"))
    market.store_order_history(db, "character", PILOT, [
        _closed(1, duration=90), _closed(2, type_id=35, days=5, duration=0), _closed(3, type_id=36, duration=0, price=70.0),
        _closed(4, type_id=36, duration=0, remain=1000)])              # the last one found nothing to buy
    db.add(WalletTransaction(transaction_id=1, owner_type="character", owner_id=PILOT, division=0, type_id=35, quantity=1000,
                             date=utcnow() - timedelta(days=5), unit_price=5.0, is_buy=True, location_id=60003760))
    db.commit()
    d = w.dealings(db)
    assert [r["name"] for r in d["orders"]] == ["Tritanium"] and d["n_orders"] == 1 and not d["more_orders"]
    assert [(t["name"], t["qty"], t["price"]) for t in d["trades"]] == [("Pyerite", 1000, 5.0), ("Mexallon", 1000, 70.0)]
    assert d["trades_since"] < d["sums_since"]
    assert [t["name"] for t in w.dealings(db, "mexa", "buy")["trades"]] == ["Mexallon"] and not w.dealings(db, side="sell")["trades"]
    orders = client.get("/wallet").text.split('id="wallet-orders"')[1].split("</table>")[0]
    assert "Tritanium" in orders and "Pyerite" not in orders and "Mexallon" not in orders
