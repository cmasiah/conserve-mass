from datetime import timedelta

from app.db import utcnow
from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)

STRUCT = 1049637074370


def _csrf(client):
    import re
    return re.search(r'name="csrf" value="([^"]+)"', client.get("/system").text).group(1)


def test_unnamed_structures_are_listed_and_can_be_stopped_or_retried(client, seeded):
    from app.models import Asset, Location
    from app.esi import resolver
    seeded.add(Location(location_id=STRUCT, kind="structure", name=None, access_fails=2, denied="1,2",
                        resolved_at=utcnow() - timedelta(hours=1)))
    seeded.add(Asset(item_id=1, owner_type="corporation", owner_id=9, type_id=34, quantity=5,
                     location_id=STRUCT, site_id=STRUCT))
    seeded.commit()
    page = client.get("/system").text
    assert "Structures ESI won't name" in page and str(STRUCT) in page and "What is this?" not in page
    # inside the ESI drawer, under the calls; the page re-reads it without a reload
    assert page.index('data-fold="sys-esi"') < page.index('id="structures"')
    live = client.get("/system/live").text
    assert "<html" not in live and 'data-fold="sys-builds"' in live and 'id="structures"' in live
    assert "1 asset stack of the corp" in page and "Asks again in" in page
    token = _csrf(client)
    client.post(f"/system/structures/{STRUCT}/stop", data={"csrf": token})
    seeded.expire_all()
    loc = seeded.get(Location, STRUCT)
    assert resolver.gave_up(loc)
    assert "Stopped asking" in client.get("/system").text
    client.post(f"/system/structures/{STRUCT}/retry", data={"csrf": token})
    seeded.expire_all()
    loc = seeded.get(Location, STRUCT)
    assert loc.access_fails == 0 and not resolver.gave_up(loc)


def test_bulk_stop_and_try_all_and_the_table_pages_and_hides_stopped(client, seeded):
    from app.models import Location
    from app.esi import resolver
    for i in range(25):
        seeded.add(Location(location_id=STRUCT + i, kind="structure", name=None, access_fails=1, denied="",
                            resolved_at=utcnow() - timedelta(hours=1)))
    seeded.commit()
    page = client.get("/system").text
    assert 'data-page-size="10"' in page and 'class="ore-t sortable"' in page and "Stop all" in page and "Try all" in page
    token = _csrf(client)
    client.post("/system/structures/all/stop", data={"csrf": token})
    seeded.expire_all()
    assert all(resolver.gave_up(seeded.get(Location, STRUCT + i)) for i in range(25))
    stopped = client.get("/system").text
    assert stopped.count("data-hide-default") == 25 and "Show 25 stopped" in stopped
    client.post("/system/structures/all/retry", data={"csrf": token})
    seeded.expire_all()
    assert not any(resolver.gave_up(seeded.get(Location, STRUCT + i)) for i in range(25))
