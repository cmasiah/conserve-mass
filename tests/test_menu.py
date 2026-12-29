"""The side menu and the tabs behind its entries."""
import re

from tests.test_characters import client, seeded      # noqa: F401 (fixtures)
from tests.test_manufacturing import _as_logged_in_pilot   # noqa: F401  (pages run as the test pilot)


def _menu(page: str) -> list[tuple[str, str, bool]]:
    nav = page.split('<nav id="side-nav">')[1].split("</nav>")[0]
    return [(href, label, bool(active)) for href, active, label in re.findall(
        r'<a href="([^"]+)" class="nav-item( active)?"[^>]*>.*?<span class="nav-label">([^<]+)</span>', nav, re.S)]


def test_the_menu_has_fourteen_entries_and_the_folded_pages_are_tabs(client, seeded):
    """Materials, Ships and Blueprints are tabs of Assets; Logs and Notifications are tabs of
    System; the Industry Overview is part of Home. The four groups keep their names, and every
    folded page still answers at its own address with its menu entry lit."""
    page = client.get("/").text
    menu = _menu(page)
    assert [label for _h, label, _a in menu] == [
        "Home", "Command Center", "Contracts", "Discord", "Cherry Orchard", "Assets", "Market", "Wallet",
        "Slots &amp; Jobs", "Manufacturing", "Invention", "Planets", "Characters", "System"]
    assert [m for m in menu if m[2]] == [("/", "Home", True)]
    # The Jump Planner is a tab of Command Center (its menu entry stays lit there); Route study is inside Setup.
    jump = client.get("/jump").text
    assert [m[:2] for m in _menu(jump) if m[2]] == [("/hauling-v2", "Command Center")]
    strip = jump.split('class="ore-seg hv-modes"')[1].split("</nav>")[0]
    assert 'href="/jump" aria-pressed="true">Jump Planner' in strip and "Route study" not in strip
    assert 'href="/hauling-v2/study">Route study' in client.get("/hauling-v2/setup").text
    study = client.get("/hauling-v2/study").text
    assert 'href="/hauling-v2/setup" aria-pressed="true">Setup' in study and 'href="/hauling-v2/study" aria-pressed="true">Route study' in study
    for group in ("Services", "Assets", "Industry", "Admin"):
        assert f">{group}<" in page.split('<nav id="side-nav">')[1].split("</nav>")[0], group

    assets = (("/industry/assets", "Assets"), ("/industry/materials", "Materials"), ("/industry/ships", "Ships"),
              ("/industry/ships/doctrines", "Ships"), ("/industry/blueprints", "Blueprints"))
    for url, tab in assets:
        page = client.get(url).text
        assert [m[:2] for m in _menu(page) if m[2]] == [("/industry/assets", "Assets")], url
        strip = page.split('<nav class="sec-tabs" aria-label="Assets">')[1].split("</nav>")[0]
        assert re.findall(r'<a href="([^"]+)"( aria-current="page")?>([^<]+)</a>', strip) == [
            ("/industry/assets", ' aria-current="page"' if tab == "Assets" else "", "Assets"),
            ("/industry/materials", ' aria-current="page"' if tab == "Materials" else "", "Materials"),
            ("/industry/ships", ' aria-current="page"' if tab == "Ships" else "", "Ships"),
            ("/industry/blueprints", ' aria-current="page"' if tab == "Blueprints" else "", "Blueprints")], url
    for url, tab in (("/system", "System"), ("/logs", "Logs"), ("/discord/notifications", "Notifications")):
        page = client.get(url).text
        assert [m[:2] for m in _menu(page) if m[2]] == [("/system", "System")], url
        strip = page.split('<nav class="sec-tabs" aria-label="System">')[1].split("</nav>")[0]
        assert f'aria-current="page">{tab}</a>' in strip and strip.count("aria-current") == 1, url
        assert strip.count("<a ") == 3
