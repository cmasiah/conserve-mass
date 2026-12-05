"""The Contracts page: renamed, a live count of contracts waiting to be accepted in the sidebar, one
Sync Now that restarts itself, and the jump-fatigue box on the planner."""
import re
from datetime import timedelta

import pytest

from app.db import utcnow
from tests.test_bulk import bulk_raw
from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_contract_sync import CORP, raw_contract
from tests.test_db_locking import seeded  # noqa: F401 (fixture)


def _store(db, *rows):
    from app.services.contract_sync import store_batch
    store_batch(db, CORP, list(rows), {})
    db.commit()


def test_only_unaccepted_unexpired_couriers_count_as_waiting(seeded):
    from app.services import hauls
    now = utcnow()
    iso = lambda dt: dt.isoformat().replace("+00:00", "Z")        # noqa: E731
    _store(seeded,
           raw_contract(contract_id=1),                                                     # waiting
           raw_contract(contract_id=2),                                                     # waiting
           raw_contract(contract_id=3, status="in_progress", acceptor_id=5),                # taken
           raw_contract(contract_id=4, date_expired=iso(now - timedelta(hours=1))),         # expired
           raw_contract(contract_id=5, status="finished", acceptor_id=5),                   # done
           bulk_raw(6, 5001))                                                               # an item exchange isn't a courier
    # 2 couriers + the item exchange (one bulk job, or an inbox item); the rest don't count.
    assert hauls.waiting_count(seeded) == 3


def test_sidebar_says_contracts_and_shows_the_waiting_number(client, seeded):
    page = client.get("/contracts").text
    assert re.search(r'<span class="nav-label">Contracts</span>', page) and "<h1>Contracts</h1>" in page
    assert "Hauls</span>" not in page
    assert 'data-waiting title="Waiting on you: couriers, bulk jobs, inbox contracts" hidden>0<' in page      # none: hidden
    _store(seeded, raw_contract(contract_id=11), raw_contract(contract_id=12))
    page = client.get("/contracts").text
    assert re.search(r'data-waiting title="Waiting on you: couriers, bulk jobs, inbox contracts">2<', page)    # shown on Contracts
    assert 'nav-count-sec" data-waiting>2<' in page                                                 # and on the group


def test_the_count_endpoint_and_the_script_that_polls_it(client, seeded):
    assert client.get("/contracts/waiting.json").json() == {"count": 0}
    _store(seeded, raw_contract(contract_id=21))
    r = client.get("/contracts/waiting.json")
    assert r.json() == {"count": 1} and "no-store" in r.headers["cache-control"]
    js = client.get("/static/nav-badge.js").text
    assert "/contracts/waiting.json" in js and "setInterval" in js and "visibilitychange" in js
    assert "/static/nav-badge.js" in client.get("/contracts").text


def test_contracts_page_and_dashboard_use_the_one_sync_now(client, seeded):
    page = client.get("/contracts").text
    assert ">Sync Now</button>" in page and "Sync Contracts" not in page
    assert "Sync Contracts" not in client.get("/").text and "Sync Contracts" not in client.get("/hauling").text


def test_sync_button_fills_to_the_moment_esi_has_new_data(client, seeded):
    from app.models import SyncState
    now = utcnow()
    seeded.add(SyncState(key="corp_contracts:1", last_success_at=now - timedelta(minutes=1),
                         expires_at=now + timedelta(minutes=2)))        # a 3-minute cache, 1 minute in
    seeded.commit()
    page = client.get("/contracts").text
    assert 'data-group="contracts"' in page
    window = int(re.search(r'data-window="(\d+)"', page).group(1))
    assert 175_000 <= window <= 185_000 and 28 <= int(re.search(r"--fill: (\d+)%", page).group(1)) <= 38


def test_sync_script_watches_for_the_automatic_pull_and_swaps_only_the_buttons(client):
    js = client.get("/static/sync.js").text
    assert "const dueButtons" in js and "swapButtons" in js and "cmass:synced" in js
    assert "'.sync-now'" in js.split("const swapButtons")[1].split("let watching")[0]       # the buttons, not <main>


def test_a_courier_in_progress_counts_as_accepted_so_its_card_is_not_filled_for_nothing(seeded, monkeypatch):
    from app.services import haul_plan as hp
    from tests.test_haul_plan import _planner_world
    _planner_world(seeded, monkeypatch)
    _store(seeded, raw_contract(contract_id=31, status="in_progress", start_location_id=5002, end_location_id=5001,
                                volume=30000.0, acceptor_id=5),
           raw_contract(contract_id=32, start_location_id=5001, end_location_id=5002, volume=10000.0))
    taken = hp.stops_for(seeded, [], [31])[0]
    waiting = hp.stops_for(seeded, [], [32])[0]
    assert taken.unaccepted == 0 and waiting.unaccepted == 1            # in progress = accepted; outstanding = still to accept
    custom = hp.stops_for(seeded, [], None, custom={"sys": 12, "m3": 5000})
    assert custom and custom[0].contracts == []                          # a one-off run has no contracts to fill its card


def test_a_one_off_run_card_is_not_filled_blue(client, seeded, monkeypatch):
    from tests.test_haul_plan import _planner_world
    _planner_world(seeded, monkeypatch)
    page = client.get("/hauls/plan").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    client.post("/hauls/plan", data={"csrf": csrf, "jobs_form": "1", "route_form": "1", "dest": "",
                                     "custom_from": "Y-2ANO", "custom_to": "C-N4OD", "custom_m3": "50000"})
    page = client.get("/hauls/plan").text
    card = re.search(r'class="pk pk-pick on" style="--fill: (\d+)%"', page)
    assert card and card.group(1) == "0"


# ------------------------------------------------------------------ fatigue
def _fake_chain(n, ly=9.0, stop=1.0):
    from app.services import haul_plan as hp
    jumps, t, f, ready, last = [], 0.0, 0.0, 0.0, None
    steps = []
    for i in range(n):
        free = t + (stop if i else 0.0)
        depart = max(free, ready)
        if last is not None:
            f = max(0.0, f - (depart - last))
        cd, f = hp.jump_fatigue(f, ly)
        steps.append({"kind": "jump", "t": depart, "wait": depart - free, "ly": ly, "frm": f"S{i}", "to": f"S{i + 1}",
                      "fatigue": f})
        last, ready, t = depart, depart + cd, depart
    return {"trips": [{"steps": steps}]}


def test_the_fatigue_simulation_reproduces_the_plan_it_is_given():
    from app.services import haul_plan as hp
    plan = _fake_chain(8)
    sim = hp._fatigue_sim(hp._fatigue_jumps(plan))
    assert sim["finish"] == pytest.approx(plan["trips"][0]["steps"][-1]["t"], abs=1e-6)
    assert sim["peak"] == pytest.approx(plan["trips"][0]["steps"][-1]["fatigue"], abs=1e-6)


def test_fatigue_grows_with_each_jump_and_the_cooldown_follows_it():
    from app.services.bulk_plan import jump_fatigue
    f, cds = 0.0, []
    for _ in range(8):
        cd, f = jump_fatigue(max(0.0, f - cds[-1]) if cds else 0.0, 9.0)
        cds.append(cd)
    assert cds[0] == pytest.approx(1.9) and cds[-1] > 5 * cds[0] and f > 100


def test_long_chains_get_pause_suggestions_that_really_finish_sooner():
    from app.services import haul_plan as hp
    plan = _fake_chain(12)
    rep = hp.fatigue_report(plan)
    assert rep["peak"] > 100 and rep["tips"] and rep["faster"] >= 1
    tip = rep["tips"][0]
    jumps = hp._fatigue_jumps(plan)
    idx = next(i for i, j in enumerate(jumps) if j["frm"] == tip["at"])
    assert hp._fatigue_sim(jumps, {idx: tip["wait"]})["finish"] < hp._fatigue_sim(jumps)["finish"] - 0.9
    assert rep["to_ten"] == pytest.approx(rep["end"] - 10, abs=0.1)


def test_a_short_plan_gets_no_pointless_pause():
    from app.services import haul_plan as hp
    rep = hp.fatigue_report(_fake_chain(2, ly=4.0))
    assert rep["tips"] == [] and rep["faster"] == 0
    assert hp.fatigue_report({"trips": []}) is None


def test_the_planner_labels_cooldown_and_fatigue_separately_and_shows_the_box(client, seeded, monkeypatch):
    from tests.test_haul_plan import _planner_world
    job = _planner_world(seeded, monkeypatch)
    page = client.get(f"/hauls/plan?job={job.id}").text
    assert 'id="fatigue"' in page and "Jump fatigue" in page and "Fatigue timer" not in page
    assert "cooldown" in page and "red timer" in page
