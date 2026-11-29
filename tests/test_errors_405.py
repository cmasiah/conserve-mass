"""GET on a POST-only page goes to its page, not a JSON "Method Not Allowed"."""
from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)


def test_get_on_post_only_page_redirects(client, seeded):
    r = client.get("/jump/haul", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/jump?tab=haul"
    r = client.get("/jump/pilots/refresh", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/jump"
    # API callers still get the real status.
    assert client.get("/jump/haul", headers={"accept": "application/json"}).status_code == 405
