"""A one-time discount on a bulk job: off the live quote, everywhere its price is shown."""
import pytest

from tests.test_hauling_v2_center import center, client  # noqa: F401 (fixtures)


def _post(client, job, pct, **headers):  # noqa: F811
    return client.post("/hauling-v2/discount", data={"csrf": "t", "job_id": job.id, "pct": pct}, headers=headers, follow_redirects=False)


@pytest.fixture()
def job(center, monkeypatch):  # noqa: F811
    db, j = center
    monkeypatch.setattr("app.web.routes.hauling_v2.require_csrf", lambda *a: None)
    return db, j


def test_a_discount_comes_off_the_quote_on_every_page(client, job):  # noqa: F811
    db, j = job
    from app.services.hauling_v2 import board, portal
    before = board.card(db, f"job:{j.id}")["strip"]
    r = _post(client, j, "20", **{"x-requested-with": "fetch"})
    assert r.status_code == 200 and "data-discount" in r.text and 'data-saved="20"' in r.text
    db.expire_all()
    after = board.card(db, f"job:{j.id}")
    q = after["strip"]
    assert j.discount == pytest.approx(0.2) and q["base"] == pytest.approx(before["you"])
    assert q["you"] == pytest.approx(before["you"] * 0.8)
    assert q["profit"] == pytest.approx(before["profit"] - before["you"] * 0.2)
    assert sum(r["price"] for r in after["legs"]) == pytest.approx(q["you"])                     # the legs add up to it
    p = portal.job_price(db, j)                                                                 # and the customer sees why
    assert p["total"] == pytest.approx(q["you"]) and p["lines"][1][0] == "Discount −20%"
    assert "Before discount" in str(q["why"]) and f"{q['you']:,.0f}" in client.get(f"/contracts/bulk/{j.id}").text
    per = f"{q['you'] / q['m3']:,.0f}/m³"                                                        # ISK/m³ follows, card and job page
    for url in (f"/contracts/bulk/{j.id}", f"/hauling-v2/card?key=job:{j.id}"):
        assert client.get(url).text.count(f'data-q="per">{per}<') == 2
    r = _post(client, j, "")                                                                    # from the job page: back to it
    assert r.status_code == 303 and r.headers["location"].endswith(f"/contracts/bulk/{j.id}#price")
    db.expire_all()
    assert board.card(db, f"job:{j.id}")["strip"]["you"] == pytest.approx(before["you"]) and not portal.job_price(db, j)["lines"]


def test_a_discount_is_a_percentage(client, job):  # noqa: F811
    db, j = job
    assert [_post(client, j, x).status_code for x in ("-5", "101", "abc")] == [400, 400, 400]
    assert _post(client, j, "12,5%").status_code == 303
    db.expire_all()
    assert j.discount == pytest.approx(0.125)


def test_an_agreed_price_has_no_discount_left_to_give(client, job):  # noqa: F811
    db, j = job
    from app.services.hauling_v2 import portal
    j.discount, j.agreed_reward_isk = 0.2, 900e6
    db.commit()
    assert "data-discount" not in client.get(f"/hauling-v2/card?key=job:{j.id}").text
    assert portal.job_price(db, j)["total"] == 900e6 and not portal.job_price(db, j)["lines"]


def test_the_floor_and_the_reprocessing_tax():
    from app.services.hauling_v2 import pricing
    q = pricing.Quote(kind="bulk", price=1_100.0, floor=1_000.0, terms={"reprocess_tax": 100.0})
    pricing.one_time(q, 0.5)
    assert q.price == 600.0                       # half of the 1,000 haul, the tax whole, the floor no bar
    pricing.one_time(q, None)
    assert q.price == 600.0


def test_the_discount_control_is_no_other_button():
    """The Command Center opens a panel for a click on anything with, say, data-fuel. None of its
    names may be on the discount form, or a click there does that instead."""
    import re
    from pathlib import Path
    taken = set(re.findall(r"pick\('\[(data-[a-z0-9-]+)", Path("app/web/static/hauling-v2.js").read_text()))
    form = set(re.findall(r"data-[a-z0-9-]+", Path("app/web/templates/partials/hv2_discount.html").read_text()))
    assert "data-fuel" in taken and not taken & form
