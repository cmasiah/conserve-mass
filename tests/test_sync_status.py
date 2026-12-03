import asyncio

from app.jobs import scheduler as sch
from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)


def test_guarded_tracks_running_and_finished():
    seen = {}

    async def sync_corporation_contracts():
        seen["running"] = sch.sync_status("contracts")["running"]

    asyncio.run(sch._guarded(sync_corporation_contracts)())
    after = sch.sync_status("contracts")
    assert seen["running"] is True
    assert after["running"] is False
    assert after["done_ms"] > 0


def test_group_waits_for_every_job():
    sch._finished.pop("sync_assets", None)
    assert sch.sync_status("industry")["done_ms"] == 0


def test_sync_status_route(client):
    r = client.get("/system/sync-status?group=industry")
    assert r.status_code == 200
    assert set(r.json()) == {"running", "done_ms", "now_ms"}


def test_sync_script_is_shared_not_per_page(client):
    page = client.get("/industry/jobs").text
    assert "/static/sync.js" in page
    assert "__syncTimers" not in page          # the logic lives in one file, not in each page
    assert client.get("/static/sync.js").status_code == 200
