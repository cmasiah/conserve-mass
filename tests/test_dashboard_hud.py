"""The Hauling dashboard's HUD look: scoped styles, the presets and the numbers it shows."""
import re
from pathlib import Path

from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_contract_sync import CORP, raw_contract
from tests.test_db_locking import seeded  # noqa: F401 (fixture)

APP = Path(__file__).resolve().parents[1] / "app" / "web"


def test_dashboard_shows_the_hud_with_presets_and_the_live_counts(client, seeded):
    from app.services.contract_sync import store_batch
    store_batch(seeded, CORP, [raw_contract(contract_id=81), raw_contract(contract_id=82, status="in_progress", acceptor_id=5)], {})
    seeded.commit()
    page = client.get("/hauling").text
    assert 'class="hud"' in page and "/static/hud.css" in page and "HUD preview" not in page
    assert re.search(r'hud-l">Awaiting</span>\s*<span class="hud-v">1<', page)
    assert 'href="/contracts/81"' in page and 'href="/contracts/82"' in page
    for preset in ("Plan", "Quote", "Bulk", "Accept"):
        assert f"{preset}</b>" in page
    assert client.get("/hauling/preview").status_code == 404


def test_every_hud_rule_is_scoped_to_the_dashboard_wrapper():
    css = re.sub(r"/\*.*?\*/", "", (APP / "static" / "hud.css").read_text(), flags=re.S).replace("@layer hudtip {", "")
    selectors = [s.strip() for block in re.findall(r"([^{}]+)\{", css) for s in block.split(",") if s.strip()]
    assert selectors and all(s.startswith(".hud") for s in selectors)
    assert not [s for s in selectors if not re.match(r"^\.hud(\s|$|[.:\[])", s)]
    users = [p.name for p in (APP / "templates").rglob("*.html") if "hud.css" in p.read_text()]
    assert sorted(users) == sorted(["dashboard.html", "home.html", "industry_jobs.html", "industry_slots.html", "market.html", "pi.html", "industry_assets.html", "industry_materials.html", "industry_ships.html", "industry_blueprints.html", "hauls.html", "characters.html", "settings_notifications.html", "system.html", "logs.html", "cherry.html", "link_done.html", "wallet.html"])


def test_home_keeps_its_layout_and_data_in_the_hud_look(client, seeded):
    page = client.get("/").text
    assert 'class="hud"' in page and "/static/hud.css" in page and "/static/home.css" in page
    # Same pieces as before: the KPI strip, the four cards, the banner.
    for label in ("Awaiting pickup", "In transit", "Earned 30d", "Mfg slots free", "Jobs ready",
                  "Below min", "Characters"):
        assert f'kpi-l">{label}</span>' in page
    for panel in ("Hauling", "Industry", "Skill queues", "Stockpile"):
        assert f"<h2>{panel}</h2>" in page
    assert "Welcome back" in page and 'class="hero"' in page
    # Not the dashboard's pieces: no presets, drawer or meter cards.
    assert "hud-preset" not in page and "hud-drawer" not in page and "hud-kpi" not in page


def test_hud_pages_follow_the_text_and_hover_rules(client, seeded):
    """Design spec: no native title= tooltips, no explainer paragraphs, short labels."""
    for name in ("dashboard.html", "home.html", "industry_jobs.html", "industry_slots.html", "market.html", "pi.html", "industry_assets.html", "industry_materials.html", "industry_ships.html", "industry_blueprints.html", "hauls.html", "characters.html", "settings_notifications.html", "system.html", "logs.html", "cherry.html", "link_done.html"):
        src = (APP / "templates" / name).read_text()
        assert "title=" not in src.replace("{% block title", ""), name
        assert not re.search(r'class="[^"]*\b(small muted|muted small)\b[^"]*"[^>]*>[^<{]{40,}', src), name
    page = client.get("/").text
    assert "<i class=\"wb-tip\">" in page and "(s)" not in page
