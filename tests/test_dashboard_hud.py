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



def test_every_old_look_page_wears_the_new_look():
    """Assets, Materials, Ships, Blueprints, Doctrines and the "linked" page were the last in
    the glass look. They keep their markup but wear the same skin as Slots & Jobs (.hud.ore):
    no page is left in the old look, and the skin has no blue left for buttons and fields."""
    import re
    from pathlib import Path
    root = Path("app/web/templates")
    for name in ("industry_assets", "industry_materials", "industry_ships", "industry_blueprints", "doctrines", "link_done"):
        src = (root / f"{name}.html").read_text()
        assert '<div class="hud flat ore' in src, name
        head = re.search(r"{% block head %}(.*?){% endblock %}", src, re.S).group(1)
        assert "css/ore.css" in head and head.rstrip().endswith('css/ore-industry.css?v={{ ASSET_V }}">'), name    # the skin last, so it wins
    bare = [p.name for p in root.rglob("*.html") if re.search(r'class="hud(?: flat)?(?: [a-z-]+)*"', p.read_text())
            and not re.search(r'class="hud(?: flat)? ore', p.read_text())]
    assert bare == [], bare
    skin = Path("app/web/static/css/ore-industry.css").read_text()
    assert ".hud.ore button.primary" in skin and ".hud.ore select:focus" in skin


def test_the_sign_in_card_wears_the_look_too():
    from pathlib import Path
    src = Path("app/web/templates/login.html").read_text()
    assert '<div class="login ore-login">' in src and "css/ore.css" in src
    css = Path("app/web/static/app.css").read_text()
    assert ".ore-login .login-card { background: #131519;" in css and ".ore-login .login-card .btn.primary" in css
