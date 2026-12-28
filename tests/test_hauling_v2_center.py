"""Hauling v2 phase 4: the Command Center. The Board's lanes, the run for what is ticked,
the drawer, the simulator, the actions and the ORE look."""
import json
import re
from datetime import timedelta
from pathlib import Path

import pytest

from app.services.hauling_v2 import board, competitors, customers, pricing, quoting
from tests.test_assets import client  # noqa: F401 (fixture: signed in, csrf "t")
from tests.test_haul_plan import _world

APP = Path(__file__).resolve().parents[1] / "app" / "web"
HOME = 98000001
M = 1_000_000


def _loc(db, lid, sid, name):
    from app.models import Location
    db.add(Location(location_id=lid, name=f"{name} - Keepstar", kind="structure", system_id=sid, system_name=name))


def _contract(db, cid, *, issuer=9001, name="Regular", corp=5001, kind="courier", frm=102, to=104, volume=100_000.0,
              reward=0.0, price=0.0, collateral=0.0, status="outstanding", title=None, minutes=30):
    from app.db import utcnow
    from app.models import Contract, Customer
    if db.get(Customer, issuer) is None:
        db.add(Customer(character_id=issuer, name=name, corporation_id=corp, corporation_name=f"{name} Corp"))
    c = Contract(contract_id=cid, corporation_id=HOME, issuer_id=issuer, issuer_corp_id=corp, type=kind, status=status,
                 title=title, price_isk=price, reward_isk=reward, volume_m3=volume, collateral_isk=collateral,
                 start_location_id=frm, end_location_id=to if kind == "courier" else frm,
                 date_issued=utcnow() - timedelta(minutes=minutes), raw_json=json.dumps({"for_corporation": False}))
    db.add(c)
    db.flush()
    return c


@pytest.fixture()
def center(db):
    """AC2E-3 (1) . A (2) . B (3) . C-N4OD (4) . D (5) . E (6), 4 LY apart. Two couriers ready,
    one over the collateral cap, a purchase, an untrusted bulk order and a trusted bulk job."""
    from app.services import hauls
    _world(db)
    for lid, sid, name in ((101, 1, "AC2E-3"), (102, 2, "A"), (103, 3, "B"), (104, 4, "C-N4OD"), (105, 5, "D")):
        _loc(db, lid, sid, name)
    _contract(db, 1, frm=102, to=104, volume=100_000, reward=60 * M)                       # A -> C-N4OD
    _contract(db, 2, issuer=9002, name="Second", corp=5002, frm=105, to=103, volume=150_000, reward=70 * M)
    _contract(db, 3, issuer=9003, name="Rich", corp=5003, collateral=45e9)                 # over the 40B cap
    _contract(db, 4, issuer=9004, name="Seller", corp=5004, kind="item_exchange", price=50 * M, frm=101)
    _contract(db, 5, issuer=9005, name="Cold Caller", corp=5005, kind="item_exchange", frm=103, volume=80_000)
    a = _contract(db, 6, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=102, volume=120_000,
                  title="Bulk to C-N")
    b = _contract(db, 7, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=103, volume=300_000,
                  title="Bulk to C-N")
    customers.trust_sender(db, a)
    job = hauls.take_in(db, a, None)
    hauls.take_in(db, b, job)
    job.dest_system_id = 4
    db.commit()
    competitors.ensure_seeded(db)          # the one-time copy, so reads below only read
    return db, job


def _keys(lane):
    return [c["key"] for c in lane]


# ------------------------------------------------------------------ the Board

def test_the_board_sorts_everything_by_what_it_needs(center):
    db, job = center
    b = board.board(db)
    assert set(_keys(b["lanes"]["needs"])) == {"courier:3", "contract:4", "contract:5"}
    assert set(_keys(b["lanes"]["ready"])) == {"courier:1", "courier:2", f"job:{job.id}"}
    assert b["counts"] == {"needs": 3, "ready": 3, "flight": 0, "back": 0, "delivered": 0}
    cards = {c["key"]: c for lane in b["lanes"].values() for c in lane}
    assert cards["courier:3"]["pills"] == ["OVER CAP"] and cards["contract:4"]["pills"] == ["PURCHASE"]
    assert "UNTRUSTED" in cards["contract:5"]["pills"] and not cards["contract:5"]["selectable"]
    assert cards[f"job:{job.id}"]["sub"] == "2 pickups → C-N4OD" and cards[f"job:{job.id}"]["m3"] == 420_000
    assert cards["courier:1"]["sub"] == "A → C-N4OD" and cards["courier:1"]["selectable"]
    assert b["m3_ready"] == 670_000 and b["exposure"] == 0
    # a courier being flown is in flight and holds its collateral
    from app.models import Contract
    c = db.get(Contract, 1)
    c.status, c.collateral_isk = "in_progress", 5e9
    db.commit()
    b = board.board(db)
    assert "courier:1" in _keys(b["lanes"]["flight"]) and b["exposure"] == 5e9 and b["exposure_pct"] == 10
    # delivered, it is done: off the Board (the Ledger has it), not left sitting in Delivered
    from app.db import utcnow
    c.status, c.date_completed = "finished", utcnow()
    db.commit()
    b = board.board(db)
    assert "courier:1" not in [k for lane in b["lanes"].values() for k in _keys(lane)] and b["counts"]["delivered"] == 0


def test_ready_couriers_are_offered_as_a_pair_when_that_saves_fuel(center):
    db, _job = center
    pair = board.board(db)["pair"]
    assert pair and pair["ids"] == [2, 1] and pair["count"] == 2 and pair["saving"] > M
    run = board.plan_selection(db, [], [1, 2])
    assert run["saving"] == pytest.approx(pair["saving"])
    from app.models import Contract
    db.get(Contract, 2).status = "finished"
    db.commit()
    assert board.board(db)["pair"] is None                        # one courier: nothing to pair


# ------------------------------------------------------------------ the run

def test_ticked_cards_become_one_run_bulk_first_then_couriers_then_home(center):
    db, job = center
    run = board.plan_selection(db, [job.id], [1])
    assert not run["errors"] and run["stand_in"] and [p.kind for p in run["plans"]] == ["bulk", "couriers"]
    steps = run["steps"]
    assert [st["n"] for st in steps] == list(range(1, len(steps) + 1))
    jumps = [st for st in steps if st["kind"] == "jump"]
    assert jumps[0]["from"] == "AC2E-3" and jumps[-1]["to"] == "AC2E-3"             # out from home, home at the end
    assert steps[-1]["total_isk"] == pytest.approx(run["isk"]) and steps[-1]["total_ly"] == pytest.approx(run["ly"], abs=0.01)
    assert set(run["job_fuel"]) == {f"job:{job.id}", "courier:1"}
    assert sum(run["job_fuel"].values()) == pytest.approx(run["isk"])
    assert run["loads"] >= 2 and run["jumps"] == run["cyno_lights"] == len(jumps)
    assert run["fuel_lines"][0]["units"] == sum(sum(st["isotopes"].values()) for st in jumps)
    # pickups ticked as collected drop out of the run
    from app.services import hauls
    hauls.set_cleared(db, job, 103, True)
    db.commit()
    less = board.plan_selection(db, [job.id], [])
    assert {st["system"] for st in less["steps"] if st["kind"] == "load"} == {"A"}


def test_a_run_goes_around_a_system_for_this_plan_only(center):
    db, _job = center
    from app.services import jump
    for avoid, other in ((3, "A"), (2, "B")):
        run = board.plan_selection(db, [], [1], avoid=[avoid])            # A -> C-N4OD and home: 12 LY needs a midpoint
        landed = {st["to"] for st in run["steps"] if st["kind"] == "jump"}
        assert not run["errors"] and {"A", "B"} & landed - {"A"} <= {other}
        assert run["avoid"] == [(avoid, "B" if avoid == 3 else "A")]
    home = [st["to"] for st in board.plan_selection(db, [], [1], avoid=[3])["steps"] if st["kind"] == "jump"]
    assert "B" not in home and home[-1] == "AC2E-3"
    assert not {2, 3} & set(jump.jammed(db))                               # nothing was marked


def test_booking_a_run_splits_the_fuel_burnt_and_ticks_the_pickups(center):
    db, job = center
    from app.models import BulkCost
    from app.services import hauls
    from sqlalchemy import select
    run = board.plan_selection(db, [job.id], [1])
    assert board.book(db, run, 50 * M) == 2
    db.commit()
    rows = db.scalars(select(BulkCost)).all()
    assert sum(r.fuel_isk for r in rows) == pytest.approx(50 * M) and {r.kind for r in rows} == {"trip"}
    by = {("job", r.job_id) if r.job_id else ("courier", r.contract_id): r for r in rows}
    share = run["job_fuel"][f"job:{job.id}"] / run["isk"]
    assert by[("job", job.id)].fuel_isk == pytest.approx(50 * M * share) and by[("job", job.id)].m3 == 420_000
    assert by[("courier", 1)].m3 == 100_000
    assert hauls.cleared(job) == {102, 103}


# ------------------------------------------------------------------ the page

def test_the_command_center_page_shows_the_board_the_map_and_the_manifest(client, center):
    db, job = center
    page = client.get("/hauling-v2").text
    assert 'class="ore-hud hv"' in page and "/static/css/hauling-ore.css" in page and "/static/hauling-v2.js" in page
    for lane in ("Needs you", "Ready", "In flight", "Delivered"):
        assert f"<h2>{lane}<span" in page
    assert f'value="job:{job.id}"' in page and 'value="courier:1"' in page and 'value="contract:5"' not in page
    assert "OVER CAP" in page and "PURCHASE" in page and "UNTRUSTED" in page and "NO PILOT LINKED" in page
    assert re.search(r'k-l">Needs you</span><span class="k-v warn">3<', page) and "No selection" in page
    data = json.loads(re.search(r'id="hv-map-data">(.*?)</script>', page, re.S).group(1))
    flags = {n["n"]: n.get("f", "") for n in data["nodes"]}
    assert flags["AC2E-3"] == "oh" and flags["C-N4OD"] == "h" and data["jumps"] == [] and data["pilots"] == []
    # the sidebar: the Command Center is lit and the old Dashboard link is gone
    assert re.search(r'href="/hauling-v2" class="nav-item active"', page) and 'href="/hauling" ' not in page
    for gone in ("/hauling", "/hauling/revenue", "/hauling/breakdown", "/hauls/plan", "/hauls/quote"):
        assert client.get(gone, follow_redirects=False).status_code == 404, gone
    # looking at the page saved the one-time competitor copy, so later loads only read
    from app.services.hauling_v2.competitors import SEEDED_KEY
    from app.services.jump import _get_json
    db.expire_all()
    assert _get_json(db, SEEDED_KEY, False) is True


def test_ticking_cards_plans_them_on_the_page_and_as_a_partial(client, center):
    db, job = center
    page = client.get(f"/hauling-v2?job={job.id}&courier=1").text
    assert page.count('class="hv-card is-on"') == 2 and "No selection" not in page
    assert 'data-step="1"' in page and "Mark jammed" in page and "Book run" in page and "ORE REFIT" in page
    for preset in ("Auto", "One", "Two", "Three"):
        assert f">{preset}</button>" in page
    assert "Customize Parameters" not in page and "<i>Done in</i>" in page and "hv-pill-ore3" in page
    data = json.loads(re.search(r'id="hv-map-data">(.*?)</script>', page, re.S).group(1))
    assert data["jumps"] and data["jumps"][0]["n"] == 1 and data["range"] == 10.0
    part = client.get(f"/hauling-v2/plan?job={job.id}&courier=1").text
    assert "<html" not in part and 'data-step="1"' in part and f'data-query="job={job.id}&amp;courier=1"' in part
    assert 'id="hv-map-data"' in part
    empty = client.get("/hauling-v2/plan").text
    assert "No selection" in empty and "Book run" not in empty


def test_a_card_opens_as_a_drawer_with_the_three_prices(client, center):
    db, job = center
    from app.models import ContractItem, SdeType
    db.add_all([SdeType(type_id=34, name="Tritanium", group_id=18, category_id=4, volume=0.01),
                ContractItem(record_id=1, contract_id=6, type_id=34, quantity=12_000_000, unit_m3=0.01)])
    db.commit()
    d = client.get(f"/hauling-v2/card?key=job:{job.id}").text
    assert "<html" not in d and "Bulk Bob" in d and "Tritanium" in d and "120,000" in d
    for label in ("You", "Competitor · ", "Rate card", "Fuel", "Profit"):
        assert f"<dt>{label}" in d
    assert "TRUSTED" in d and "Open record" in d and f'/contracts/bulk/{job.id}' in d and "Re-price" in d
    # the job's code to paste into the return contract, and how much has come back
    assert f'data-clip="{job.code}"' in d and 'class="k-v" data-clip="' in d and "Return contract title" in d
    from app.models import BulkReturn, BulkReturnItem
    for c in job.live:
        c.status = "finished"
    db.add_all([BulkReturn(contract_id=900, job_id=job.id, how="code", status="outstanding", items_loaded=True),
                BulkReturnItem(contract_id=900, type_id=34, quantity=9_000_000)])
    db.commit()
    db.expire_all()
    back = board.card(db, f"job:{job.id}")["back"]
    assert back["pct"] == pytest.approx(0.75) and back["accepted"] == 0 and back["returns"] == 1
    assert back["missing"] == [{"name": "Tritanium", "qty": 3_000_000}]
    d = client.get(f"/hauling-v2/card?key=job:{job.id}").text
    assert "Contracted back" in d and ">75%<" in d and "OWED 3,000,000 Tritanium" in d
    cold = client.get("/hauling-v2/card?key=contract:5").text
    assert "Trust bulk requester" in cold and "Take in once" in cold and "Not a haul" in cold and "UNTRUSTED" in cold
    buy = client.get("/hauling-v2/card?key=contract:4").text
    assert "You pay" in buy and "Trust bulk requester" not in buy and "Take in once" not in buy
    courier = board.card(db, "courier:1")
    assert courier["strip"]["paid"] == 60 * M and courier["strip"]["you"] > 0
    assert courier["strip"]["vs_quote"] == pytest.approx(60 * M / courier["strip"]["you"] - 1)
    assert client.get("/hauling-v2/card?key=job:999").status_code == 404
    assert client.get("/hauling-v2/card?key=nonsense").status_code == 404


# ------------------------------------------------------------------ actions

def test_every_action_needs_the_csrf_token_and_only_returns_to_the_command_center(client, center):
    for path, data in (("/trust", {"contract_id": 5}), ("/take", {"contract_id": 5}), ("/not-haul", {"contract_id": 5}),
                       ("/jam", {"system_id": 3}), ("/book", {"fuel": "1m", "courier": 1}),
                       ("/sim/save", {"sim": "{}"}), ("/sim/unpin", {"sim_id": 1})):
        assert client.post(f"/hauling-v2{path}", data=data, follow_redirects=False).status_code == 403, path
    r = client.post("/hauling-v2/jam", data={"csrf": "t", "system_id": 3, "back": "//elsewhere.example/x"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/hauling-v2"


def test_trusting_a_sender_takes_their_contracts_into_a_job(client, center):
    db, _job = center
    from app.models import Contract
    r = client.post("/hauling-v2/trust", data={"csrf": "t", "contract_id": 5, "back": "/hauling-v2"}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    c = db.get(Contract, 5)
    assert c.job_id is not None and customers.profile_of(db, c).trusted
    b = board.board(db)
    assert "contract:5" not in _keys(b["lanes"]["needs"]) and f"job:{c.job_id}" in _keys(b["lanes"]["ready"])
    # not a haul: gone from the Board for good
    client.post("/hauling-v2/not-haul", data={"csrf": "t", "contract_id": 4})
    assert "contract:4" not in _keys(board.board(db)["lanes"]["needs"])


def test_marking_a_system_jammed_reroutes_and_can_be_cleared(client, center):
    db, _job = center
    from app.services import jump
    back = "/hauling-v2?courier=1"
    r = client.post("/hauling-v2/jam", data={"csrf": "t", "system_id": 3, "back": back}, follow_redirects=False)
    assert r.headers["location"] == back
    db.expire_all()
    assert 3 in jump.jammed(db)
    page = client.get(back).text
    data = json.loads(re.search(r'id="hv-map-data">(.*?)</script>', page, re.S).group(1))
    names = {i: n["n"] for i, n in enumerate(data["nodes"])}
    assert "B" not in {names[j["b"]] for j in data["jumps"]}
    assert {n["n"]: n.get("f", "") for n in data["nodes"]}["B"] == "j"
    client.post("/hauling-v2/jam", data={"csrf": "t", "system_id": 3, "on": 0})
    db.expire_all()
    assert 3 not in jump.jammed(db)


def test_booking_from_the_page_moves_the_job_along(client, center):
    db, job = center
    from app.models import BulkCost, Contract
    from sqlalchemy import select
    for cid in (6, 7):
        db.get(Contract, cid).status = "finished"                       # accepted in game
    db.commit()
    r = client.post("/hauling-v2/book", data={"csrf": "t", "job": job.id, "fuel": "42.5m", "collected": "1"},
                    follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.scalars(select(BulkCost.fuel_isk)).all() == [pytest.approx(42.5 * M)]
    b = board.board(db)
    assert f"job:{job.id}" in _keys(b["lanes"]["back"])                 # at the station, not the customer's yet
    assert f"job:{job.id}" not in _keys(b["lanes"]["delivered"]) and b["counts"]["back"] == 1
    assert 'data-lane="back"' in client.get("/hauling-v2").text
    bad = client.post("/hauling-v2/book", data={"csrf": "t", "job": job.id, "fuel": "lots"}, follow_redirects=False)
    assert bad.status_code == 303 and len(db.scalars(select(BulkCost)).all()) == 1


# ------------------------------------------------------------------ Quote & Simulate

def test_a_courier_simulation_prices_like_the_engine_and_draws_its_round_trip(client, center):
    db, _job = center
    from app.services.hauling_v2 import quoting
    sim = board.simulate(db, kind="courier", frm="a", to="c-n4od", m3=100_000)
    quote, plan = quoting.courier(db, "A", "C-N4OD", 100_000)
    assert sim["quote"].price == quote.price and sim["run"]["isk"] == pytest.approx(plan.isk)
    assert sim["label"] == "A → C-N4OD · 100,000 m³" and sim["strip"]["you"] == quote.total
    assert sim["discord"] == f"**A → C-N4OD · 100,000 m³**\nPrice: **{quote.price:,.0f} ISK**"
    assert str(round(quote.fuel)) not in sim["discord"]                      # nothing private in the message
    page = client.get("/hauling-v2?mode=quote&kind=courier&frm=A&to=C-N4OD&m3=100k").text
    assert 'list="hv-systems"' in page and '<option value="C-N4OD">' in page and 'data-act="from">Set pickup' in page
    assert 'class="ore-t hv-sum" data-nosort' in page and "hv-pill-econ" in page and 'class="hv-burn">−' in page
    assert 'data-confirm="Jam ' in page and "ore-foot" not in page
    assert 'data-step="2" data-system="A"' in page                 # a load step lights its system when picked
    assert "Your price" in page and f"{quote.price:,.0f}" in page and "Copy for Discord" in page
    assert "Turn into job" in page and 'data-step="1"' in page and "Book run" not in page
    assert 'aria-pressed="true">Quote &amp; Simulate</a>' in page and "<h2>Needs you" not in page
    over = client.get("/hauling-v2?mode=quote&kind=courier&frm=A&to=C-N4OD&m3=400k").text
    assert "Refused" in over and "Copy for Discord" not in over
    assert "Unknown system" in client.get("/hauling-v2?mode=quote&kind=courier&frm=Nowhere&to=C-N4OD&m3=1k").text
    assert "No simulation" in client.get("/hauling-v2?mode=quote").text
    # isk per m³: on the card, and on every loaded jump (the shares add back up to the price)
    assert sim["strip"]["you_m3"] == pytest.approx(quote.total / 100_000) and sim["strip"]["competitor_m3"] > 0
    loaded = [st for st in sim["run"]["steps"] if st["kind"] == "jump" and st["loaded"]]
    assert loaded and all(st["rate"] > 0 and st["fuel_m3"] >= 0 for st in loaded)
    assert sum(st["rate"] * st["m3_on"] for st in loaded) == pytest.approx(quote.total)
    assert all("rate" not in st for st in sim["run"]["steps"] if st["kind"] == "jump" and not st["loaded"])
    assert 'class="hv-per num"' in page and page.count('<em class="per">') >= 2 and 'class="st-rate"' in page   # isk/m³ beside you, competitor, rate card
    # the price explained: each step from the competitor to the final price, with the setting that moves it
    assert "data-why" in page and '<dialog class="hv-why-dlg"' in page and "<th>Undercut</th>" in page and 'class="lever">Undercut %' in page
    assert 'data-wi="undercut"' in page and 'data-wi="flat"' in page and "<details" not in page.split('hv-why-dlg')[1].split("</dialog>")[0]
    bulk_page = client.get("/hauling-v2?mode=quote&kind=bulk&to=C-N4OD&pickups=A+120k%0AB+300k").text
    assert "<th>Bulk handling</th>" in bulk_page and 'data-sort-key="hv2.why.loads"' in bulk_page and 'data-wi="handling"' in bulk_page


def test_a_bulk_simulation_reads_pickup_lines_and_pasted_items(client, center):
    db, _job = center
    from app.models import MarketPrice, SdeType
    assert board.read_pickups("A 120k\nB 300,000; junk\n") == ([("A", 120_000.0), ("B", 300_000.0)], ["junk"])
    sim = board.simulate(db, kind="bulk", to="C-N4OD", pickups=[("A", 120_000), ("B", 300_000)])
    assert sim["quote"].kind == "bulk" and sim["label"] == "A + B → C-N4OD · 420,000 m³" and sim["run"]["loads"] >= 2
    page = client.get("/hauling-v2?mode=quote&kind=bulk&to=C-N4OD&pickups=A+120k%0AB+300k%0Ajunk").text
    assert f"{sim['quote'].price:,.0f}" in page and "UNREAD · junk" in page and "LOADS" in page
    db.add_all([SdeType(type_id=34, name="Tritanium", group_id=18, category_id=4, volume=0.01),
                MarketPrice(type_id=34, jita_buy=4.0, jita_sell=5.0, source="test")])
    db.commit()
    items = board.read_items(db, "Tritanium\t10,000,000\nMystery Box\t3\nnot a line")
    assert items["m3"] == 100_000 and items["value"] == 50 * M and items["lines"] == 2
    assert items["unknown"] == ["not a line", "Mystery Box"]


def test_bulk_pickups_are_rows_of_m3_or_a_janice_link_and_courier_takes_a_link_too(client, center, monkeypatch):
    """Items folded into Bulk: each pickup row is a system and its m³ or a Janice link; Courier
    has an optional Janice box that fills the volume and the collateral (Jita sell)."""
    db, _job = center
    from app.services.hauling_v2 import discord_quotes
    asked = []
    monkeypatch.setattr(discord_quotes, "tally_items",
                        lambda db, text: asked.append(text) or {"m3": 300_000.0, "value": 2e9, "lines": 7, "code": "AbC123"})
    board._JANICE_SEEN.clear()
    assert board.pickup_rows("A 120k\nB https://janice.e-351.com/a/AbC123\nC") == [
        ("A", "120k"), ("B", "https://janice.e-351.com/a/AbC123"), ("C", "")]
    link = "https://janice.e-351.com/a/AbC123"
    got = board.resolve_pickups(db, f"A 120k\nB {link}\njunk x")
    assert got[0] == [("A", 120_000.0), ("B", 300_000.0)] and got[1] == ["junk x"] and got[2][0]["system"] == "B"
    assert board.resolve_pickups(db, f"B {link}")[0] == [("B", 300_000.0)] and asked == [link]      # read once, then remembered
    sim = board.simulate(db, kind="bulk", to="C-N4OD", pickups=[("A", 120_000), ("B", 300_000)])
    page = client.get("/hauling-v2", params={"mode": "quote", "kind": "bulk", "to": "C-N4OD", "ps": ["A", "B", ""],
                                             "pv": ["120k", link, ""]}).text
    assert f"{sim['quote'].price:,.0f}" in page and "300,000 m³" in page and "<b>Janice</b>" in page
    assert page.count('name="ps"') == 3 and f'value="{link}"' in page and "data-addrow" in page    # two rows kept, one blank
    assert ">Items</a>" not in page and "<textarea name=" not in page          # rows are what's sent; the paste box only fills them
    # a refused link leaves that row unread, the rest still prices
    board._JANICE_SEEN.clear()
    assert board.resolve_pickups(db, f"A 1k\nB {link}", may_janice=lambda: False)[1][0].startswith("B · too many Janice links")
    # Courier: the link fills volume and collateral; typed values win
    board._JANICE_SEEN.clear()
    seen = []
    real = board.simulate
    monkeypatch.setattr(board, "simulate", lambda db, **kw: seen.append(kw) or real(db, **kw))
    page = client.get("/hauling-v2", params={"mode": "quote", "kind": "courier", "frm": "A", "to": "C-N4OD", "janice": link}).text
    assert seen[-1]["m3"] == 300_000.0 and seen[-1]["collateral"] == 2e9 and "Your price" in page and 'name="janice"' not in page and f'value="{link}"' in page
    client.get("/hauling-v2", params={"mode": "quote", "kind": "courier", "frm": "A", "to": "C-N4OD", "janice": link,
                                      "m3": "100k", "collateral": "1b"})
    assert seen[-1]["m3"] == 100_000.0 and seen[-1]["collateral"] == 1e9
    from app.services.hauling_v2 import janice

    def boom(db, text):
        raise janice.JaniceError("Janice didn't answer")
    board._JANICE_SEEN.clear()
    monkeypatch.setattr(discord_quotes, "tally_items", boom)
    assert "Janice · Janice didn" in client.get("/hauling-v2", params={"mode": "quote", "kind": "courier", "frm": "A",
                                                                         "to": "C-N4OD", "janice": link}).text


def test_a_simulation_can_be_saved_or_pinned_to_the_board_as_expected_work(client, center):
    db, _job = center
    from app.models import HaulPriceSnapshot
    from sqlalchemy import select
    sim = board.simulate(db, kind="courier", frm="D", to="C-N4OD", m3=200_000)["sim"]
    r = client.post("/hauling-v2/sim/save", data={"csrf": "t", "sim": json.dumps(sim), "back": "/hauling-v2?mode=quote"},
                    follow_redirects=False)
    assert r.headers["location"] == "/hauling-v2?mode=quote"
    db.expire_all()
    saved = db.scalars(select(HaulPriceSnapshot)).all()
    assert len(saved) == 1 and saved[0].source == "quote" and saved[0].label == "D → C-N4OD · 200,000 m³"
    assert not board.pinned(db)                                               # saved only: in the Ledger, not on the Board
    client.post("/hauling-v2/sim/save", data={"csrf": "t", "sim": json.dumps(sim), "pin": 1, "name": "Friday run"})
    db.expire_all()
    (row, kept), = board.pinned(db)
    ready = {c["key"]: c for c in board.board(db)["lanes"]["ready"]}
    assert ready[f"sim:{row.id}"]["pills"] == ["EXPECTED"] and ready[f"sim:{row.id}"]["title"] == "Friday run"
    run = board.plan_selection(db, [], [], [row.id])
    assert not run["errors"] and f"sim:{row.id}" in run["job_fuel"]
    assert board.book(db, run, 10 * M) == 0                                   # nothing real to book fuel to
    assert "Remove" in client.get(f"/hauling-v2/card?key=sim:{row.id}").text
    client.post("/hauling-v2/sim/unpin", data={"csrf": "t", "sim_id": row.id})
    db.expire_all()
    assert not board.pinned(db)
    bad = client.post("/hauling-v2/sim/save", data={"csrf": "t", "sim": "[1]"}, follow_redirects=False)
    assert bad.status_code == 400


def test_an_old_bulk_job_goes_back_through_the_simulator(client, center):
    db, job = center
    job.status, job.agreed_reward_isk = "closed", 90 * M
    db.commit()
    assert [j.id for j in board.old_jobs(db)] == [job.id]
    r = board.reprice(db, job)
    assert r["charged"] == 90 * M and r["difference"] == pytest.approx(90 * M - r["quote"].price)
    assert r["strip"]["paid"] == 90 * M and r["run"]["steps"]
    page = client.get(f"/hauling-v2?mode=quote&kind=old&reprice={job.id}").text
    assert "Engine price" in page and "<dt>Charged</dt>" in page and f"{r['quote'].price:,.0f}" in page
    table = client.get("/hauling-v2?mode=quote&kind=old&all=1").text
    assert 'class="ore-t sortable"' in table and "1 priced" in table and "Bulk Bob" in table


# ------------------------------------------------------------------ the look

def test_the_stylesheet_is_scoped_and_the_fonts_are_bundled():
    root = APP / "static"
    text = (root / "css" / "hauling-ore.css").read_text()
    css = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    css = re.sub(r"@keyframes[^{]*\{(?:[^{}]*\{[^}]*\})*\s*\}", "", css)
    css = re.sub(r"@media[^{]*\{", "", css)
    sels = [s.strip() for b in re.findall(r"([^{}]+)\{", css) for s in b.split(",") if s.strip()]
    assert sels and all(re.match(r"^\.ore-hud(\s|$|[.:\[])", s) for s in sels)
    assert "border-radius: 2px" in text and not re.search(r"border-radius:\s*(?!2px|0)\d", text)      # 2px corners only
    assert not re.search(r"blue|#[0-9a-f]{0,2}[0-9a-f]{2}ff\b|gradient", text, re.I)
    base = (root / "css" / "ore.css").read_text()
    for f in re.findall(r'url\("\.\./fonts/([^"]+)"\)', base):
        assert (root / "fonts" / f).exists()
    js = (root / "hauling-v2.js").read_text()
    assert "http://" not in js.replace("http://www.w3.org/2000/svg", "") and "https://" not in js


def test_the_pages_carry_no_tooltips_and_no_explainer_paragraphs():
    for name in ("hauling_v2.html", "partials/hv2_run.html", "partials/hv2_card.html"):
        html = (APP / "templates" / name).read_text()
        assert "title=" not in html and "<p>" not in html and "<p " not in html, name
        for m in re.finditer(r"<table([^>]*)>", html):
            assert "sortable" in m.group(1) or "data-nosort" in m.group(1)
    page = (APP / "templates" / "hauling_v2.html").read_text()
    assert 'class="ore-hud hv"' in page and "css/ore.css" in page and "hauling-ore.css" in page


def test_the_map_data_marks_hubs_tether_and_jammed_systems(center):
    db, _job = center
    from app.models import Setting
    from app.services import jump
    from app.services.hauling_v2.planner import KICKOUT_KEY, TETHER_KEY
    db.add_all([Setting(key=TETHER_KEY, value=json.dumps([2])), Setting(key=KICKOUT_KEY, value=json.dumps([5]))])
    jump.set_jammed(db, 6, "")
    db.commit()
    s = pricing.load_settings(db)
    pilots, stand_in = board.crew(db, s)
    run = board.plan_selection(db, [], [1])
    data = board.map_payload(db, run["steps"], pilots, stand_in, s)
    flags = {n["n"]: n.get("f", "") for n in data["nodes"]}
    assert (flags["AC2E-3"], flags["A"], flags["C-N4OD"], flags["D"], flags["E"]) == ("oh", "t", "h", "k", "j")
    assert "H" in flags and [j["n"] for j in data["jumps"]] == [st["n"] for st in run["steps"] if st["kind"] == "jump"]
    assert data["nodes"][data["home"]]["n"] == "AC2E-3" and data["gates"] == [] and not data["schematic"]
    for w in data["pilots"]:                                  # the hover shows how far each hull is from a system
        assert len(w["ly"]) == len(data["nodes"]) and w["ly"][w["at"]] == 0
    solo = board.map_payload(db, run["steps"], [board.quoting.reference_pilot(s)] if stand_in else pilots[:1], False, s)
    names = [n["n"] for n in solo["nodes"]]
    assert solo["pilots"][0]["ly"][names.index("A")] == pytest.approx(4.0, abs=0.05)


def test_bulk_and_item_quotes_price_as_the_chosen_customer(client, center, monkeypatch):
    """Bulk and From items honour Customer (Cherry, Initiative, Outside) as the courier quote and
    the Discord bot do; they used to price everyone as Initiative."""
    seen = []
    real = board.simulate
    monkeypatch.setattr(board, "simulate", lambda db, **kw: seen.append(kw.get("tier")) or real(db, **kw))
    client.get("/hauling-v2?mode=quote&kind=bulk&to=C-N4OD&pickups=A+120k&tier=cherry")
    client.get("/hauling-v2", params={"mode": "quote", "kind": "bulk", "to": "C-N4OD", "tier": "cherry",
                                      "ps": ["A", "B"], "pv": ["60k", "70k"]})
    assert len(seen) == 2 and set(seen) == {"cherry"}
    page = client.get("/hauling-v2?mode=quote&kind=bulk").text
    assert 'name="tier"' in page and ">Previous</a>" in page and "hv-tiers" in page and ">CDSY</label>" in page
    assert 'name="ps"' in page and 'data-act="addpick"' not in page
    old = client.get("/hauling-v2?mode=quote&kind=items").text                 # an old Items link opens Courier
    assert "m³ or Janice link" in old and 'name="frm"' in old and ">Hub<" in client.get("/hauling-v2?mode=quote&kind=bulk").text


def test_a_janice_link_reads_as_its_items(client, center, monkeypatch):
    db, _job = center
    from app.models import SdeType
    from app.services import prices
    db.add(SdeType(type_id=34, name="Tritanium", group_id=18, category_id=4, volume=0.01))
    db.commit()
    asked = []
    monkeypatch.setattr(prices, "janice_appraisal", lambda code, key=None: asked.append(code) or "Tritanium\t1000000")
    items = board.read_items(db, "https://janice.e-351.com/a/AbC123")
    assert asked == ["AbC123"] and items["m3"] == 10_000 and items["janice"].endswith("/a/AbC123")
    def boom(code, key=None):
        raise ValueError("Janice links need the Janice API key (Setup › Pricing)")
    monkeypatch.setattr(prices, "janice_appraisal", boom)
    assert "API key" in board.read_items(db, "janice.e-351.com/a/x")["error"]
    assert board.read_items(db, "Tritanium 5 janice.e-351.com/a/x").get("janice") == ""   # a link inside a paste is just text


def test_a_jump_job_with_every_pickup_collected_is_still_a_jump_job(center):
    """Collected pickups drop out of the stops; that must not turn the job into freighter work
    (its hull loads were packed into 1M m³ freighter holds)."""
    from app.services import hauls
    db, job = center
    for c in job.live:
        hauls.set_cleared(db, job, c.start_location_id, True)
    db.commit()
    hub, stops, _places = board._job_stops(db, job)
    assert not stops and not board.is_local(job, hub)
    _lane, card = board._job_card(db, job)
    assert "IN-SYSTEM" not in card["pills"] and not card["selectable"]


def test_only_a_job_whose_pickups_all_sit_in_the_destination_is_local(center):
    db, job = center                                  # pickups in A (2) and B (3)
    assert not board.is_local(job, db.get(board.MapSystem, 4))
    assert not board.is_local(job, db.get(board.MapSystem, 2))      # B is still a jump away
    assert not board.is_local(job, None)


def test_a_card_with_the_hub_price_under_floor_flag_opens(client, center, monkeypatch):
    """The flag's hover reads the card's own fields: it broke the card and the job's record
    (500, 'dict object has no attribute price')."""
    db, job = center
    from app.services.hauling_v2 import pricing as pr
    for name in ("courier_quote", "bulk_quote"):
        real = getattr(pr, name)

        def flagged(*a, _real=real, **kw):
            q = _real(*a, **kw)
            q.flags.append(pr.FLAG_HUB_UNDER_FLOOR)
            return q
        monkeypatch.setattr(pr, name, flagged)
    for url in (f"/hauling-v2/card?key=job:{job.id}", f"/contracts/bulk/{job.id}"):
        r = client.get(url)
        assert r.status_code == 200, (url, r.status_code)
        assert "HUB PRICE UNDER FLOOR" in r.text and "fuel + min profit" in r.text and "Short by" in r.text, url


def test_a_card_offers_the_customers_tracking_link_when_the_site_is_set_up(client, center, monkeypatch):
    db, job = center
    assert board.tracking_link(db, f"job:{job.id}") is None                                    # no site: no link
    assert "Tracking link" not in client.get(f"/hauling-v2/card?key=job:{job.id}").text
    from app.config import get_settings
    s = get_settings()
    with monkeypatch.context() as m:                     # the site set up (only for the link itself:
        for k, v in (("link_client_id", "id"), ("link_client_secret", "s"),          # the app then serves /link only
                     ("link_base_url", "https://haul.example.test"),                 # to that host, not this test's)
                     ("session_secret", "a-long-enough-test-secret-for-the-site-0123456789")):
            m.setattr(s, k, v)
        links = {k: board.tracking_link(db, k) for k in (f"job:{job.id}", "contract:1", "courier:1", "contract:5", "sim:3", "contract:999999")}
        part = next(iter(job.contracts))
        links["part"] = board.tracking_link(db, f"contract:{part.contract_id}")
    assert links[f"job:{job.id}"] == f"https://haul.example.test/order/b{job.id}"
    assert links["contract:1"] == "https://haul.example.test/order/c1"                       # a courier
    assert links["courier:1"] == links["contract:1"]                                           # by its card's key too
    assert links["contract:5"] is None                                                         # an item exchange of no job
    assert links["part"] == f"https://haul.example.test/order/b{job.id}"                     # a bulk job's contract: the job
    assert links["sim:3"] is None and links["contract:999999"] is None
    monkeypatch.setattr(board, "tracking_link", lambda db, key: f"https://haul.example.test/order/b{job.id}")
    d = client.get(f"/hauling-v2/card?key=job:{job.id}").text
    assert "Tracking link" in d and f'data-copy="https://haul.example.test/order/b{job.id}"' in d and "Copy link" in d
    assert f'href="/hauling-v2/preview?key=job%3A{job.id}"' in d and "View as customer" in d


def test_two_jobs_running_opposite_ways_get_one_pair_quote(center, client):  # noqa: F811
    db, _job = center
    from app.services import hauls
    out_c = _contract(db, 20, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=101, volume=600_000)
    back_c = _contract(db, 21, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=104, volume=200_000)
    big, small = hauls.take_in(db, out_c, None), hauls.take_in(db, back_c, None)
    big.dest_system_id, small.dest_system_id = 4, 1
    db.commit()
    run = board.plan_selection(db, [big.id, small.id], [])
    q = board.pair_quote(db, run)
    assert q is not None and [j["id"] for j in q["out"]["jobs"]] == [big.id] and [j["id"] for j in q["back"]["jobs"]] == [small.id]
    assert (q["out"]["from"], q["out"]["to"], q["back"]["to"]) == ("AC2E-3", "C-N4OD", "AC2E-3")
    singles = [quoting.reprice_job(db, j)["quote"].price for j in (big, small)]
    assert q["price"] == pytest.approx(sum(singles)) and q["fuel"] == pytest.approx(run["isk"])
    assert q["profit"] == pytest.approx(q["price"] - q["fuel"]) and q["saving"] == pytest.approx(q["separate"] - q["fuel"])
    assert board.pair_quote(db, board.plan_selection(db, [big.id], [])) is None          # one job: its own card
    page = client.get(f"/hauling-v2/plan?job={big.id}&job={small.id}").text
    assert "Pair quote" in page and "data-pair-disc" in page and "Copy quote" in page and f'data-clip="{q["price"]:.0f}"' in page
    assert "Pair quote" not in client.get(f"/hauling-v2/plan?job={big.id}").text
    js = (Path(__file__).resolve().parents[1] / "app/web/static/hauling-v2.js").read_text()
    assert "[data-pair-disc]" in js and "Two-way haul" in js


def test_view_as_customer_hands_a_ticket_to_the_hauling_site(client, center, monkeypatch):
    db, job = center
    from types import SimpleNamespace
    from urllib.parse import unquote

    from app.services.hauling_v2 import preview
    from app.web.routes import hauling_v2 as routes
    assert client.get(f"/hauling-v2/preview?key=job:{job.id}", follow_redirects=False).headers["location"] == "/hauling-v2"
    monkeypatch.setattr(routes, "get_settings", lambda: SimpleNamespace(link_ready=True, link_root="https://haul.example.test"))
    loc = client.get(f"/hauling-v2/preview?key=job:{job.id}", follow_redirects=False).headers["location"]
    assert loc.startswith("https://haul.example.test/preview?t=")
    assert preview.read(unquote(loc.split("t=", 1)[1])) == (9006, f"b{job.id}")       # the sender: no customer group
    group = customers.create_group(db)
    customers.link(db, group, "character", 9100, "Bob Main", head=True)
    customers.link(db, group, "character", 9006, "Bulk Bob")
    db.commit()
    loc = client.get(f"/hauling-v2/preview?key=job:{job.id}", follow_redirects=False).headers["location"]
    assert preview.read(unquote(loc.split("t=", 1)[1])) == (9100, f"b{job.id}")       # their main, as they'd sign in
    loc = client.get(f"/hauling-v2/preview?gid={group.id}", follow_redirects=False).headers["location"]
    assert preview.read(unquote(loc.split("t=", 1)[1])) == (9100, "")
    assert "View as customer" in client.get(f"/discord/customers/{group.id}").text


def test_a_pair_quote_saves_one_link_for_the_customer(client, center, monkeypatch):
    db, _job = center
    from types import SimpleNamespace

    from app.models import HaulPairLink
    from app.services import hauls
    from app.services.hauling_v2 import preview
    from app.web.routes import hauling_v2 as routes
    a = _contract(db, 22, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=101, volume=600_000)
    b = _contract(db, 23, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=104, volume=200_000)
    big, small = hauls.take_in(db, a, None), hauls.take_in(db, b, None)
    big.dest_system_id, small.dest_system_id = 4, 1
    db.commit()
    page = client.get(f"/hauling-v2/plan?job={big.id}&job={small.id}").text
    assert "Save and copy link" in page and f'data-out="{big.id}"' in page and f'data-back="{small.id}"' in page
    form = {"csrf": "t", "out": big.id, "back": small.id, "discount": "40"}
    assert client.post("/hauling-v2/pair/link", data=form).status_code == 400                # no site: no link
    monkeypatch.setattr(routes, "get_settings", lambda: SimpleNamespace(link_ready=True, link_root="https://haul.example.test"))
    assert client.post("/hauling-v2/pair/link", data={**form, "csrf": "x"}).status_code == 403
    d = client.post("/hauling-v2/pair/link", data=form).json()
    row = db.get(HaulPairLink, d["id"])
    assert d["url"] == f"https://haul.example.test/order/p{row.id}" and row.discount == pytest.approx(.4)
    assert client.post("/hauling-v2/pair/link", data={**form, "back": big.id}).status_code == 400
    assert preview.for_key(db, f"pair:{row.id}") == (9006, f"p{row.id}")


def test_a_two_way_job_splits_by_direction_and_an_in_system_contract_is_its_own_job(center, client):  # noqa: F811
    """Gotime's BBC5-F823: C-N4OD → AC2E-3 and AC2E-3 → C-N4OD (that station's own drop-off),
    plus an AC2E-3 → AC2E-3 freighter job issued minutes earlier and grouped in by time. The
    freighter contract becomes a job of its own (with its pickup tick). The two directions
    become two jobs, the bigger keeping the code: each has its own return, and together they
    get the pair quote (a discount on the smaller one, one link for the customer)."""
    db, _job = center
    from app.models import BulkJob, Contract
    from app.services import hauls
    _loc(db, 106, 1, "AC2E-3 Party Hub")                     # a second station in AC2E-3
    a = _contract(db, 30, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=104, volume=600_000)
    b = _contract(db, 31, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=101, volume=300_000)
    c = _contract(db, 32, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=106, volume=200_000,
                  status="finished")
    job = hauls.take_in(db, c, None)
    hauls.take_in(db, a, job)
    hauls.take_in(db, b, job)
    job.dest_system_id, job.dest_override = 1, True           # AC2E-3
    b.drop_system_id, b.drop_manual = 4, True                # this station's goods go to C-N4OD
    hauls.set_cleared(db, job, 106, True)                    # the freighter job's pickup, ticked
    code = job.code
    db.commit()
    client.get(f"/contracts/bulk/{job.id}")                  # opening it reads the drop-offs and splits
    db.expire_all()
    job_of = lambda cid: db.get(BulkJob, db.get(Contract, cid).job_id)   # noqa: E731
    out, back, local = job_of(30), job_of(31), job_of(32)
    assert out.id == job.id and out.code == code and [x.contract_id for x in out.live] == [30]
    assert len({out.id, back.id, local.id}) == 3 and back.dest_system_id == 4 and out.dest_system_id == 1
    assert hauls.cleared(local) == {106} and not hauls.cleared(out) and hauls.summary(db, out)["m3_hauled"] == 0
    assert hauls.partner(db, out).id == back.id and hauls.partner(db, back).id == out.id
    assert quoting.reprice_job(db, local)["local"]                                       # the freighter job, by itself
    page = client.get(f"/contracts/bulk/{out.id}").text
    assert f"/hauling-v2?job={out.id}&job={back.id}" in page and f"Plan both · {back.code}" in page
    q = board.pair_quote(db, board.plan_selection(db, [out.id, back.id], []))
    assert q is not None and [j["id"] for j in q["back"]["jobs"]] == [back.id]           # the smaller way takes the discount
    assert q["fuel"] <= q["separate"]


def test_a_job_with_two_drop_offs_that_dont_pair_prices_every_part(center):  # noqa: F811
    """Two drop-offs that aren't a two-way pair stay one job, priced to each drop-off, with
    apart against together."""
    db, _job = center
    from app.services import hauls
    a = _contract(db, 40, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=102, volume=600_000)
    b = _contract(db, 41, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=103, volume=300_000)
    job = hauls.take_in(db, a, None)
    hauls.take_in(db, b, job)
    job.dest_system_id, job.dest_override = 1, True
    b.drop_system_id, b.drop_manual = 4, True
    db.commit()
    assert hauls.split_job(db, job) == 0
    r = quoting.reprice_job(db, job)
    assert r["error"] is None and set(r["hubs"]) == {"AC2E-3", "C-N4OD"} and r["apart"]["jobs"] == 2
    # never quoted above sending each drop-off as its own job
    assert r["quote"].price <= r["apart"]["price"] + 0.5
    assert bool(r["together"].get("priced_apart")) == (r["together"]["price"] > r["apart"]["price"] + 0.5)
    # each contract priced on its own lane
    assert set(r["per_contract"]) == {40, 41} and all(v["price"] > 0 for v in r["per_contract"].values())
    assert r["per_contract"][41]["lane"].endswith("→ C-N4OD")
    # the board plans each contract to its own drop-off, not all to the job's
    _hub, lanes, _p = board._job_lanes(db, job)
    assert set(lanes) == {1, 4}
    run = board.plan_selection(db, [job.id], [])
    assert not run["errors"]
    lane, card = board._job_card(db, job)
    assert "AC2E-3" in card["sub"] and "C-N4OD" in card["sub"]


def test_a_reprocessing_job_gives_back_minerals_not_its_loot(center, client):  # noqa: F811
    """Loot hauled to AC2E-3, reprocessed at the Tatara (ore 90.6%, items 55%), moved to the
    Sotiyo and the minerals contracted back. The loot is never owed, the minerals are never
    extra, the job closes on them, and the in-system move of what came out is in the price."""
    db, _job = center
    from app.models import BulkReturn, BulkReturnItem, ContractItem, Location
    from app.models.manufacturing import SdeType, SdeTypeMaterial
    from app.services import hauls, jump
    from app.services.hauling_v2 import pricing, reprocess
    db.add_all([SdeType(type_id=1230, name="Veldspar", group_id=462, category_id=25, portion_size=100, volume=0.1),
                SdeType(type_id=3001, name="Loot Gun", group_id=55, category_id=7, portion_size=1, volume=5),
                SdeType(type_id=5000, name="Odd Thing", group_id=1, category_id=4, portion_size=1, volume=1),
                SdeType(type_id=34, name="Tritanium", group_id=18, category_id=4, portion_size=1, volume=0.01),
                SdeType(type_id=35, name="Pyerite", group_id=18, category_id=4, portion_size=1, volume=0.01),
                SdeTypeMaterial(type_id=1230, material_type_id=34, quantity=400),
                SdeTypeMaterial(type_id=3001, material_type_id=34, quantity=100),
                SdeTypeMaterial(type_id=3001, material_type_id=35, quantity=50)])
    db.add(Location(location_id=107, name="AC2E-3 - Sotiyo Works", kind="structure", system_id=1, system_name="AC2E-3"))
    k = _contract(db, 50, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=104, volume=500_000,
                  status="finished")
    db.add_all([ContractItem(record_id=950, contract_id=50, type_id=1230, quantity=1050, is_included=True),
                ContractItem(record_id=951, contract_id=50, type_id=3001, quantity=3, is_included=True),
                ContractItem(record_id=952, contract_id=50, type_id=5000, quantity=2, is_included=True)])
    job = hauls.take_in(db, k, None)
    job.dest_system_id, job.dest_override = 1, True
    db.commit()
    plain = quoting.reprice_job(db, job)["quote"].price
    r = client.post(f"/hauls/{job.id}/reprocess", data={"csrf": "t", "on": 1, "move": 1}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    s = pricing.load_settings(db)
    want = reprocess.plan(db, job)["expected"]
    # 10 portions of ore at 90.6%, 50 ore left over; 3 guns at 55%; the odd thing as it is
    assert want == {34: 3624 + 165, 35: 82, 1230: 50, 5000: 2}
    assert quoting.reprice_job(db, job)["quote"].price == plain                    # no output station yet: no move
    jump._set_json(db, pricing.SETTINGS_KEY, {"reprocess_station": "Sotiyo"})
    db.commit()
    rp = reprocess.plan(db, job)
    assert rp["move"] == "AC2E-3 - Sotiyo Works" and rp["m3"] > 0
    priced = quoting.reprice_job(db, job)["quote"]
    assert priced.price == pytest.approx(plain + rp["m3"] * s.local_rate) and priced.terms["reprocess_m3"] == rp["m3"]
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "Reprocess · ON" in page and "Move to AC2E-3 - Sotiyo Works · ON" in page and "Tritanium" in page
    # the minerals contracted back at the Sotiyo: an exact match, the loot never owed
    db.add(BulkReturn(contract_id=990, job_id=job.id, how="code", type="item_exchange", status="finished",
                      system_id=1, items_loaded=True))
    db.add_all([BulkReturnItem(contract_id=990, type_id=t, quantity=n) for t, n in want.items()])
    db.commit()
    v = hauls.verify(db, job)
    assert v["ok"] and not v["issues"]
    assert hauls.summary(db, job)["returned_pct"] == pytest.approx(1.0)
    assert board._job_card(db, job)[0] == "delivered"        # all contracted back: nothing left for you to do
    # EVE rounds each stack down: a unit short of a mineral is rounding, not owed
    from sqlalchemy import select
    it = db.scalar(select(BulkReturnItem).where(BulkReturnItem.contract_id == 990, BulkReturnItem.type_id == 34))
    it.quantity -= 1
    db.commit()
    db.expire_all()
    v = hauls.verify(db, job)
    assert v["ok"] and next(ln for ln in v["lines"] if ln["type_id"] == 34)["rounding"] == 1
    assert "ROUNDING −1" in client.get(f"/contracts/bulk/{job.id}").text
    it.quantity -= 5                                     # well past rounding: owed
    db.commit()
    db.expire_all()
    assert "short" in hauls.verify(db, job)["issues"]
    it.quantity += 6
    db.commit()
    back = board._handed_back(db, job)                  # the board card checks the minerals too
    assert back["pct"] == pytest.approx(1.0) and back["accepted"] == pytest.approx(1.0)
    assert back["missing"] == [] and back["extra"] == []
    assert hauls.close_out(db, job) and job.status == "delivered"


def test_the_drawer_counts_a_simulation_for_a_customer_and_the_hub_can_undo_it(center, client):  # noqa: F811
    db, _job = center
    from app.services.hauling_v2 import customers
    sim = board.simulate(db, kind="bulk", to="C-N4OD", pickups=[("AC2E-3", 300_000.0)])
    row = board.save_simulation(db, sim["sim"], pin=True, name="By hand")
    g = customers.create_group(db, name="Someone")
    db.commit()
    drawer = client.get(f"/hauling-v2/card?key=sim:{row.id}").text
    assert 'action="/hauling-v2/sim/count"' in drawer and "Someone" in drawer
    r = client.post("/hauling-v2/sim/count", data={"csrf": "t", "sim_id": row.id, "gid": g.id, "paid": "350m"},
                    follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert board.counted_of(db.get(type(row), row.id)) ["paid"] == 350_000_000
    hubpage = client.get(f"/discord/customers/{g.id}").text
    assert "BY HAND" in hubpage and 'action="/hauling-v2/sim/uncount"' in hubpage
    client.post("/hauling-v2/sim/uncount", data={"csrf": "t", "sim_id": row.id})
    db.expire_all()
    assert board.counted_of(db.get(type(row), row.id)) is None


def test_a_reprocessing_job_carries_its_exact_reprocessing_tax(center, client):  # noqa: F811
    """What reprocessing cost is in the wallet journal, to the ISK: it lands on the job's price
    so the return contract recovers it. Claimed by itself when one job fits; when two could,
    you add it on the job; until it's paid, an estimate stands in."""
    from datetime import timedelta
    db, _job = center
    from app.db import utcnow
    from app.models import ContractItem, WalletJournal
    from app.models.manufacturing import SdeType, SdeTypeMaterial
    from app.services import hauls
    from app.services.hauling_v2 import reprocess
    db.add_all([SdeType(type_id=1230, name="Veldspar", group_id=462, category_id=25, portion_size=100, volume=0.1),
                SdeType(type_id=34, name="Tritanium", group_id=18, category_id=4, portion_size=1, volume=0.01),
                SdeTypeMaterial(type_id=1230, material_type_id=34, quantity=400)])
    k = _contract(db, 60, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=104, volume=500_000,
                  status="finished")
    db.add(ContractItem(record_id=960, contract_id=60, type_id=1230, quantity=1000, is_included=True))
    job = hauls.take_in(db, k, None)
    job.dest_system_id, job.dest_override, job.reprocess = 1, True, True
    db.commit()
    base = quoting.reprice_job(db, job)["quote"]
    assert not base.terms.get("reprocess_tax_paid")                         # an estimate (or nothing) so far
    est = base.terms.get("reprocess_tax", 0.0)
    paid = 1_629_829_895.0
    db.add(WalletJournal(id=7001, owner_type="character", owner_id=9001, division=0, date=utcnow(),
                         ref_type="reprocessing_tax", amount=-paid))
    db.add(WalletJournal(id=7002, owner_type="character", owner_id=9001, division=0,
                         date=job.first_issued_at - timedelta(days=2), ref_type="reprocessing_tax", amount=-5.0))
    db.commit()
    assert reprocess.claim_taxes(db) == 1                                   # the one inside its window
    db.commit()
    assert reprocess.tax_total(db, job) == paid
    q = quoting.reprice_job(db, job)["quote"]
    assert q.terms["reprocess_tax_paid"] and q.price == pytest.approx(base.price - est + paid)
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "1,629,829,895.00" in page and "Reprocessing tax · paid" in page
    # two open reprocessing jobs both waiting: a new line waits for you to add it
    k2 = _contract(db, 61, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=104, volume=100_000,
                   status="finished")
    db.add(ContractItem(record_id=961, contract_id=61, type_id=1230, quantity=100, is_included=True))
    other = hauls.take_in(db, k2, None)
    other.dest_system_id, other.dest_override, other.reprocess = 1, True, True
    db.add(WalletJournal(id=7003, owner_type="character", owner_id=9001, division=0,
                         date=other.first_issued_at, ref_type="reprocessing_tax", amount=-1000.0))
    db.commit()
    assert reprocess.claim_taxes(db) == 0
    assert [ln.id for ln in reprocess.candidates(db, other)] == [7003]
    r = client.post(f"/hauls/{other.id}/reprocess/tax", data={"csrf": "t", "line": 7003, "on": 1}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert reprocess.tax_total(db, db.get(type(other), other.id)) == 1000.0
    assert reprocess.candidates(db, db.get(type(job), job.id)) == []        # claimed: no longer offered elsewhere


@pytest.mark.parametrize("first,second", [(600_000, 100_000), (1_200_000, 110_000), (300_000, 100_000)])
def test_every_hull_comes_home_from_a_run_with_several_drop_offs(center, monkeypatch, first, second):  # noqa: F811
    """Only the hulls of the last drop-off used to be sent home; the others stayed where they
    had delivered. Everyone ends at home, and a hull's timers carry over between drop-offs."""
    db, _job = center
    from dataclasses import replace
    from app.services import hauls
    ref = quoting.reference_pilot(pricing.load_settings(db))
    monkeypatch.setattr(board, "crew", lambda _db, _s: ([replace(ref, profile=replace(ref.profile, character_id=i, name=f"P{i}")) for i in (1, 2, 3)], False))
    a = _contract(db, 40, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=101, volume=first)
    b = _contract(db, 41, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=103, volume=second)
    job = hauls.take_in(db, a, None)
    hauls.take_in(db, b, job)
    job.dest_system_id, job.dest_override = 4, True
    a.drop_system_id, a.drop_manual = 3, True
    db.commit()
    for hulls in ("auto", 1, 2, 3):
        run = board.plan_selection(db, [job.id], [], hulls=hulls)
        assert not run["errors"]
        at, seen = {}, set()
        for st in run["steps"]:
            if st["kind"] != "jump":
                continue
            for name in st["pilots"]:
                assert at.get(name, st["from_id"]) == st["from_id"]        # no hull skips a jump
                assert name not in seen or st["wait"] > 0 or st["waits"][name]["cool"] == 0
                at[name] = st["to_id"]
                seen.add(name)
        assert at and set(at.values()) == {1}, (hulls, at)
        assert run["isk"] == pytest.approx(sum(run["job_fuel"].values()))
        assert run["steps"][-1]["total_isk"] == pytest.approx(run["isk"])
        assert [st["jn"] for st in run["steps"] if st["kind"] == "jump"] == list(range(1, run["jumps"] + 1))


def _part_accepted(db):
    """A job of three contracts for the same item: only the newest accepted, and it's at the drop-off."""
    from app.models import Asset, ContractItem, EntityName, Setting
    from app.services import hauls, jump
    from app.services.bulk_plan import VOLUMES_KEY
    db.merge(EntityName(entity_id=11, name="Raven", category="inventory_type"))
    jump._set_json(db, VOLUMES_KEY, {"11": 50_000})
    job = None
    for i, (cid, frm, n, status) in enumerate(((40, 102, 12, "outstanding"), (41, 105, 8, "outstanding"), (42, 103, 4, "finished"))):
        k = _contract(db, cid, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=frm, volume=n * 50_000, status=status)
        db.add(ContractItem(record_id=900 + cid, contract_id=cid, type_id=11, quantity=n, is_included=True))
        job = hauls.take_in(db, k, job) or job
    job.dest_system_id, job.dest_override = 4, True
    db.add(Setting(key=f"division:{HOME}:3", value="Hauling"))
    db.add(Asset(item_id=880001, owner_type="corporation", owner_id=HOME, type_id=11, quantity=4, location_id=104, site_id=104, division="CorpSAG3"))
    db.commit()
    return job


def test_a_job_with_contracts_still_to_accept_stays_in_ready(center):  # noqa: F811
    """1 of 3 accepted and that one hauled: the card says so and stays put. It isn't delivered,
    and the goods there come off the accepted contract, not an older one still at its pickup."""
    from app.services import hauls
    db, _job = center
    job = _part_accepted(db)
    s = hauls.summary(db, job)
    assert s["accepted"] == 1 and s["awaiting"] == 2 and s["stage"] == "collecting" and s["m3_hauled"] == pytest.approx(200_000)
    lane, card = board._job_card(db, job)
    assert lane == "ready" and card["selectable"] and "1/3 HAULED" in card["pills"] and "2 TO ACCEPT" in card["pills"]
    assert board._contract_left(db, job) == {40: pytest.approx(600_000), 41: pytest.approx(400_000), 42: 0.0}
    hauls.set_cleared(db, job, 103, True)                                # ticked as well: the same
    db.commit()
    assert board._job_card(db, job)[0] == "ready" and hauls.summary(db, job)["stage"] == "collecting"
    run = board.plan_selection(db, [job.id], [])
    assert not run["errors"] and 3 not in {st.get("from_id") for st in run["steps"]}      # B is done: not flown again


def test_the_map_says_what_is_at_each_pickup_and_greys_the_hauled_ones(center, client):  # noqa: F811
    db, _job = center
    job = _part_accepted(db)
    stops = {r["id"]: r for r in board.map_stops(db, [job.id])}
    assert stops[2] == {"id": 2, "to": 4, "m3": 600_000, "left": 600_000, "wait": 600_000}
    assert stops[3] == {"id": 3, "to": 4, "m3": 200_000, "left": 0, "wait": 0}
    page = client.get(f"/hauling-v2?job={job.id}").text
    data = json.loads(re.search(r'id="hv-map-data">(.*?)</script>', page, re.S).group(1))
    names = [n["n"] for n in data["nodes"]]
    at = {names[o["at"]]: o for o in data["stops"]}
    assert at["B"]["left"] == 0 and at["A"]["left"] == 600_000
    assert "B" not in {names[i] for j in data["jumps"] for i in (j["a"], j["b"])}         # no part of the animation
    from app.services.hauling_v2 import portal
    seen = portal.map_for(db, board.plan_selection(db, [job.id], [])["steps"], pricing.load_settings(db))
    assert not seen.get("stops")                                         # yours only: never on the customer's map


def test_the_job_page_costs_each_leg_and_counts_against_the_whole_job(center, client):  # noqa: F811
    """Every pickup's jumps, fuel, price and profit, adding up to the quote; and Delivered is a
    share of the whole job, not of the one contract accepted so far."""
    db, _job = center
    job = _part_accepted(db)
    r = quoting.reprice_job(db, job)
    legs, q = r["legs"], r["quote"]
    assert {x["frm"] for x in legs if x["frm"]} == {"A", "D", "B"} and any(x["to"] == "Home" and not x["frm"] for x in legs)
    assert sum(x["price"] for x in legs) == pytest.approx(q.price)
    assert sum(x["fuel"] for x in legs) == pytest.approx(q.fuel)
    assert sum(x["profit"] for x in legs) == pytest.approx(q.price - q.fuel)
    assert sum(x["jumps"] for x in legs) == sum(1 for st in r["plan"].steps if st["kind"] == "jump")
    assert sum(x["loads"] for x in legs) == r["plan"].loads
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "A → C-N4OD" in page and "hv-legs" in page
    kpi = re.search(r'Delivered</span>.*?</small>', page, re.S).group(0)
    assert "17%" in kpi and "2 contracts to go" in kpi and "nothing short" not in kpi         # 200,000 of 1,200,000
    assert "Hauled · contract it back" not in page


def test_an_untitled_job_goes_where_its_sender_asked_a_quote_to(center, client):  # noqa: F811
    """An item exchange has no destination in game. With nothing in the title, the job goes
    where the sender's own quote for that pickup went, not to whichever hub is nearest; and the
    job says which of those decided it. The quote may be asked by their main on the site while
    an alt in their approved alt corp sends the contract: the corp ties them, nobody is added."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import HaulPriceSnapshot, HaulWebCustomer
    from app.services import bulk, hauls
    db, _job = center
    record = customers.create_group(db, name="Drezel Main", trusted=True)
    customers.link(db, record, "character", 9011, "Drezel Main", head=True)        # the main, signed in on the site
    customers.link(db, record, "corporation", 5010, "Alt Corp")                     # their approved alt corp
    db.add(HaulWebCustomer(character_id=9011, character_name="Drezel Main", corporation_id=5099))
    k = _contract(db, 60, issuer=9010, name="Drezel Alt", corp=5010, kind="item_exchange", frm=105, volume=825_449)
    job = hauls.take_in(db, k, None)
    db.commit()
    assert customers.profile_of(db, k).trusted and job.corporation_id == HOME      # trusted through the corp
    assert job.dest_system_id == 4 and bulk.destination_why(db, job) == bulk.DEST_NEAREST      # D is next to C-N4OD
    assert "NEAREST HUB" in board._job_card(db, job)[1]["pills"]

    def asked(by, to, hours=2, pickup="D"):
        db.add(HaulPriceSnapshot(kind="bulk", source="quote", label=f"{pickup} → {to}", price=1.0, character_id=by,
                                 pickup=pickup, dest=to, m3=825_449, created_at=utcnow() - timedelta(hours=hours)))
        db.commit()
        hauls.read_titles(db, job)
        db.commit()
    asked(9001, "AC2E-3")                                    # somebody else's quote: not theirs
    asked(9011, "AC2E-3", pickup="B")                        # theirs, for another pickup: not this haul
    assert job.dest_system_id == 4
    asked(9011, "AC2E-3")                                    # the main's quote for this pickup
    assert job.dest_system_id == 1 and bulk.destination_why(db, job) == bulk.DEST_QUOTE
    assert [(m.kind, m.entity_id) for m in record.members] == [("character", 9011), ("corporation", 5010)]   # no longer a list
    lane, card = board._job_card(db, job)
    assert "NEAREST HUB" not in card["pills"] and card["sub"] == "1 pickup → AC2E-3"
    assert "from their quote" in client.get(f"/contracts/bulk/{job.id}").text
    asked(9010, "AC2E-3", hours=24 * 8)                      # too old, and one made after the contract: neither counts
    asked(9010, "C-N4OD", hours=0)
    assert job.dest_system_id == 1
    asked(9010, "C-N4OD")                                    # they asked for both: back to the nearest hub
    assert job.dest_system_id == 4 and bulk.destination_why(db, job) == bulk.DEST_NEAREST
    k.title = "AC2 please"                                   # the title always wins
    hauls.read_titles(db, job)
    assert job.dest_system_id == 1 and bulk.destination_why(db, job) == bulk.DEST_TITLE
    job.dest_system_id, job.dest_override = 4, True
    assert bulk.destination_why(db, job) == bulk.DEST_YOU


def test_the_board_reads_the_customer_groups_once_however_many_contracts_there_are(client, center):
    """The board looks up who sent each contract of the last weeks. It asked the database for
    the sender's group, alliance and Cherry standing once per contract (316 statements for 67
    contracts); they are now read once for the page. Every sender still gets exactly the
    profile the plain lookup gives."""
    from app.db import SessionLocal
    from app.models import Contract
    from sqlalchemy import select
    db, _job = center
    g = customers.create_group(db)
    customers.link(db, g, "corporation", 5001, "Alt Corp")                 # every character of 5001, through its corp
    g.tier, g.trusted = pricing.TIER_INITIATIVE, True
    for i in range(60):
        _contract(db, 7000 + i, issuer=9101 + (i % 7), name=f"Cust {i % 7}", corp=5001 + (i % 4),
                  volume=50_000.0 + i * 1000, reward=30 * M + i * 1e5, collateral=1e9)
    db.commit()

    def statements():
        r = client.get("/hauling-v2")
        assert r.status_code == 200
        return int(re.search(r'db;dur=[\d.]+;desc="(\d+) statements"', r.headers["server-timing"]).group(1))
    many = statements()
    assert many < 150
    for i in range(60):
        _contract(db, 8000 + i, issuer=9101 + (i % 7), name=f"Cust {i % 7}", corp=5001 + (i % 4),
                  volume=50_000.0, reward=30 * M, collateral=1e9)
    db.commit()
    assert statements() - many < 25                                        # sixty more contracts, hardly a statement more

    page = SessionLocal()
    page.info["memo_on"] = True                                            # as a page's own session is
    try:
        ids = list(db.scalars(select(Contract.contract_id)))
        assert len(ids) > 120
        for cid in ids:
            plain = customers.profile_of(db, db.get(Contract, cid))
            kept = customers.profile_of(page, page.get(Contract, cid))
            assert kept == plain, cid
        tiers = {customers.profile_of(page, page.get(Contract, cid)).tier for cid in ids}
        assert pricing.TIER_INITIATIVE in tiers and len(tiers) > 1          # the corp's group reached its characters
    finally:
        page.close()
