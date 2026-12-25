"""The customer hauling site: its own port and cookie, EVE sign-in that registers the customer,
the tier worked out for them, a quote with nothing private in it, the map without pilots,
their own contracts, and linking an alt corporation by signing in with it."""
import html
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.services.hauling_v2 import alt_links, board, customers, portal, pricing
from tests.test_hauling_v2_center import _contract, center  # noqa: F401 (fixture)

ALLIANCE = 99000001
PRIVATE = ("Competitor", "Rate card", "Floor", "Profit", "Fuel", "data-why", "Turn into job", "Copy for Discord",
           "hv-step", "CLASS ", "Undercut", "UNDERCUT", "hv-strip3", 'name="tier"', 'name="discount"', 'name="hulls"',
           "Mark jammed", "Reroute", "hv-fleet", "Flight Manifest", "/hauling-v2/", "/hauling-v2?")


@pytest.fixture()
def site(center, monkeypatch):  # noqa: F811
    db, _job = center
    from app.services import jump
    from app.services.hauling_v2 import discord_quotes
    jump._set_json(db, customers.ALLIANCES_KEY, [ALLIANCE])
    db.commit()
    discord_quotes.clear_limits()
    board._JANICE_SEEN.clear()
    import app.haul_app as ha
    for k, v in (("link_client_id", "id"), ("link_client_secret", "s"), ("link_base_url", "http://haul.example.test"),
                 ("session_secret", "a-long-enough-test-secret-for-the-site-0123456789")):
        monkeypatch.setattr(ha.settings, k, v)
    with TestClient(ha.app) as c:
        yield c, db


def _sign_in(c, monkeypatch, cid=9001, name="Regular", corp=5001, alliance=ALLIANCE, start="get"):
    from app.services.hauling_v2 import linking

    async def who(code):
        return cid, name

    async def aff(character_id):
        return corp, alliance

    async def cname(corp_id):
        return f"Corp {corp_id}"
    monkeypatch.setattr(portal, "who_signed_in", who)
    monkeypatch.setattr(linking, "affiliation", aff)
    monkeypatch.setattr(portal, "corp_name", cname)
    if start == "get":
        r = c.get("/auth/start", follow_redirects=False)
    else:
        csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/").text).group(1)
        r = c.post("/alt/start", data={"csrf": csrf}, follow_redirects=False)
    state = r.headers["location"].split("state=")[1]
    return c.get(f"/link/callback?code=c&state={state}", follow_redirects=False)


def _map(page):
    return json.loads(re.search(r'id="hv-map-data">(.*?)</script>', page, re.S).group(1))


def test_only_the_site_lives_on_its_port_and_signing_in_registers_the_customer(site, monkeypatch):
    c, db = site
    from app.models import HaulWebCustomer
    assert c.get("/", follow_redirects=False).headers["location"] == "/login"
    login = c.get("/login").text
    assert "/auth/start" in login and "Fountain Jump Freight" in login and "Conserve Mass" in login
    assert "Instant Quotes" in login and "hs-hole" in login and "/static/haul-ship.webp" in login
    assert login.index("hs-sky") < login.index("hs-hole") < login.index("hs-ship") < login.index("hs-shade")   # the wormhole is behind the ship
    assert c.get("/static/haul-ship.webp").status_code == 200 and c.get("/static/haul-login.js").status_code == 200
    for path in ("/hauling-v2", "/hauling-v2/setup", "/hauling-v2/plan", "/auth/callback", "/contracts", "/static/app.css",
                 "/static/manufacturing.js", "/docs", "/openapi.json"):
        assert c.get(path, follow_redirects=False).status_code == 404, path
    assert c.get("/static/hauling-v2.js").status_code == 200 and c.get("/static/css/haul-site.css").status_code == 200
    assert _sign_in(c, monkeypatch).headers["location"] == "/"
    db.expire_all()
    who = db.get(HaulWebCustomer, 9001)
    assert who.character_name == "Regular" and who.corporation_id == 5001 and who.alliance_id == ALLIANCE
    page = c.get("/")
    assert "Regular" in page.text and "Alliance rate" in page.text and "haul_session" in c.cookies
    assert page.headers["x-frame-options"] == "DENY" and "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert 'title="' not in page.text
    # the corner: logo top left; Link alt corp, the tier badge, the portrait, Sign out, in that order;
    # hovers are the app's one hover card (its stylesheet loads, which hides the old in-place label)
    h = page.text
    assert h.index("hs-logo") < h.index("<h1>") and c.get("/static/conserve-mass-icon.png").status_code == 200
    assert h.index("Link alt corp") < h.index("Alliance rate") < h.index("portrait?size=64") < h.index("Sign out")
    assert "/static/css/hover-card.css" in h and c.get("/static/css/hover-card.css").status_code == 200
    assert "html.ftips [data-tip]:hover::after" in c.get("/static/css/hover-card.css").text
    # a cookie of this site is no cookie of the main app
    from app.main import app as main_app
    m = TestClient(main_app)             # no startup: with LINK_* set it would open the site's real port
    m.cookies.set("session", c.cookies["haul_session"])
    assert m.get("/hauling-v2", follow_redirects=False).status_code in (303, 307, 401, 404)


def test_a_courier_quote_shows_the_price_and_the_contract_terms_and_nothing_private(site, monkeypatch):
    c, db = site
    from app.models import HaulPriceSnapshot
    _sign_in(c, monkeypatch)
    sim = board.simulate(db, kind="courier", frm="D", to="C-N4OD", m3=200_000, collateral=10e9)
    q = sim["quote"]
    assert q.collateral_fee > 0 and q.fuel > 0 and q.competitor > 0
    url = "/?kind=courier&frm=D&to=C-N4OD&m3=200k&collateral=10b"
    page = c.get(url + "&tier=cherry&discount=90&hulls=1").text        # the tier and a discount can't be asked for
    assert "Your price" in page and f'data-clip="{q.total:.0f}"' in page and f"{q.total:,.0f}" in page
    assert "Courier to" in page and 'data-clip="Conserve Mass"' in page and f'data-clip="{10e9:.0f}"' in page
    assert "Reward" in page and "Expiration" in page and "Days to complete" in page
    assert 'class="is-struck"' in page and "free" in page and f"= {q.collateral_fee:,.0f}" in page   # 0.5% on 10b struck, 5b free
    for word in PRIVATE:
        assert word not in page, word
    for secret in (q.competitor, q.fuel, q.floor, q.rate_card, q.profit):
        assert f"{secret:,.0f}" not in page and f"{secret:.0f}" not in page
    m = _map(page)
    assert m["pilots"] == [] and m["jumps"] and all(j["pilots"] == [] for j in m["jumps"]) and m["detail"] == "full"
    assert len(m["jumps"]) == sum(1 for st in sim["run"]["steps"] if st["kind"] == "jump")       # the whole path, empty legs too
    # recorded once for Win / Loss, however often the page is reloaded
    c.get(url)
    rows = db.scalars(select(HaulPriceSnapshot).where(HaulPriceSnapshot.source == "quote")).all()
    assert len(rows) == 1 and rows[0].character_id == 9001 and rows[0].pickup == "D" and rows[0].label.endswith("Web Regular")
    assert "No quote yet" in c.get("/?kind=courier&frm=D").text


def test_the_tier_comes_from_who_they_are(site, monkeypatch):
    c, db = site
    from app.services import jump
    seen = []
    real = board.simulate
    monkeypatch.setattr(board, "simulate", lambda db, **kw: seen.append((kw.get("tier"), kw.get("discount"))) or real(db, **kw))
    _sign_in(c, monkeypatch)
    c.get("/?kind=courier&frm=A&to=C-N4OD&m3=100k&collateral=0&tier=cherry")
    assert seen[-1] == (pricing.TIER_INITIATIVE, 0.0)
    jump._set_json(db, customers.CHERRY_KEY, ["5001"])
    group = customers.create_group(db)
    customers.link(db, group, "character", 9001, "Regular", head=True)
    group.discount = 0.05
    db.commit()
    page = c.get("/?kind=courier&frm=A&to=C-N4OD&m3=100k&collateral=0&tier=outside").text
    assert seen[-1] == (pricing.TIER_CHERRY, 0.05) and "🍒 CDSY" in page and "hs-cherry" in page
    # quotes kept to the hub-price corps on Setup: an alliance member outside them is told so, and not quoted
    jump._set_json(db, customers.SCOPE_KEY, "corps")
    db.commit()
    n = len(seen)
    c2_page = None
    _sign_in(c, monkeypatch, cid=9002, name="Second", corp=5002)
    c2_page = html.unescape(c.get("/?kind=courier&frm=A&to=C-N4OD&m3=100k&collateral=0").text)
    assert portal.TEXT["outside"] in c2_page and len(seen) == n and "Your price" not in c2_page and 'name="frm"' not in c2_page
    # a block set on the customer applies here as on Discord
    _sign_in(c, monkeypatch)
    group.quotes_blocked, group.block_message = True, "Talk to me first."
    db.commit()
    assert "Talk to me first." in c.get("/?kind=courier&frm=A&to=C-N4OD&m3=100k&collateral=0").text and len(seen) == n


def test_bulk_takes_pickup_rows_with_m3_or_a_janice_link(site, monkeypatch):
    c, db = site
    from app.services.hauling_v2 import discord_quotes
    asked = []
    monkeypatch.setattr(discord_quotes, "tally_items",
                        lambda db, text: asked.append(text) or {"m3": 300_000.0, "value": 2e9, "lines": 7, "code": "AbC123"})
    _sign_in(c, monkeypatch)
    link = "https://janice.e-351.com/a/AbC123"
    sim = board.simulate(db, kind="bulk", to="C-N4OD", pickups=[("A", 120_000), ("B", 300_000)])
    page = c.get("/", params={"kind": "bulk", "to": "C-N4OD", "ps": ["A", "B"], "pv": ["120k", link]}).text
    assert f"{sim['quote'].price:,.0f}" in page and "Item exchange" in page and "ON RETURN CONTRACT" in page
    assert "Courier to" not in page and "300,000 m³" in page and asked == [link]
    for word in PRIVATE + ("LOADS", "Hulls", "Discount"):
        assert word not in page, word
    form = c.get("/?kind=bulk").text
    assert 'name="ps"' in form and 'name="pv"' in form and ">Bulk</a>" in form and ">Items</a>" not in form and ">Previous</a>" not in form
    # Janice lookups are limited per customer: past the limit the row is left unread
    board._JANICE_SEEN.clear()
    monkeypatch.setattr(discord_quotes, "JANICE_LIMIT", 0)
    assert "too many Janice links" in c.get("/", params={"kind": "bulk", "to": "C-N4OD", "ps": ["B"], "pv": [link]}).text


def test_the_owner_chooses_how_much_of_the_flight_the_map_shows(site, monkeypatch):
    c, db = site
    from app.services import jump
    from app.services.hauling_v2.planner import TETHER_KEY
    jump._set_json(db, TETHER_KEY, [3])
    s = pricing.load_settings(db)
    steps = board.simulate(db, kind="courier", frm="D", to="C-N4OD", m3=200_000)["run"]["steps"]
    jumps = [st for st in steps if st["kind"] == "jump"]
    assert any(not st["loaded"] for st in jumps)
    full = portal.map_for(db, steps, s, portal.MAP_FULL)
    assert len(full["jumps"]) == len(jumps) and any("o" in n.get("f", "") for n in full["nodes"])
    assert not any("t" in n.get("f", "") for n in full["nodes"])                      # the tether never reaches the site
    loaded = portal.map_for(db, steps, s, portal.MAP_LOADED)
    assert len(loaded["jumps"]) == sum(1 for st in jumps if st["loaded"]) and all(j["loaded"] for j in loaded["jumps"])
    assert [j["n"] for j in loaded["jumps"]] == list(range(1, len(loaded["jumps"]) + 1))
    line = portal.map_for(db, steps, s, portal.MAP_LINE)
    names = [n["n"] for n in line["nodes"]]
    assert [(names[j["a"]], names[j["b"]]) for j in line["jumps"]] == [("D", "C-N4OD")]
    for m in (loaded, line):                              # no home marker, tether or pilots below Full path
        assert m["pilots"] == [] and all(set(n.get("f", "")) <= set("hi") for n in m["nodes"])
    assert portal.map_detail(db) == portal.MAP_FULL
    portal.set_map_detail(db, "line")
    db.commit()
    _sign_in(c, monkeypatch)
    page = c.get("/?kind=courier&frm=D&to=C-N4OD&m3=200k&collateral=0").text
    assert _map(page)["detail"] == "line" and len(_map(page)["jumps"]) == 1 and ">Tether<" not in page
    portal.set_map_detail(db, "full")
    db.commit()
    assert ">Tether<" not in c.get("/?kind=courier&frm=D&to=C-N4OD&m3=200k&collateral=0").text
    portal.set_map_detail(db, "nonsense")
    assert portal.map_detail(db) == portal.MAP_FULL


def test_the_site_switch_is_on_the_accounts_panel():
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "app/web/templates/discord_customers.html").read_text()
    html += (Path(__file__).resolve().parents[1] / "app/web/templates/partials/dc_hub_inbox.html").read_text()
    assert "/hauling-v2/setup/site-map" in html and "lists.site.choices" in html and "PROVEN" in html


def test_a_customer_sees_their_own_contracts_and_those_of_approved_alt_corps(site, monkeypatch):
    c, db = site
    _contract(db, 20, issuer=9001, frm=102, to=104, volume=50_000, reward=30e6, collateral=4e9, status="finished")
    other = _contract(db, 21, issuer=9050, name="Alt Pilot", corp=7777, frm=103, to=104, volume=70_000, reward=40e6, status="finished")
    other.raw_json = json.dumps({"for_corporation": True})
    db.commit()
    _sign_in(c, monkeypatch)
    from app.models import HaulWebCustomer
    who = db.get(HaulWebCustomer, 9001)
    rec = portal.history(db, who)
    assert [j["what"] for j in rec["jobs"]] == ["A → C-N4OD", "A → C-N4OD"]                              # contracts 1 and 20
    assert rec["stats"] == {"hauls": 1, "open": 1, "m3": 50_000, "paid": 30e6, "collateral": 4e9}
    assert set(rec["jobs"][0]) == {"at", "kind", "what", "status", "done", "stage", "cancelled", "ref", "m3", "paid", "collateral",
                                    "complete", "accept"}   # no fuel, no profit
    page = c.get("/").text
    assert "Your contracts" in page and ">COMPLETED<" in page and ">PENDING<" in page and ">B →</span>" not in page
    assert ">Collateral moved<" in page and ">Paid<" not in page and ">Collateral</th>" in page and "4.00B" in page
    assert 'data-sort-key="haul.site.jobs"' in page
    # the alt corporation, once approved, brings its contracts in
    group = customers.create_group(db)
    customers.link(db, group, "character", 9001, "Regular", head=True)
    customers.link(db, group, "corporation", 7777, "Alt Pilot Corp")
    db.commit()
    page = c.get("/").text
    assert ">B →</span>" in page and "ALT · Alt Pilot Corp" in page
    assert portal.history(db, who)["stats"]["hauls"] == 2


def test_an_alt_corporation_is_linked_by_signing_in_with_it_and_waits_for_approval(site, monkeypatch):
    c, db = site
    _sign_in(c, monkeypatch)
    assert "Link alt corp" in c.get("/").text
    # the same character again: nothing to link
    assert _sign_in(c, monkeypatch, start="post").headers["location"] == "/"
    assert portal.TEXT["self"] in c.get("/").text and alt_links.pending(db) == []
    # an NPC corporation: refused
    _sign_in(c, monkeypatch, cid=9100, name="Alt One", corp=1000125, alliance=None, start="post")
    assert portal.TEXT["npc"] in c.get("/").text
    # a real alt corporation: filed with the proof, the customer stays signed in as the main
    _sign_in(c, monkeypatch, cid=9100, name="Alt One", corp=7777, alliance=None, start="post")
    db.expire_all()
    page = c.get("/").text
    assert "Sent for approval: Corp 7777" in page and "WAITING · Corp 7777" in page and "Regular" in page
    (req,) = alt_links.pending(db)
    assert (req["character_id"], req["corp_id"], req["via"], req["discord_user_id"]) == (9001, 7777, "Alt One", None)
    _sign_in(c, monkeypatch, cid=9100, name="Alt One", corp=7777, alliance=None, start="post")
    assert "already waiting" in c.get("/").text and len(alt_links.pending(db)) == 1
    alt_links.approve(db, req["id"])
    db.commit()
    page = c.get("/").text
    assert "ALT · Corp 7777" in page and "WAITING" not in page
    # an alt sign-in never signs the alt in, and without a session it is just a sign-in
    assert c.get("/").text.count("Alt One") == 0
    # a forged start (no CSRF) goes nowhere
    assert c.post("/alt/start", data={"csrf": "x"}, follow_redirects=False).headers["location"] == "/"


def test_the_discord_link_page_is_served_here_too_with_the_one_eve_application(site, monkeypatch):
    """One tunnel, one EVE application: the bot's /link works on the site's port, and the shared
    callback tells a site sign-in (state kept in its session) from the bot's signed token."""
    c, db = site
    from urllib.parse import parse_qs, urlparse
    from app.models import HaulDiscordUser
    from app.services.hauling_v2 import discord_sync, linking

    async def quiet(_discord_user_id):
        return None
    monkeypatch.setattr(discord_sync, "apply", quiet)
    start = c.get("/auth/start", follow_redirects=False).headers["location"]
    q = parse_qs(urlparse(start).query)
    assert q["redirect_uri"] == ["http://haul.example.test/link/callback"] and q["client_id"] == ["id"]
    assert c.get("/link/eve-login.png").status_code == 200 and c.get("/static/icon.png").status_code == 200
    # the bot's link, opened while a site sign-in is half done: still the bot's page
    token = linking.make_token(4242, "disco")
    assert "state=" + token in c.get(f"/link?t={token}", follow_redirects=False).headers["location"]

    async def who(code):
        return 9300, "Linker"

    async def aff(character_id):
        return 5001, ALLIANCE
    monkeypatch.setattr(linking, "who_signed_in", who)
    monkeypatch.setattr(linking, "affiliation", aff)
    page = c.get(f"/link/callback?code=c&state={token}").text
    slip = re.search(r'name="slip" value="([^"]+)"', page).group(1)
    assert "Linker" in page and c.get("/", follow_redirects=False).headers["location"] == "/login"    # not signed in to the site by it
    assert c.post("/link/confirm", data={"slip": slip}).status_code == 200
    db.expire_all()
    assert db.scalar(select(HaulDiscordUser).where(HaulDiscordUser.discord_user_id == 4242)).character_id == 9300
    assert c.get("/link/callback?code=c&state=junk").status_code == 400


def test_the_site_form_destination_other_volume_link_and_required_collateral(site, monkeypatch):
    c, db = site
    from app.services.hauling_v2 import discord_quotes
    monkeypatch.setattr(discord_quotes, "tally_items",
                        lambda db, text: {"m3": 300_000.0, "value": 2e9, "lines": 7, "code": "AbC123"})
    seen = []
    real = board.simulate
    monkeypatch.setattr(board, "simulate", lambda db, **kw: seen.append(kw) or real(db, **kw))
    _sign_in(c, monkeypatch)
    link = "https://janice.e-351.com/a/AbC123"
    # Courier: no Janice box; the Volume box takes m³ or the link; collateral must be given
    form = c.get("/?kind=courier").text
    assert 'name="janice"' not in form and "m³ or Janice link" in form and ">required</i>" in form and "optional" not in form
    assert re.search(r'name="collateral"[^>]*required', form) and form.index("Link alt corp") < form.index("Regular") < form.index("Sign out")
    page = c.get("/", params={"kind": "courier", "frm": "A", "to": "C-N4OD", "m3": link}).text
    assert "Collateral is required." in page and not seen and f'value="{link}"' in page
    page = c.get("/", params={"kind": "courier", "frm": "A", "to": "C-N4OD", "m3": link, "collateral": "1b"}).text
    assert seen[-1]["m3"] == 300_000.0 and seen[-1]["collateral"] == 1e9 and "Your price" in page and "300,000 m³" in page
    # Bulk: Destination is a hub or Other with any system typed
    form = c.get("/?kind=bulk").text
    assert ">Destination<" in form and ">Hub<" not in form and 'value="__other__"' in form and 'name="to_other"' in form
    assert re.search(r'data-dest-other\s+hidden', form)
    page = c.get("/", params={"kind": "bulk", "to": "__other__", "to_other": "B", "ps": ["A"], "pv": ["120k"]}).text
    assert seen[-1]["to"] == "B" and seen[-1]["kind"] == "bulk" and 'name="to_other" value="B"' in page
    assert re.search(r'value="__other__"\s+selected', page) and not re.search(r'data-dest-other\s+hidden', page)
    assert "Your price" in page or "hv-err" in page
    # the Command Center keeps its Hub list and an optional collateral


def test_the_hover_card_is_built_once_and_every_page_with_tips_loads_it():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "app/web"
    import re
    assert not re.search(r"^\.ftip", (root / "static/app.css").read_text(), re.M)        # the card's rules live in one file
    for tpl in root.joinpath("templates").rglob("*.html"):
        html = tpl.read_text()
        if "/static/tips.js" in html:
            assert "/static/css/hover-card.css" in html, tpl.name


def test_a_bulk_pickup_without_m3_or_a_link_is_outlined_and_nothing_is_quoted(site, monkeypatch):
    c, db = site
    seen = []
    real = board.simulate
    monkeypatch.setattr(board, "simulate", lambda db, **kw: seen.append(kw) or real(db, **kw))
    _sign_in(c, monkeypatch)
    page = c.get("/", params={"kind": "bulk", "to": "C-N4OD", "ps": ["A", "B", "D"], "pv": ["120k", "", ""]}).text
    assert not seen and "Your price" not in page
    assert page.count("hv-prow is-missing") == 2 and re.search(r'class="hv-need"\s*>Required: m³ or Janice link<', page)
    assert "UNREAD" not in page
    fine = c.get("/", params={"kind": "bulk", "to": "C-N4OD", "ps": ["A", "B"], "pv": ["120k", "80k"]}).text
    assert seen and "is-missing" not in fine and re.search(r'class="hv-need" hidden', fine)
    assert re.search(r'class="hv-need" hidden', c.get("/?kind=bulk").text)            # an empty form says nothing yet


def test_a_volume_typed_with_a_decimal_comma_is_not_ten_times_the_haul(site, monkeypatch):
    """'825448,6' is 825,448.6 m³ however the customer writes it; the page carries what reads it back."""
    c, db = site
    seen = []
    real = board.simulate
    monkeypatch.setattr(board, "simulate", lambda db, **kw: seen.append(kw) or real(db, **kw))
    _sign_in(c, monkeypatch)
    for typed in ("825448,6", "825.448,6", "825,448.6", "825 448,6"):
        page = c.get("/", params={"kind": "bulk", "to": "C-N4OD", "ps": ["A"], "pv": [typed]}).text
        assert seen[-1]["pickups"] == [("A", pytest.approx(825_448.6))], typed
        assert "825,449 m³" in page and "8,254,486" not in page
    c.get("/", params={"kind": "courier", "frm": "D", "to": "C-N4OD", "m3": "200.000", "collateral": "1.500.000.000,50"})
    assert seen[-1]["m3"] == 200_000 and seen[-1]["collateral"] == pytest.approx(1_500_000_000.5)


def test_stages_follow_eve_for_couriers_and_the_job_for_bulk():
    from types import SimpleNamespace as NS
    st = lambda *a: (portal.stage_of(*a)["label"], portal.stage_of(*a)["done"])
    assert st("courier", "outstanding", None) == ("Pending", False)
    assert st("courier", "in_progress", None) == ("Accepted", False)
    assert st("courier", "finished", None) == ("Completed", True)
    assert portal.stage_of("courier", "expired", None)["cancelled"]
    assert [st("bulk", s, None)[0] for s in ("new", "accepted", "hauling", "delivered")] == ["Pending", "Accepted", "In transit", "Delivered"]
    waiting = NS(returns=[NS(status="outstanding")], contracts=[NS(status="finished")])
    assert st("bulk", "delivered", waiting) == ("Contracted back", False)           # waiting for the customer
    assert portal.stage_of("bulk", "delivered", waiting)["hauled"]                     # the haul itself is done
    taken = NS(returns=[NS(status="finished")], contracts=[NS(status="finished")])
    assert st("bulk", "delivered", taken) == ("Completed", True)                       # they accepted it
    assert st("bulk", "closed", waiting) == ("Completed", True)                        # or the job was closed
    gone = NS(returns=[], contracts=[NS(status="expired")])
    assert portal.stage_of("bulk", "closed", gone)["cancelled"]
    bad_return = NS(returns=[NS(status="rejected")], contracts=[NS(status="finished")])
    assert st("bulk", "delivered", bad_return) == ("Delivered", False)


def test_a_contract_opens_its_tracker_over_the_map_and_no_one_elses_can_be_opened(site, monkeypatch):
    """Clicking a contract puts its route on the map and a status strip over it; the same view
    has its own link. Only their own orders; nothing of how the job is flown."""
    c, db = site
    mine = _contract(db, 30, issuer=9001, frm=102, to=104, volume=60_000, reward=25e6, collateral=2e9, status="outstanding")
    _contract(db, 31, issuer=9077, name="Stranger", corp=7070, frm=103, to=104, status="outstanding")
    db.commit()
    _sign_in(c, monkeypatch)
    home = c.get("/").text
    assert 'data-order="c30"' in home and 'href="/order/c30"' in home and 'data-order="c31"' not in home and ">PENDING<" in home
    assert 'id="hs-tracker" hidden' in home and "/static/haul-order.js" in home and c.get("/static/haul-order.js").status_code == 200
    assert json.loads(re.search(r'id="hs-order-data">(.*?)</script>', home, re.S).group(1)) is None       # nothing open yet
    # what the strip is filled from, with the job's route for the map
    d = c.get("/order/c30.json?map=1").json()
    assert (d["ref"], d["kind"], d["title"], d["label"], d["at"]) == ("c30", "courier", "A → C-N4OD", "Pending", 0)
    assert d["stages"] == ["Pending", "Accepted", "Completed"] and ["Collateral", "2,000,000,000 ISK"] in d["facts"]
    assert d["map"]["detail"] == "line" and len(d["map"]["jumps"]) == 1 and d["map"]["pilots"] == []
    assert set(d) == {"ref", "kind", "title", "stages", "at", "label", "done", "cancelled", "accept", "times", "facts", "price", "route", "map"}
    assert "map" not in c.get("/order/c30.json").json()                                                  # the minute check is light
    # its own link: the same page, opened on the order (its map already in place)
    page = c.get("/order/c30")
    assert page.status_code == 200 and "Your contracts" in page.text and 'name="frm"' in page.text
    opened = json.loads(re.search(r'id="hs-order-data">(.*?)</script>', page.text, re.S).group(1))
    assert opened["ref"] == "c30" and opened["label"] == "Pending" and "legs" not in opened
    m = _map(page.text)
    assert m["detail"] == "line" and len(m["jumps"]) == 1
    for word in ("Competitor", "Profit", "Floor", "hv-step"):
        assert word not in page.text, word
    # it moves on as EVE does
    mine.status = "in_progress"
    db.commit()
    assert c.get("/order/c30.json").json()["label"] == "Accepted"
    mine.status = "finished"
    db.commit()
    got = c.get("/order/c30.json").json()
    assert got["label"] == "Completed" and got["done"] is True
    # someone else's order, a bulk id that isn't theirs, junk: not found
    for ref in ("c31", "b1", "c99999", "x30", "c30;drop"):
        assert c.get(f"/order/{ref}").status_code == 404, ref
        assert c.get(f"/order/{ref}.json").status_code == 404, ref
    # signed out: back to sign-in
    c.post("/logout", data={"csrf": re.search(r'name="csrf" value="([^"]+)"', c.get("/").text).group(1)})
    assert c.get("/order/c30", follow_redirects=False).headers["location"] == "/login"


def test_a_discord_quote_comes_with_see_the_route(site, monkeypatch):
    """The quote card is sent with a See the route button: the site opened on that same quote
    (seen=1, so it isn't counted as a second quote)."""
    import asyncio
    from urllib.parse import parse_qs, urlparse
    from app.discord_bot import route_url, track_view
    import app.haul_app as ha

    url = route_url("courier", "LJ-TZW", "C-N4OD", "250k", "1b")
    q = parse_qs(urlparse(url).query)
    assert url.startswith("http://haul.example.test/?") and q == {"kind": ["courier"], "to": ["C-N4OD"], "frm": ["LJ-TZW"],
                                                                    "m3": ["250k"], "collateral": ["1b"], "seen": ["1"]}
    bulk = parse_qs(urlparse(route_url("bulk", "LJ-TZW", "C-N4OD", "", None, "https://janice.e-351.com/a/AbC")).query)
    assert bulk["kind"] == ["bulk"] and bulk["pickups"] == ["LJ-TZW https://janice.e-351.com/a/AbC"]

    async def build():                                   # discord.py views need a running loop
        return track_view(url)
    (button,) = asyncio.run(build()).children
    assert button.label == "See the route" and button.url == url and button.style.name == "link"
    monkeypatch.setattr(ha.settings, "link_client_id", "")
    assert route_url("courier", "A", "B", "1", None) is None and track_view(None) is None    # no site set up: no button
    src = open("app/discord_bot.py").read()
    sends = src[src.index("ans = await asyncio.to_thread(work)"):src.index("if who[\"is_owner\"]:")]
    assert sends.count("route=url)") == 2 and "view=" not in sends   # the link lives in the card; no button under it


def test_see_the_route_signs_in_first_then_lands_on_the_quote_uncounted(site):
    import app.haul_app as ha
    assert ha._return_to("/?kind=courier&frm=A&to=B&m3=1&seen=1") == "/?kind=courier&frm=A&to=B&m3=1&seen=1"
    for bad in ("/?kind=courier", "//evil.example/?seen=1", "https://evil.example/?seen=1", "/admin?seen=1", None):
        assert ha._return_to(bad) == "/", bad
    assert ha._return_to("/order/c30") == "/order/c30"
    src = open("app/haul_app.py").read()
    assert 'record=request.query_params.get("seen") != "1"' in src

def test_an_alt_of_a_raised_discord_customer_gets_the_same_raise_on_the_site(site, monkeypatch):
    """The owner raised a Discord account. Any character linked to that account's customer group
    (here: an alt signed in on the site) is quoted with the same raise, the same number per route,
    as on Discord. A new sign-in is told to the owner so the alt can be linked."""
    c, db = site
    from app.models import HaulDiscordUser, HaulWebCustomer, Notification
    db.add(HaulDiscordUser(discord_user_id=777, discord_name="rival", character_id=9500, character_name="Rival Main",
                           corporation_id=5001))
    customers.set_discord_markup(db, 777, .3, .8)
    db.commit()
    _sign_in(c, monkeypatch, cid=9600, name="Kaz Alt", corp=5001)
    assert db.scalar(select(Notification).where(Notification.ref == "site_signin:9600")) is not None
    plain = board.simulate(db, kind="courier", frm="A", to="C-N4OD", m3=100_000)["quote"].price
    url = "/?kind=courier&frm=A&to=C-N4OD&m3=100k&collateral=0"
    before = c.get(url).text
    assert f"{plain:,.0f}" in before                                    # not tied to anyone yet: no raise
    # the owner links the alt to the rival's customer (the group of the Discord login's character)
    from app.services.hauling_v2 import setup
    assert setup.resolve_name(db, "kaz alt") == ("character", 9600, "Kaz Alt")
    assert setup.resolve_name(db, "Rival Main") == ("character", 9500, "Rival Main")
    assert "Kaz Alt" in setup.known_names(db) and "Rival Main" in setup.known_names(db)
    group = customers.create_group(db)
    customers.link(db, group, "character", 9500, "Rival Main", head=True)
    customers.link(db, group, "character", 9600, "Kaz Alt")
    db.commit()
    who = db.get(HaulWebCustomer, 9600)
    assert portal.discord_behind(db, who).discord_user_id == 777
    raise_ = customers.markup_for(.3, .8, 777, "A", "C-N4OD")
    assert .3 <= raise_ <= .8 and portal._markup(db, who, "A", "C-N4OD") == raise_
    assert portal._markup(db, who, "C-N4OD", "A") == raise_                         # either way round, as on Discord
    after = c.get(url).text
    assert f"{round(plain * (1 + raise_)):,.0f}" in after and "andom" not in after
    # a block on that Discord account follows the alt too
    db.get(HaulDiscordUser, 777).quotes_blocked = True
    db.commit()
    assert "Your price" not in c.get(url).text


def test_the_owner_sees_who_signed_in_on_the_site_and_what_they_are_priced_as(site, monkeypatch):
    c, db = site
    _sign_in(c, monkeypatch, cid=9600, name="Kaz Alt", corp=5001)
    _sign_in(c, monkeypatch, cid=9601, name="Plain Pilot", corp=5001)
    g = customers.create_group(db)
    customers.link(db, g, "character", 9600, "Kaz Alt", head=True)
    g.markup_min, g.markup_max = .3, .8
    db.commit()
    from app.services.hauling_v2 import setup
    people = {p["name"]: p for p in setup.lists(db)["site"]["people"]}
    assert people["Kaz Alt"]["customer"] == "Kaz Alt" and people["Kaz Alt"]["raise"] == "30-80"
    assert people["Plain Pilot"]["customer"] == "" and people["Plain Pilot"]["raise"] == ""


def test_a_tracking_link_opened_before_signing_in_lands_on_the_order_after(site, monkeypatch):
    """Someone who has never been on the site opens their tracking link: EVE sign-in registers
    them and brings them back to that order, not the front page. Only an order path is ever
    returned to."""
    c, db = site
    from app.models import HaulWebCustomer
    _contract(db, 30, issuer=9001, frm=102, to=104, volume=60_000, status="outstanding")
    db.commit()
    assert db.get(HaulWebCustomer, 9001) is None
    assert c.get("/order/c30", follow_redirects=False).headers["location"] == "/login"
    assert _sign_in(c, monkeypatch).headers["location"] == "/order/c30"          # registered, and back to the order
    assert db.get(HaulWebCustomer, 9001) is not None
    page = c.get("/order/c30")
    assert page.status_code == 200 and json.loads(re.search(r'id="hs-order-data">(.*?)</script>', page.text, re.S).group(1))["ref"] == "c30"
    # a plain sign-in, or anything but an order path, goes to the front page
    c.post("/logout", data={"csrf": re.search(r'name="csrf" value="([^"]+)"', c.get("/").text).group(1)})
    assert _sign_in(c, monkeypatch).headers["location"] == "/"
    c.post("/logout", data={"csrf": re.search(r'name="csrf" value="([^"]+)"', c.get("/").text).group(1)})
    c.get("/order/../hauling-v2", follow_redirects=False)
    assert _sign_in(c, monkeypatch).headers["location"] == "/"


def test_a_main_sees_contracts_from_an_alt_the_owner_linked_before_they_ever_signed_in(site, monkeypatch):
    """The owner pre-links a customer: their main, plus the alt corp (or alt character) they
    contract from. The alt's contracts, sent personally from inside that corp, show for the
    main on first sign-in, and the tracking link opens. Unlinked, they don't."""
    c, db = site
    alt = _contract(db, 40, issuer=9050, name="Alt Hauler", corp=7777, frm=102, to=104, volume=90_000,
                    status="outstanding")                                     # personal, from inside the alt corp
    _contract(db, 41, issuer=9051, name="Other Alt", corp=7778, frm=103, to=104, status="outstanding")
    db.commit()
    assert json.loads(alt.raw_json)["for_corporation"] is False
    _sign_in(c, monkeypatch, cid=9001, name="Main")
    assert 'data-order="c40"' not in c.get("/").text and c.get("/order/c40").status_code == 404
    group = customers.create_group(db)                                         # the owner links them up
    customers.link(db, group, "character", 9001, "Main", head=True)
    customers.link(db, group, "corporation", 7777, "Alt Corp")
    db.commit()
    home = c.get("/").text
    assert 'data-order="c40"' in home and 'data-order="c41"' not in home and "ALT · Alt Corp" in home
    assert c.get("/order/c40").status_code == 200
    # or the alt character itself instead of its corp
    customers.unlink(db, "corporation", 7777)
    customers.link(db, group, "character", 9051, "Other Alt")
    db.commit()
    home = c.get("/").text
    assert 'data-order="c41"' in home and 'data-order="c40"' not in home


def test_the_owner_previews_a_link_as_the_customer_read_only(site, monkeypatch):
    """A ticket from the main app opens the site as that customer (one who never signed in too),
    on the order, with a banner. Nothing can be quoted or sent, and no sign-in is recorded."""
    c, db = site
    from app.models import HaulWebCustomer
    from app.services.hauling_v2 import preview
    _contract(db, 50, issuer=9060, name="Never Here", corp=7700, frm=102, to=104, volume=70_000, status="in_progress")
    db.commit()
    assert preview.for_key(db, "contract:50") == (9060, "c50")
    t = preview.ticket(9060, "c50")
    assert preview.read(t)[0] == 9060 and preview.read(t + "x") is None and preview.read("junk") is None
    body, sig = t.split(".")
    import base64
    forged = base64.urlsafe_b64encode(base64.urlsafe_b64decode(body + "==").replace(b"9060", b"9001")).decode().rstrip("=")
    assert preview.read(forged + "." + sig) is None                                     # another customer: the signature fails
    assert preview.read(preview.ticket(9060, "c50", now=1_000)) is None                    # expired
    assert c.get("/preview?t=bad", follow_redirects=False).headers["location"] == "/login"
    r = c.get(f"/preview?t={t}", follow_redirects=False)
    assert r.headers["location"] == "/order/c50"
    with TestClient(__import__("app.haul_app", fromlist=["app"]).app) as other:                # used once: a copy is dead
        assert other.get(f"/preview?t={t}", follow_redirects=False).headers["location"] == "/login"
    page = c.get("/order/c50").text
    assert "PREVIEW" in page and "Never Here" in page and "Exit preview" in page
    assert json.loads(re.search(r'id="hs-order-data">(.*?)</script>', page, re.S).group(1))["ref"] == "c50"
    assert c.get("/order/c50.json").json()["ref"] == "c50"
    monkeypatch.setattr(portal, "closed_to", lambda db, who: None)                        # as if they could be quoted
    assert "quotes are off" in c.get("/?kind=courier&frm=A&to=C-N4OD&m3=1000&collateral=1").text
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert c.post("/alt/start", data={"csrf": token}, follow_redirects=False).status_code == 403
    assert db.get(HaulWebCustomer, 9060) is None                                           # nobody signed in
    import time as _t
    real = _t.time
    monkeypatch.setattr(_t, "time", lambda: real() + preview.PREVIEW_SECONDS + 5)            # half an hour later
    assert c.get("/order/c50", follow_redirects=False).headers["location"] == "/login"
    monkeypatch.setattr(_t, "time", real)
    assert "Preview closed" in c.get("/preview/exit").text
    assert c.get("/order/c50", follow_redirects=False).headers["location"] == "/login"


def test_a_combined_link_shows_both_jobs_each_tracked_and_the_price_offered(site, monkeypatch):
    """Two jobs running opposite ways, saved as one link with a return discount: the customer
    sees both jobs (each its own tracker), each way's price, the discount and the total; never
    fuel, profit or what pairing saves. Someone else can't open it."""
    c, db = site
    from app.services import hauls
    out_c = _contract(db, 60, issuer=9001, kind="item_exchange", frm=101, volume=600_000, status="finished")
    back_c = _contract(db, 61, issuer=9001, kind="item_exchange", frm=104, volume=200_000, status="finished")
    big, small = hauls.take_in(db, out_c, None), hauls.take_in(db, back_c, None)
    big.dest_system_id, small.dest_system_id = 4, 1
    db.commit()
    row = board.save_pair_link(db, small.id, big.id, 0.5)              # either order: the bigger way is Out
    db.commit()
    assert (row.out_job_id, row.back_job_id) == (big.id, small.id) and row.total == row.out_price + round(row.back_price / 2)
    assert board.save_pair_link(db, big.id, small.id, 0.25).id == row.id                     # one link per pair
    row.discount = 0.5
    db.commit()
    assert board.save_pair_link(db, big.id, big.id, 0) is None
    _sign_in(c, monkeypatch)
    page = c.get(f"/order/p{row.id}")
    assert page.status_code == 200
    text = page.text
    assert "Two-way haul" in text and "Return load discount −50%" in text and f"{row.total:,.0f}" in text
    for word in ("Fuel", "fuel", "Profit", "profit", "saves", "SAVES"):
        assert word not in text.split('id="hs-order-data"')[0].split("<body")[1], word
    d = json.loads(re.search(r'id="hs-order-data">(.*?)</script>', text, re.S).group(1))
    assert d["kind"] == "pair" and [p["ref"] for p in d["parts"]] == [f"b{big.id}", f"b{small.id}"]
    assert all(p["stages"] for p in d["parts"]) and d["price"]["total"] == row.total
    assert c.get(f"/order/p{row.id}.json").json()["parts"][1]["ref"] == f"b{small.id}"
    m = c.get(f"/order/p{row.id}.json?map=1").json()["map"]                           # the two flown as one run
    ways = {(j["a"], j["b"]) for j in m["jumps"] if j["loaded"]}
    assert len(m["jumps"]) >= 2 and len(ways) >= 2 and m["pilots"] == []               # loaded both ways
    single = c.get(f"/order/b{big.id}").text                                               # a single job: its own price
    assert "Your order" in single and "Quote" in single
    js = (Path(__file__).resolve().parents[1] / "app/web/static/haul-order.js").read_text()
    assert "d.parts" in js and "RETURN" in js
    c.post("/logout", data={"csrf": re.search(r'name="csrf" value="([^"]+)"', c.get("/").text).group(1)})
    _sign_in(c, monkeypatch, cid=9002, name="Second", corp=5002)
    assert c.get(f"/order/p{row.id}").status_code == 404


def test_goods_in_a_hauling_division_move_the_job_on_and_the_map_flies_the_whole_run(site, monkeypatch):
    """The owner keeps customer goods in a division named Hauling. Goods of a job showing there
    at its drop-off count as arrived without a tick: the pickup is ticked for them, the job is
    hauling, the customer's tracker says In transit with the loads delivered, and Delivered once
    all of it is there. The order's map is the run as flown, from the first pickup on."""
    c, db = site
    from app.models import Asset, ContractItem, EntityName, Setting
    from app.services import bulk, hauls, jump
    from app.services.bulk_plan import VOLUMES_KEY
    from tests.test_hauling_v2_center import HOME
    db.merge(EntityName(entity_id=11, name="Raven", category="inventory_type"))
    jump._set_json(db, VOLUMES_KEY, {"11": 50_000})
    k = _contract(db, 70, issuer=9001, kind="item_exchange", frm=101, volume=1_000_000, status="finished")
    db.add(ContractItem(record_id=970, contract_id=70, type_id=11, quantity=20, is_included=True))
    job = hauls.take_in(db, k, None)
    job.dest_system_id, job.status = 4, "accepted"
    db.add(Setting(key=f"division:{HOME}:3", value="Hauling"))
    db.commit()
    assert hauls.hauling_divisions(db) == [(HOME, "CorpSAG3")]
    assert bulk.check_arrivals() == 0                                           # nothing there yet
    db.add(Asset(item_id=880001, owner_type="corporation", owner_id=HOME, type_id=11, quantity=8,
                 location_id=104, site_id=104, division="CorpSAG3"))
    db.add(Asset(item_id=880002, owner_type="corporation", owner_id=HOME, type_id=11, quantity=5,
                 location_id=104, site_id=104, division="CorpSAG1"))               # another division: not counted untick'd
    db.commit()
    # another job for the same item, nothing accepted yet: those goods aren't its own
    k2 = _contract(db, 71, issuer=9001, kind="item_exchange", frm=101, volume=100_000, status="outstanding")
    db.add(ContractItem(record_id=971, contract_id=71, type_id=11, quantity=2, is_included=True))
    waiting = hauls.take_in(db, k2, None)
    assert waiting.id != job.id
    waiting.dest_system_id, waiting.status = 4, "hauling"                       # wrongly moved on before: put back
    db.commit()
    assert bulk.check_arrivals() == 1
    db.expire_all()
    assert db.get(type(job), waiting.id).status == "new"
    assert bulk.check_arrivals() == 0 and hauls.waiting_count(db) >= 1
    db.delete(db.get(type(job), waiting.id))
    db.delete(k2)
    db.commit()
    db.expire_all()
    job = db.get(type(job), job.id)
    assert job.status == "hauling" and hauls.legs(db, job)[0]["rows"][0]["in_division"] == 8
    sm = hauls.summary(db, job)                    # 8 of 20 there: in flight, not all hauled
    assert not hauls.cleared(job) and sm["stage"] == "collecting" and sm["pct"] == pytest.approx(0.4)
    from app.services.hauling_v2 import board
    lane, card = board._job_card(db, job)           # on its way, and only the rest gets planned
    assert lane == "flight" and card["selectable"]
    _hub, stops, _p = board._job_stops(db, job)
    assert list(stops.values()) == [pytest.approx(600_000)]
    assert [n for rows in board._stop_items(db, job, set(stops)).values() for _t, _u, n in rows] in ([], [12])
    _sign_in(c, monkeypatch)
    d = c.get(f"/order/b{job.id}.json?map=1").json()
    assert d["label"] == "In transit"
    shown = dict(d["facts"])["Delivered"]
    assert shown.endswith("loads") and shown.split(" of ")[0] != "0"                   # 8 of 20 Ravens there
    m = d["map"]
    assert m["jumps"] and m["jumps"][0]["loaded"] and not m["jumps"][-1]["loaded"]   # first pickup, then home
    assert len(m["jumps"]) > 1 and all(j["pilots"] == [] for j in m["jumps"]) and m["pilots"] == []
    db.query(Asset).filter(Asset.item_id == 880001).update({"quantity": 20})
    db.commit()
    assert c.get(f"/order/b{job.id}.json").json()["label"] == "Delivered"


def test_see_the_route_link_through_sign_in_shows_the_price_and_records_nothing(site, monkeypatch):
    c, db = site
    from app.models import HaulPriceSnapshot
    url = "/?kind=courier&frm=D&to=C-N4OD&m3=200k&collateral=10b&seen=1"
    assert c.get(url, follow_redirects=False).headers["location"] == "/login"          # signed out: sign in first
    back = _sign_in(c, monkeypatch)
    assert back.headers["location"] == url                                               # ...then straight back to the quote
    page = c.get(url).text
    assert "Your price" in page and "D" in page
    assert db.scalars(select(HaulPriceSnapshot).where(HaulPriceSnapshot.source == "quote")).all() == []   # the bot already counted it


def test_a_delivered_bulk_job_counts_in_the_customers_totals(site, monkeypatch):
    c, db = site
    from app.models import HaulWebCustomer
    from app.services import hauls
    k = _contract(db, 71, issuer=9001, kind="item_exchange", frm=101, volume=900_000, status="finished")
    job = hauls.take_in(db, k, None)
    db.commit()
    _sign_in(c, monkeypatch)
    who = db.get(HaulWebCustomer, 9001)
    before = portal.history(db, who)["stats"]
    job.status = "delivered"                                  # cargo there, not yet contracted back
    db.commit()
    after = portal.history(db, who)["stats"]
    assert after["hauls"] == before["hauls"] + 1 and after["m3"] == before["m3"] + 900_000
    assert after["open"] == before["open"] - 1
    assert portal.stage_of("bulk", "delivered")["hauled"] and not portal.stage_of("bulk", "hauling")["hauled"]
    assert portal.stage_of("courier", "finished")["hauled"] and not portal.stage_of("courier", "in_progress")["hauled"]


def test_the_list_and_the_opened_order_show_the_same_stage(site, monkeypatch):
    c, db = site
    from app.models import BulkReturn, HaulWebCustomer
    from app.services import hauls
    k = _contract(db, 72, issuer=9001, kind="item_exchange", frm=101, volume=400_000, status="finished")
    job = hauls.take_in(db, k, None)
    job.status = "delivered"
    db.add(BulkReturn(contract_id=880, job_id=job.id, status="outstanding"))
    db.commit()
    _sign_in(c, monkeypatch)
    who = db.get(HaulWebCustomer, 9001)
    row = lambda: next(j for j in portal.history(db, who)["jobs"] if j["ref"] == f"b{job.id}")   # noqa: E731
    assert row()["stage"] == c.get(f"/order/b{job.id}.json").json()["label"] == "Accept return"      # theirs to do, in their words
    assert portal.order_stage(db, "bulk", job.status, job)["label"] == "Contracted back"            # your own pages keep yours
    # and the same colour: blue and pulsing (theirs to accept), in the list as after opening it; never green yet
    import re
    pill = lambda: re.search(rf'data-order="b{job.id}".*?<i class="([^"]+)" data-stage>', c.get("/").text, re.S).group(1)   # noqa: E731
    assert pill() == "hv-pill hs-pill-live hs-pill-accept" and row()["accept"] and not row()["complete"]
    assert c.get(f"/order/b{job.id}.json").json()["accept"] is True and not c.get(f"/order/b{job.id}.json").json()["done"]
    db.query(BulkReturn).filter(BulkReturn.contract_id == 880).update({"status": "finished"})
    db.commit()
    db.expire_all()
    assert row()["stage"] == c.get(f"/order/b{job.id}.json").json()["label"] == "Completed" and row()["done"]
    assert pill() == "hv-pill hv-pill-ok" and c.get(f"/order/b{job.id}.json").json()["accept"] is False
    from pathlib import Path
    js = Path("app/web/static/haul-order.js").read_text()
    assert "d.accept ? 'hs-pill-live hs-pill-accept'" in js and ".hs-pill-accept { animation:" in Path("app/web/static/css/haul-site.css").read_text()


def test_an_isk_value_typed_as_m3_gets_a_message_not_a_server_error(site, monkeypatch):
    """A customer pasted 17,222,135,864 (an ISK value) into the m³ box: that was ~50,000 loads
    and the page fell over. Now it says what's wrong."""
    c, db = site
    _sign_in(c, monkeypatch)
    r = c.get("/", params={"kind": "bulk", "to": "C-N4OD", "ps": ["A"], "pv": ["17222135864.17"], "to_other": ""})
    assert r.status_code == 200 and "more than a quote covers" in r.text
    r = c.get("/", params={"kind": "courier", "frm": "A", "to": "C-N4OD", "m3": "17222135864", "collateral": "1b"})
    assert r.status_code == 200 and "more than a quote covers" in r.text
    assert "more than a quote covers" not in c.get("/", params={"kind": "bulk", "to": "C-N4OD", "ps": ["A"], "pv": ["1.2m"]}).text


def test_a_very_long_run_of_jumps_never_runs_out_of_stack():
    from app.services.hauling_v2 import planner as pl
    for n in (600, pl.MAX_HOLD_JUMPS, 5000):
        out = pl.fatigue_holds([5.66] * n)
        assert len(out["holds"]) == n and out["finish"] > 0


def test_a_bulk_move_inside_one_system_is_freighter_work_not_a_jump_run(site):
    """Reprocessed in AC2E-3, hauled to another station there: structure to structure is
    freighter work at the single-system rate, with freighter runs and no jump plan, on the
    simulator, a saved simulation's card and any run it's ticked into."""
    c, db = site
    from app.services.hauling_v2 import board, pricing
    s = pricing.load_settings(db)
    sim = board.simulate(db, kind="bulk", to="C-N4OD", pickups=[("C-N4OD", 18_923_187.0)])
    assert sim["error"] is None and sim["quote"].rule == pricing.RULE_LOCAL
    assert sim["quote"].price == 18_923_187.0 * s.local_rate and sim["quote"].fuel == 0
    assert not sim["run"]["steps"] and sim["local"] and sim["freighters"] is not None
    assert sim["sim"]["local"]
    # a freighter job may run past the jump freighter ceiling, not past a typo
    assert board.simulate(db, kind="bulk", to="C-N4OD", pickups=[("C-N4OD", 25_000_000.0)])["error"] is None
    assert "more than a quote covers" in board.simulate(db, kind="bulk", to="C-N4OD",
                                                         pickups=[("C-N4OD", 17_222_135_864.0)])["error"]
    # saved: an IN-SYSTEM card with freighter runs, never part of a jump run
    row = board.save_simulation(db, sim["sim"], pin=True)
    db.commit()
    card = board._sim_card(row, board._sim_of(row))
    assert "IN-SYSTEM" in card["pills"] and not card["selectable"] and "freighter" in card["sub"]
    assert board.card(db, f"sim:{row.id}")["freighters"] is not None
    assert not board.plan_selection(db, [], [], [row.id])["steps"]
    # with a pickup elsewhere too: the jump run for that one, the in-system m³ at the local rate on top
    mixed = board.simulate(db, kind="bulk", to="C-N4OD", pickups=[("A", 300_000.0), ("C-N4OD", 1_000_000.0)])
    alone = board.simulate(db, kind="bulk", to="C-N4OD", pickups=[("A", 300_000.0)])
    assert mixed["error"] is None and mixed["run"]["steps"]
    assert mixed["quote"].price == alone["quote"].price + 1_000_000.0 * s.local_rate


def test_the_customer_site_quotes_an_in_system_bulk_move_by_freighter(site, monkeypatch):
    c, db = site
    _sign_in(c, monkeypatch)
    page = c.get("/", params={"kind": "bulk", "to": "C-N4OD", "ps": ["C-N4OD"], "pv": ["2m"]}).text
    assert "more than a quote covers" not in page and "Server Error" not in page


def test_goods_still_at_a_pickup_or_in_your_own_hangars_never_count_as_hauled(site, monkeypatch):
    """A pickup in the drop-off's own system (Party Hub → AC2E-3): accepting its contract puts
    the goods in the Hauling division there, at the pickup. That isn't hauled. Nor is your own
    stock of the same items in another hangar. Only a Hauling division (or the corp's
    deliveries) at another station counts."""
    c, db = site
    from app.models import Asset, ContractItem, EntityName, Location, Setting
    from app.services import bulk, hauls, jump
    from app.services.bulk_plan import VOLUMES_KEY
    from tests.test_hauling_v2_center import HOME
    db.add(Location(location_id=109, name="C-N4OD - Party Hub", kind="structure", system_id=4, system_name="C-N4OD"))
    db.merge(EntityName(entity_id=11, name="Raven", category="inventory_type"))
    jump._set_json(db, VOLUMES_KEY, {"11": 50_000})
    k = _contract(db, 71, issuer=9001, kind="item_exchange", frm=109, volume=1_000_000, status="finished")
    db.add(ContractItem(record_id=971, contract_id=71, type_id=11, quantity=20, is_included=True))
    job = hauls.take_in(db, k, None)
    job.dest_system_id, job.status = 4, "accepted"
    db.add(Setting(key=f"division:{HOME}:3", value="Hauling"))
    db.add(Asset(item_id=880011, owner_type="corporation", owner_id=HOME, type_id=11, quantity=20,
                 location_id=109, site_id=109, division="CorpSAG3"))               # accepted: still at the pickup
    db.add(Asset(item_id=880012, owner_type="corporation", owner_id=HOME, type_id=11, quantity=20,
                 location_id=104, site_id=104, division="CorpSAG1"))               # your own Ravens, elsewhere
    db.commit()
    assert bulk.check_arrivals() == 0
    db.expire_all()
    job = db.get(type(job), job.id)
    assert job.status == "accepted" and not hauls.cleared(job)
    row = hauls.legs(db, job)[0]["rows"][0]
    assert row["in_division"] == 0 and row["at_dest"] == 0
    assert hauls.summary(db, job)["m3_hauled"] == 0
    hauls.set_cleared(db, job, 109, True)                                          # even ticked: own stock doesn't count
    db.commit()
    assert hauls.legs(db, job)[0]["rows"][0]["at_dest"] == 0
    db.add(Asset(item_id=880013, owner_type="corporation", owner_id=HOME, type_id=11, quantity=12,
                 location_id=104, site_id=104, division="CorpSAG3"))               # moved to the Hauling division at 104
    db.commit()
    assert hauls.legs(db, job)[0]["rows"][0]["at_dest"] == 12


def test_a_saved_simulation_done_by_hand_counts_for_a_customer(site, monkeypatch):
    """A haul done outside a contract (a simulation turned into a job): counted for a customer
    record at what they paid, it's a finished haul in their hub figures, their history and on
    their own page, and leaves the Board. Undo puts it back."""
    c, db = site
    from app.models import HaulGroupMember
    from app.services.hauling_v2 import board, customers, hub
    sim = board.simulate(db, kind="bulk", to="C-N4OD", pickups=[("A", 600_000.0)])
    row = board.save_simulation(db, sim["sim"], pin=True, name="Reprocess run")
    g = customers.create_group(db, name="Drezi")
    db.add(HaulGroupMember(group_id=g.id, kind="character", entity_id=9001))
    db.commit()
    assert board.card(db, f"sim:{row.id}")["customers"]
    before = next(x for x in hub.overview(db)["rows"] if x["g"].id == g.id)
    f0 = hub.detail(db, g)["figures"]
    assert board.count_for(db, row.id, g.id, 420_000_000)
    db.commit()
    db.expire_all()
    assert row.id not in {x.id for x, _s in board.pinned(db)}                           # off the Board
    f = hub.detail(db, g)["figures"]
    assert f["done"] == f0["done"] + 1 and f["paid"] == f0["paid"] + 420_000_000 and f["m3"] == f0["m3"] + 600_000
    st = next(x for x in hub.overview(db)["rows"] if x["g"].id == g.id)
    assert st["hauls"] == before["hauls"] + 1 and st["paid"] == before["paid"] + 420_000_000
    _sign_in(c, monkeypatch)
    page = c.get("/").text
    assert "Reprocess run" in page and 'data-order="m' not in page and "/order/m" not in page
    board.count_for(db, row.id, None)
    db.commit()
    db.expire_all()
    assert hub.detail(db, g)["figures"]["done"] == f0["done"] and row.id in {x.id for x, _s in board.pinned(db)}
