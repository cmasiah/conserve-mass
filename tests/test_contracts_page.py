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


def test_contracts_page_and_home_use_the_one_sync_now(client, seeded):
    page = client.get("/contracts").text
    assert ">Sync Now</button>" in page and "Sync Contracts" not in page
    assert "Sync Contracts" not in client.get("/").text and "Sync Contracts" not in client.get("/hauling-v2").text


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


def test_fatigue_grows_with_each_jump_and_the_cooldown_follows_it():
    from app.services.bulk_plan import jump_fatigue
    f, cds = 0.0, []
    for _ in range(8):
        cd, f = jump_fatigue(max(0.0, f - cds[-1]) if cds else 0.0, 9.0)
        cds.append(cd)
    assert cds[0] == pytest.approx(1.9) and cds[-1] > 5 * cds[0] and f > 100



