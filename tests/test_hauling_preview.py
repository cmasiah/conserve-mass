"""/hauling/preview: the dashboard's data in the HUD look, without touching the live page."""
import re
from pathlib import Path

from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_contract_sync import CORP, raw_contract
from tests.test_db_locking import seeded  # noqa: F401 (fixture)

STATIC = Path(__file__).resolve().parents[1] / "app" / "web" / "static"
TEMPLATES = Path(__file__).resolve().parents[1] / "app" / "web" / "templates"


def test_preview_shows_the_same_numbers_as_the_live_dashboard(client, seeded):
    from app.services.contract_sync import store_batch
    store_batch(seeded, CORP, [raw_contract(contract_id=81), raw_contract(contract_id=82, status="in_progress", acceptor_id=5)], {})
    seeded.commit()
    live, prev = client.get("/hauling"), client.get("/hauling/preview")
    assert live.status_code == prev.status_code == 200
    assert 'class="hud-preview"' in prev.text and "hud-preview" not in live.text
    assert "/static/hud-preview.css" in prev.text and "/static/hud-preview.css" not in live.text
    assert re.search(r'hud-l">Awaiting</span>\s*<span class="hud-v">1<', prev.text)        # the same count the live card shows
    assert 'class="card stat" ' in live.text and 'href="/contracts/81"' in prev.text and 'href="/contracts/82"' in prev.text
    assert "Plan</b>" in prev.text and "Quote</b>" in prev.text and "Bulk</b>" in prev.text and "Accept</b>" in prev.text
    assert "hud-drawer" in prev.text and 'title="' not in prev.text.split('class="hud-preview"')[1].split("</div>\n<script")[0].replace('title="Courier contracts', "")


def test_preview_is_read_only(client, seeded):
    from sqlalchemy import func, select
    from app.models import Contract
    before = seeded.scalar(select(func.count()).select_from(Contract))
    assert client.get("/hauling/preview").status_code == 200
    assert client.post("/hauling/preview").status_code == 405
    assert seeded.scalar(select(func.count()).select_from(Contract)) == before


def test_every_hud_rule_is_scoped_to_the_preview_wrapper():
    css = re.sub(r"/\*.*?\*/", "", (STATIC / "hud-preview.css").read_text(), flags=re.S)
    selectors = [s.strip() for block in re.findall(r"([^{}]+)\{", css) for s in block.split(",") if s.strip()]
    assert selectors and all(s.startswith(".hud-preview") for s in selectors), [s for s in selectors if not s.startswith(".hud-preview")]
    assert "#090d16" in css and "blur(12px)" in css and "font-size: 15px" in css


def test_the_stylesheet_is_loaded_only_by_the_preview_template():
    users = [p.name for p in TEMPLATES.rglob("*.html") if "hud-preview.css" in p.read_text()]
    assert users == ["hauling_preview.html"]
