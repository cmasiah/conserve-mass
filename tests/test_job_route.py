"""A route set by hand on a bulk job: everything is contracted at one place and goes out to many
stops. Priced and planned as those stops coming in to that place; the paste format of the quote form."""
import pytest

from app.services import hauls
from app.services.hauling_v2 import board, portal, quoting
from tests.test_assets import client  # noqa: F401 (fixture: signed in, csrf "t")
from tests.test_hauling_v2_center import _contract, center  # noqa: F401 (fixture)


@pytest.fixture()
def drezi(center):  # noqa: F811
    """680k m³ contracted in C-N4OD (system 4), going nowhere as far as the contract says."""
    db, _job = center
    c = _contract(db, 90, issuer=9010, name="Drezi", corp=5010, kind="item_exchange", frm=104, volume=680_000)
    job = hauls.take_in(db, c, None)
    job.dest_system_id = 4
    db.commit()
    return db, job


def _set(client, job, text, **more):  # noqa: F811
    return client.post(f"/hauls/{job.id}/route", data={"csrf": "t", "stops": text, **more}, follow_redirects=False)


def test_a_job_with_a_route_is_priced_and_planned_as_its_stops(client, drezi):  # noqa: F811
    db, job = drezi
    lane, card = board._job_card(db, job)
    assert card["sub"] == "in C-N4OD · freighter" and "IN-SYSTEM" in card["pills"] and not card["selectable"]
    local = quoting.reprice_job(db, job)["quote"].price
    assert _set(client, job, "A 340k\nB\t340,000 m3").status_code == 303           # typed, or two spreadsheet columns
    db.expire_all()
    assert hauls.job_route(job) == (4, [{"s": 2, "m3": 340_000.0, "done": False}, {"s": 3, "m3": 340_000.0, "done": False}], True)
    out = quoting.reprice_job(db, job)
    assert out["by_hand"] and out["hub"] == "C-N4OD" and sorted(out["pickups"]) == [("A", 340_000.0), ("B", 340_000.0)]
    # the same price as the same stops quoted the ordinary way round, and nothing like the in-system one
    from app.services.hauling_v2 import customers
    who = customers.profile_of(db, job.live[0])
    same, _plan = quoting.bulk(db, [("A", 340_000.0), ("B", 340_000.0)], "C-N4OD", discount=who.discount, tier=who.tier)
    assert out["quote"].price == pytest.approx(same.price) and out["quote"].price > local * 5
    assert {(leg["frm"], leg["to"]) for leg in out["legs"] if leg["frm"]} == {("C-N4OD", "A"), ("C-N4OD", "B")}   # as the goods go
    lane, card = board._job_card(db, job)
    assert card["sub"] == "C-N4OD → 2 stops" and "IN-SYSTEM" not in card["pills"]
    for c in job.live:
        c.status = "finished"
    db.commit()
    assert board._job_card(db, job)[1]["selectable"]
    run = board.plan_selection(db, [job.id], [])
    assert not run["errors"] and {st["system"] for st in run["steps"] if st["kind"] == "load"} == {"A", "B"}
    assert {(r["id"], r["to"], r["left"]) for r in board.map_stops(db, [job.id])} == {(2, 4, 340_000), (3, 4, 340_000)}


def test_stops_are_ticked_by_hand_or_by_booking_the_run(client, drezi):  # noqa: F811
    db, job = drezi
    _set(client, job, "A 340k\nB 340k")
    db.expire_all()
    for c in job.live:
        c.status = "finished"
    db.commit()
    assert client.post(f"/hauls/{job.id}/route/done", data={"csrf": "t", "system_id": 2}, follow_redirects=False).status_code == 303
    db.expire_all()
    assert board._job_stops(db, job)[1] == {3: 340_000.0} and job.status == "hauling"
    s = hauls.summary(db, job)
    assert s["m3_hauled"] == pytest.approx(340_000) and s["systems"] == 2 and board._job_card(db, job)[1]["m3"] == pytest.approx(340_000)
    _set(client, job, "A 340k\nB 300k\nD 40k")                                       # edited: what was ticked stays ticked
    db.expire_all()
    assert [(r["s"], r["done"]) for r in hauls.route_stops(job)] == [(2, True), (3, False), (5, False)]
    run = board.plan_selection(db, [job.id], [])
    board.book(db, run, 1e6)
    db.commit()
    assert all(r["done"] for r in hauls.route_stops(job)) and not board._job_stops(db, job)[1]


def test_a_return_made_at_a_stop_is_in_the_right_place_and_the_customer_sees_the_route(client, drezi):  # noqa: F811
    from app.models import BulkReturn, BulkReturnItem, ContractItem
    db, job = drezi
    assert "Freighter runs" in client.get(f"/hauling-v2/card?key=job:{job.id}").text    # as it came in: freighter work
    c = job.live[0]
    c.status = "finished"
    db.add(ContractItem(record_id=9901, contract_id=c.contract_id, type_id=34, quantity=1000, is_included=True))
    db.add_all([BulkReturn(contract_id=991, job_id=job.id, how="code", status="outstanding", items_loaded=True, system_id=2),
                BulkReturnItem(contract_id=991, type_id=34, quantity=500)])
    db.commit()
    db.expire_all()
    assert "place" in hauls.verify(db, job)["issues"]                              # away from C-N4OD, as the job reads
    _set(client, job, "A 340k\nB 340k")
    db.expire_all()
    assert "place" not in hauls.verify(db, job)["issues"]
    o = portal._bulk_order(db, job, f"b{job.id}")
    assert o["title"] == "C-N4OD → 2 stops" and o["legs"] == [(4, 2), (4, 3)]
    assert portal.order_map(db, o) is not None
    card = client.get(f"/hauling-v2/card?key=job:{job.id}")                          # and your own card: a jump job now
    assert card.status_code == 200 and "Freighter runs" not in card.text and "C-N4OD" in card.text


def test_the_route_panel_reads_checks_and_removes(client, drezi):  # noqa: F811
    db, job = drezi
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert 'id="route"' in page and "Set route" in page and 'id="job-route"' not in page
    r = _set(client, job, "A 340k\nNowhere 5k\njunk")
    db.expire_all()
    assert r.status_code == 303 and job.route is None                                 # one bad line: nothing saved
    assert "Not read: junk, Nowhere" in client.get(f"/contracts/bulk/{job.id}").text
    _set(client, job, "A 340k\nA 100k\nB: 200,000")                                   # a system twice is one stop
    db.expire_all()
    assert [(r["s"], r["m3"]) for r in hauls.route_stops(job)] == [(2, 440_000.0), (3, 200_000.0)]
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "C-N4OD → 2 stops" in page and "40,000 m³ unassigned" in page and "Edit route" in page and 'id="job-route"' in page
    assert "A 440,000\nB 200,000" in page                                             # as typed back in the box
    _set(client, job, "", clear="1")
    db.expire_all()
    assert job.route is None and board._job_card(db, job)[1]["sub"] == "in C-N4OD · freighter"


def test_any_job_can_be_edited_an_ordinary_one_keeps_its_direction(client, center):  # noqa: F811
    """Contracts in A (120k) and B (300k) to C-N4OD. You rewrite it: A 100k and D 50k. It's priced
    and planned as that, still coming in to its drop-off, and a return belongs at the drop-off."""
    from app.models import BulkReturn, BulkReturnItem
    db, job = center
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert 'id="route"' in page and "Set route" in page and 'name="hub" value="C-N4OD"' in page
    assert "A 120,000\nB 300,000" in page                                            # its own pickups, ready to edit
    assert _set(client, job, "A 100k\nD 50k").status_code == 303                     # no hub typed: its drop-off
    db.expire_all()
    assert hauls.job_route(job) == (4, [{"s": 2, "m3": 100_000.0, "done": False}, {"s": 5, "m3": 50_000.0, "done": False}], False)
    out = quoting.reprice_job(db, job)
    assert sorted(out["pickups"]) == [("A", 100_000.0), ("D", 50_000.0)]
    assert {(leg["frm"], leg["to"]) for leg in out["legs"] if leg["frm"]} == {("A", "C-N4OD"), ("D", "C-N4OD")}
    assert board._job_card(db, job)[1]["sub"] == "2 pickups → C-N4OD" and board._job_stops(db, job)[1] == {2: 100_000.0, 5: 50_000.0}
    o = portal._bulk_order(db, job, f"b{job.id}")
    assert o["title"] == "A + D → C-N4OD" and o["legs"] == [(2, 4), (5, 4)] and o["jobs"] == [job.id]
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "2 stops → C-N4OD" in page and "270,000 m³ unassigned" in page
    db.add_all([BulkReturn(contract_id=992, job_id=job.id, how="code", status="outstanding", items_loaded=True, system_id=5),
                BulkReturnItem(contract_id=992, type_id=34, quantity=5)])
    db.commit()
    db.expire_all()
    assert "place" in hauls.verify(db, job)["issues"]                              # D is a pickup here, not the drop-off
    # another hub, typed; one that isn't a system is refused and nothing changes
    _set(client, job, "A 100k", hub="D")
    db.expire_all()
    assert hauls.job_route(job)[0] == 5 and board._job_card(db, job)[1]["sub"] == "1 pickup → D"
    _set(client, job, "A 100k", hub="Nowhere")
    db.expire_all()
    assert hauls.job_route(job)[0] == 5 and "Unknown system: Nowhere" in client.get(f"/contracts/bulk/{job.id}").text
    _set(client, job, "", clear="1")
    db.expire_all()
    assert job.route is None and board._job_card(db, job)[1]["sub"] == "2 pickups → C-N4OD"


def test_pasted_pickup_lines_read_however_they_were_copied():
    assert board.read_pickups("4-EP12\t340,000 m3\nA8-XBW: 340k;XJP-Y7 1.2m\n\nOld Man Star 5000") == (
        [("4-EP12", 340_000.0), ("A8-XBW", 340_000.0), ("XJP-Y7", 1_200_000.0), ("Old Man Star", 5000.0)], [])
    assert board.read_pickups("4-EP12\nA 0")[1] == ["4-EP12", "A 0"]
    assert board.pickup_rows("4-EP12\t340,000 m³\nA8-XBW") == [("4-EP12", "340,000"), ("A8-XBW", "")]


def test_the_bulk_quote_form_takes_a_pasted_list(client, center):  # noqa: F811
    from pathlib import Path
    page = client.get("/hauling-v2?mode=quote&kind=bulk").text
    assert "data-pasterows" in page and "data-pastebox" in page and "Paste list" in page
    assert "<textarea name=" not in page.split("data-pastebox", 1)[1].split("</div>", 1)[0]      # never sent itself
    js = Path("app/web/static/hauling-v2.js").read_text()
    assert "function fillRows" in js and "addEventListener('paste'" in js


def test_a_regroup_keeps_the_route(client, drezi):  # noqa: F811
    db, job = drezi
    _set(client, job, "A 340k\nB 340k")
    db.expire_all()
    code = job.code
    hauls.regroup(db, job.corporation_id, {"haul"})
    db.commit()
    from app.models import BulkJob
    again = db.query(BulkJob).filter(BulkJob.code == code).one()
    assert [r["s"] for r in hauls.route_stops(again)] == [2, 3]


def _flown(m):
    return [(m["nodes"][j["a"]]["n"], m["nodes"][j["b"]]["n"], j["loaded"]) for j in m["jumps"]]


def test_view_as_customer_shows_the_route_you_set(client, drezi, monkeypatch):  # noqa: F811
    """The customer's page of a job with a route: every stop listed, and the map flying out
    from the hub to each of them (not one line to the last)."""
    import json
    import re

    from fastapi.testclient import TestClient

    import app.haul_app as ha
    from app.services.hauling_v2 import preview
    db, job = drezi
    _set(client, job, "A 340k\nB 340k")
    db.expire_all()
    who = preview.customer_of(db, 9010)
    o = portal.order(db, who, f"b{job.id}")
    assert o["route"] == {"label": "Stops", "hub": "C-N4OD", "rows": [{"name": "A", "m3": 340_000.0, "done": False},
                                                                      {"name": "B", "m3": 340_000.0, "done": False}]}
    assert ("Stops", "2") in o["facts"]
    flown = _flown(portal.order_map(db, o))                  # loaded out to a stop, empty back, loaded out to the next
    assert [(a, b) for a, b, loaded in flown if loaded] == [("C-N4OD", "B"), ("C-N4OD", "A")] and flown[1] == ("B", "C-N4OD", False)
    portal.set_map_detail(db, portal.MAP_LINE)
    db.commit()
    assert _flown(portal.order_map(db, o)) == [("C-N4OD", "B", True), ("C-N4OD", "A", True)]
    assert _flown(portal.order_map(db, {**o, "jobs": []})) == [("C-N4OD", "A", True), ("C-N4OD", "B", True)]   # unplanned: a line each
    # the card names it, and its View as customer opens the site on that order
    card = client.get(f"/hauling-v2/card?key=job:{job.id}").text
    assert "C-N4OD → 2 stops" in card and "1 contract →" not in card
    assert "2 stops" in re.search(r"Delivering to</span><span class=\"k-v\">(.*?)</span>", client.get(f"/contracts/bulk/{job.id}").text).group(1)
    assert client.post(f"/hauls/{job.id}/route/done", data={"csrf": "t", "system_id": 2}, follow_redirects=False).status_code == 303
    db.expire_all()
    for k, v in (("link_client_id", "id"), ("link_client_secret", "s"), ("link_base_url", "http://haul.example.test"),
                 ("session_secret", "a-long-enough-test-secret-for-the-site-0123456789")):
        monkeypatch.setattr(ha.settings, k, v)
    with TestClient(ha.app) as c:
        assert c.get(f"/preview?t={preview.ticket(*preview.for_key(db, f'job:{job.id}'))}", follow_redirects=False).headers["location"] == f"/order/b{job.id}"
        page = c.get(f"/order/b{job.id}").text
        sent = json.loads(re.search(r'id="hs-order-data">(.*?)</script>', page, re.S).group(1))
        assert sent["title"] == "C-N4OD → 2 stops" and [r["name"] for r in sent["route"]["rows"]] == ["A", "B"]
        assert ["Delivered", "50%"] in sent["facts"] and sent["label"] == "In transit"     # the stop you ticked: half of it there
        table = re.search(r'<table class="ore-t sortable hs-jobs hs-stops".*?</table>', page, re.S).group(0)
        assert table.count("<tr>") == 3 and "DELIVERED" in table and "WAITING" in table and "340,000" in table
        assert len(json.loads(re.search(r'id="hv-map-data">(.*?)</script>', page, re.S).group(1))["jumps"]) >= 2
    job.route = None                                           # the route removed: as the contract has it again
    db.commit()
    o = portal.order(db, who, f"b{job.id}")
    assert o["route"] is None and not o["out"] and "Stops" not in dict(o["facts"])
