"""The Buy step and All builds: prices side by side, the Fountain badge, and the Janice link."""
import json

import pytest

from app.models import HomeDepth, MarketPrice
from app.services import mfg, mfg_supply, prices
from tests.test_manufacturing import _naglfar_x2, client, seeded  # noqa: F401

TRIT = 34
LOC = 1_050_000_000_001


def _home(db, levels: dict):
    from app.db import utcnow
    mfg.save_settings(db, {"home_market": {"location_id": LOC, "name": "Fountain test market"}})
    for t, lv in levels.items():
        db.merge(HomeDepth(location_id=LOC, type_id=t, levels=json.dumps(lv), updated_at=utcnow()))
    db.commit()
    mfg.clear_caches()


def test_the_badge_is_only_for_a_fountain_price_under_both_jita_prices(client, seeded, monkeypatch):  # noqa: F811
    _naglfar_x2(client, seeded, monkeypatch)
    seeded.merge(MarketPrice(type_id=34, jita_buy=4.0, jita_sell=5.0, source="fuzzwork"))
    seeded.merge(MarketPrice(type_id=35, jita_buy=10.0, jita_sell=12.0, source="fuzzwork"))
    seeded.merge(MarketPrice(type_id=36, jita_buy=50.0, jita_sell=60.0, source="esi"))
    _home(seeded, {34: [[3.5, 1000], [4.5, 9000]], 35: [[11.0, 500]], 36: [[1.0, 5]], 37: []})
    q = mfg_supply.quotes(seeded, mfg.settings(seeded), {34, 35, 36, 37, None})
    assert (q[34]["jbv"], q[34]["jsv"], q[34]["ftn"], q[34]["listed"], q[34]["best"]) == (4.0, 5.0, 3.5, 10_000, "ftn")
    assert q[35]["ftn"] == 11.0 and q[35]["best"] is None                        # under sell, not under buy
    assert q[36]["jbv"] is None and q[36]["best"] is None                        # CCP's average is no Jita price
    assert q[37]["ftn"] is None and q[37]["best"] is None


def test_both_buy_pages_show_the_three_prices_and_hover(client, seeded, monkeypatch):  # noqa: F811
    from tests.test_manufacturing import HULL
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    seeded.merge(MarketPrice(type_id=TRIT, jita_buy=4.0, jita_sell=5.0, source="fuzzwork"))
    _home(seeded, {TRIT: [[3.5, 1000]]})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "First"})
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "3", "me": "0", "te": "0"})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Second"})
    for url in ("/industry/build/buy", "/industry/build/all/buy"):
        page = client.get(url).text
        buy = page[page.index('id="bw-buy"'):]
        at = buy.index('data-copy="Tritanium"')
        row = buy[buy.rindex("<tr", 0, at):buy.index("</tr>", at)]
        assert ">JBV</th>" in buy and ">JSV</th>" in buy and ">FTN</th>" in buy, url
        assert ">4.00</td>" in row and ">5.00</td>" in row and 'bw-ftn">FTN</i> 3.50' in row, url
        assert "Create Janice link" in buy and "janice.js" in page and 'class="bw-buy-w"' in buy, url
    assert '["JBV", "4.00", ""]' in row and '["Fountain market", "3.50", ""]' in row and '"In stock"' in row


class _Answer:
    headers: dict = {}

    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def test_a_janice_link_is_made_from_the_list(client, seeded, monkeypatch):  # noqa: F811
    from tests.test_manufacturing import _csrf
    sent = {}

    def post(url, **k):
        sent.update(url=url, **k)
        return sent.get("answer") or _Answer(200, {"code": "AbC123", "items": []})
    monkeypatch.setattr(prices.httpx, "post", post)
    monkeypatch.setattr(prices, "janice_key", lambda *_a, **_k: "secret")
    csrf = _csrf(client)
    r = client.post("/industry/build/janice", data={"csrf": csrf, "text": "Tritanium 100\nPyerite 5"})
    assert r.status_code == 200 and r.json() == {"url": "https://janice.e-351.com/a/AbC123"}
    assert sent["params"]["market"] == 2 and sent["params"]["persist"] == "true" and sent["content"] == b"Tritanium 100\nPyerite 5"
    assert sent["headers"]["X-ApiKey"] == "secret"
    for answer, says in ((_Answer(401, {}), "refused"), (_Answer(500, {}), "500"), (_Answer(200, {"code": "../x"}), "no link")):
        sent["answer"] = answer
        r = client.post("/industry/build/janice", data={"csrf": csrf, "text": "Tritanium 100"})
        assert r.status_code == 502 and says in r.json()["error"]
    assert client.post("/industry/build/janice", data={"csrf": csrf, "text": " "}).status_code == 400
    assert client.post("/industry/build/janice", data={"csrf": "no", "text": "Tritanium 1"}).status_code in (400, 403)
    monkeypatch.setattr(prices, "janice_key", lambda *_a, **_k: "")
    assert "key" in client.post("/industry/build/janice", data={"csrf": csrf, "text": "Tritanium 1"}).json()["error"]
    with pytest.raises(ValueError):
        prices.janice_create("x", "")
