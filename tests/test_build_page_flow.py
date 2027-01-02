"""The build pages: where they open, the folds of their tables, and the colour of a wave."""
import json
import re
from pathlib import Path

from tests.test_manufacturing import _naglfar_x2, client, seeded  # noqa: F401

APP = Path(__file__).resolve().parents[1] / "app" / "web"


def _model(page):
    return json.loads(re.search(r'id="pn-model">(.*?)</script>', page, re.S).group(1))


def test_build_always_opens_on_the_plan(client, seeded, monkeypatch):  # noqa: F811
    _naglfar_x2(client, seeded, monkeypatch)
    for last in ("sell", "buy"):
        client.get(f"/industry/build/{last}")
        assert client.get("/industry/build", follow_redirects=False).headers["location"] == "/industry/build/plan"


def test_a_wave_has_one_colour_on_its_step_its_table_and_its_tiles(client, seeded, monkeypatch):  # noqa: F811
    _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/build/build").text
    waves = re.findall(r'<tbody class="pl-wave (wv-\d)" data-fold="">', page)
    card = page.split('class="bw-waves"')[1].split("</span>")[0]
    assert waves == ["wv-1", "wv-2", "wv-3"] and re.findall(r'<em class="(wv-\d)">(\d)</em>', card) == [("wv-1", "1"), ("wv-2", "2"), ("wv-3", "3")]
    tiles = _model(client.get("/industry/build/plan").text)["tiles"]
    named = {re.search(r'data-copy="([^"]+)"', t).group(1): n for n, t in enumerate(page.split('<tbody class="pl-wave')[1:], 1)}
    for t in tiles.values():
        assert t["wave"] == (named.get(t["name"]) if t["kind"] != "buy" and t["short"] else None), t["name"]
    assert {t["wave"] for t in tiles.values()} == {1, 2, 3, None}


def test_a_heading_across_a_table_folds_and_is_no_row_to_pick():
    css, ore = (APP / "static/app.css").read_text(), (APP / "static/css/ore.css").read_text()
    assert "tbody tr:hover > th[colspan]:first-child::before" in css and "tr:has(> th[colspan]):hover" in ore
    for name, folds in (("where", ("where-plans", "where-moved")), ("hauls", ("haul-now", "haul-trade", "haul-later"))):
        src = (APP / f"templates/partials/build/{name}.html").read_text()
        assert all(f'data-fold="{f}"' in src for f in folds) and src.count("fold_h(") == (2 if name == "where" else 1)
    assert "localStorage" in (APP / "static/ui.js").read_text().split("A group of table rows that folds")[1]


def test_steps_with_nothing_left_are_dimmed_but_never_the_one_you_are_on(client, seeded, monkeypatch):  # noqa: F811
    _naglfar_x2(client, seeded, monkeypatch)
    for step in ("plan", "sell"):
        page = client.get(f"/industry/build/{step}").text
        cards = {m.group(2): m.group(1).split() for m in re.finditer(r'<a class="(bw-step[^"]*)" href="/industry/build/(\w+)"', page)}
        assert len(cards) == 6 and "is-idle" not in cards[step] and "is-idle" not in cards["build"]
        for k, c in cards.items():
            assert not ("is-idle" in c and "is-todo" in c), k
            if k in ("blueprints", "buy", "haul"):
                assert ("is-idle" in c) == ("is-clear" in c), k
    assert "is-idle" in cards["plan"]
