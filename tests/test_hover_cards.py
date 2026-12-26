"""Every hover is a card: a title plus label / value rows, the Slots and Cherry Orchard look.

Pages mark a card with data-tip-head (and data-tip-rows, a JSON list of [label, value, note]);
tips.js draws it. These checks keep the cards on the pages and their rows readable."""
import html
import json
import re
from pathlib import Path

import pytest

from tests.test_assets import client  # noqa: F401 (fixture: signed in, csrf "t")
from tests.test_hauling_v2_center import center  # noqa: F401 (fixture: the test world with jobs)

ROOT = Path(__file__).resolve().parents[1]


def _cards(page: str) -> list[tuple[str, list]]:
    out = []
    for m in re.finditer(r'data-tip-head="([^"]*)"(?: data-tip-rows=\'([^\']*)\')?', page):
        rows = json.loads(html.unescape(m.group(2))) if m.group(2) else []
        out.append((html.unescape(m.group(1)), rows))
    return out


def test_the_macro_writes_a_title_rows_and_a_footnote():
    from app.web.templating import templates
    t = templates.env.from_string('{% from "partials/tipcard.html" import tc %}<b {{ tc("Hauler", [["Jobs", 3, "2 open"]], "note") }}>')
    out = t.render()
    assert 'data-tip-head="Hauler"' in out and 'data-tip="note"' in out
    assert _cards(out) == [("Hauler", [["Jobs", 3, "2 open"]])]


def test_the_script_draws_rich_cards_and_frames_every_hover():
    js = (ROOT / "app/web/static/tips.js").read_text()
    assert "data-tip-rows" in js and "ftip-rich" in js and "ftip-head" in js
    assert "label.classList.add('ftip-card')" in js           # plain labels wear the card frame too


@pytest.mark.parametrize("url", ["/hauling-v2", "/hauling-v2/ledger", "/contracts"])
def test_services_pages_carry_cards(client, center, url):  # noqa: F811
    page = client.get(url).text
    cards = _cards(page)
    assert cards, f"{url} has no hover cards"
    assert all(len(r) == 3 for _h, rows in cards for r in rows)   # label, value, note


def test_board_tiles_say_route_load_and_money(client, center):  # noqa: F811
    cards = dict(_cards(client.get("/hauling-v2").text))
    tile = next(rows for head, rows in cards.items() if "A → C-N4OD" in head)
    labels = [r[0] for r in tile]
    assert {"Route", "Volume", "Reward", "Collateral", "Issued"} <= set(labels)


@pytest.mark.parametrize("name", ["industry_jobs", "market", "wallet", "pi", "industry_assets", "home",
                                  "partials/system_live", "jump", "hauling_v2_setup", "hauling_v2_winloss",
                                  "hauling_v2_study", "discord_messages", "contracts", "hauling_v2_ledger"])
def test_each_page_template_uses_the_card(name):
    src = (ROOT / f"app/web/templates/{name}.html").read_text()
    assert 'import tc' in src and "tc(" in src


def test_nothing_in_a_hover_card_is_kept_on_one_line():
    """A card stops growing at its widest; a value that can't wrap then runs out of the box (a
    station's full name did). scripts/hover_check.py measures the real pages."""
    css = (ROOT / "app/web/static/css/hover-card.css").read_text()
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    assert "nowrap" not in css
    assert re.search(r"\.ftip \{[^}]*overflow-wrap: anywhere", css)
    assert re.search(r"\.tip-layer \.tip-row \{[^}]*white-space: normal", css)
    assert (ROOT / "scripts/hover_check.py").exists()


def test_the_menu_names_its_items_only_when_shrunk_to_icons():
    """A hover never repeats a label that is right there: the sidebar's items carry their name
    as a hover for the icon strip only (data-tip-when="nav-mini"), not as a title."""
    base = (ROOT / "app/web/templates/base.html").read_text()
    side = base[base.index("{% macro item("):base.index('<div class="who">')]
    for tag in re.findall(r'<(?:a|button)\b[^>]*class="nav-(?:item|group|fold)[^>]*>', side):
        assert "title=" not in tag and 'data-tip-when="nav-mini"' in tag and 'data-tip-side="right"' in tag, tag
    assert len(re.findall(r'data-tip-when="nav-mini"', side)) == 3
    js = (ROOT / "app/web/static/tips.js").read_text()
    assert "dataset.tipWhen" in js and "classList.contains(t.dataset.tipWhen)" in js
