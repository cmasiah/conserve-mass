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
    assert "Structures I can't name" in page and str(STRUCT) in page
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
