"""The HUD look: scoped styles and the text and hover rules."""
import re
from pathlib import Path

from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)

APP = Path(__file__).resolve().parents[1] / "app" / "web"


def test_every_hud_rule_is_scoped_to_the_dashboard_wrapper():
    css = re.sub(r"/\*.*?\*/", "", (APP / "static" / "hud.css").read_text(), flags=re.S).replace("@layer hudtip {", "")
    selectors = [s.strip() for block in re.findall(r"([^{}]+)\{", css) for s in block.split(",") if s.strip()]
    assert selectors and all(s.startswith(".hud") for s in selectors)
    assert not [s for s in selectors if not re.match(r"^\.hud(\s|$|[.:\[])", s)]
    users = [p.name for p in (APP / "templates").rglob("*.html") if "hud.css" in p.read_text()]
    # The rest are on the ORE look (ore.css); Slots and Characters keep hud.css pieces under it.
    assert sorted(users) == sorted(["industry_slots.html", "industry_jobs.html", "industry_assets.html", "industry_materials.html", "industry_ships.html", "industry_blueprints.html", "characters.html", "link_done.html", "doctrines.html"])


def test_home_is_on_the_ore_look_and_shows_only_what_says_something(client, seeded):
    page = client.get("/").text
    assert 'class="ore-hud home"' in page and "/static/css/ore.css" in page and "/static/hud.css" not in page
    for label in ("Awaiting pickup", "In transit", "Earned 30d", "Mfg slots free", "Jobs ready", "Below min", "Characters"):
        assert f'k-l">{label}</span>' in page
    assert "<h2>Hauling</h2>" in page and "<h2>Industry</h2>" in page
    assert "<h2>Skill queues</h2>" not in page                     # its alerts sit in the Industry card
    assert "Welcome back" in page and 'class="hero hero-live"' in page and 'class="hs-hole"' in page and "haul-login.js" in page
    assert "0 expiring" not in page and "0 delivered" not in page and "Discord off" not in page
    assert "wb-tip" not in page and "hud-badge" not in page


def test_hud_pages_follow_the_text_and_hover_rules(client, seeded):
    """Design spec: no native title= tooltips, no explainer paragraphs, short labels."""
    for name in ("home.html", "industry_jobs.html", "industry_slots.html", "market.html", "pi.html", "industry_assets.html", "industry_materials.html", "industry_ships.html", "industry_blueprints.html", "characters.html", "settings_notifications.html", "system.html", "logs.html", "link_done.html"):
        src = (APP / "templates" / name).read_text()
        assert "title=" not in src.replace("{% block title", ""), name
        assert not re.search(r'class="[^"]*\b(small muted|muted small)\b[^"]*"[^>]*>[^<{]{40,}', src), name
    page = client.get("/").text
    assert "(s)" not in page

