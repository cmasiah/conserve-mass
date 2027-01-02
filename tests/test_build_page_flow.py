"""The build pages: where they open, the folds of their tables, and the colour of a wave."""
import json
import re
from pathlib import Path

from tests.test_manufacturing import _as_logged_in_pilot, _naglfar_x2, client, seeded  # noqa: F401

APP = Path(__file__).resolve().parents[1] / "app" / "web"


def _model(page):
    return json.loads(re.search(r'id="pn-model">(.*?)</script>', page, re.S).group(1))


def test_build_always_opens_on_the_plan(client, seeded, monkeypatch):  # noqa: F811
    _naglfar_x2(client, seeded, monkeypatch)
    for last in ("sell", "buy"):
        client.get(f"/industry/build/{last}")
        assert client.get("/industry/build", follow_redirects=False).headers["location"] == "/industry/build/plan"


def test_a_wave_has_one_colour_in_its_table_and_on_its_tiles(client, seeded, monkeypatch):  # noqa: F811
    _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/build/build").text
    waves = re.findall(r'<tbody class="pl-wave (wv-\d)" data-fold="">', page)
    assert waves == ["wv-1", "wv-2", "wv-3"] and "<span>3 waves</span>" in page or ">3 waves</i>" in page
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


def test_the_first_final_job_starts_when_everything_before_it_is_made():
    from types import SimpleNamespace as N
    from app.services.build_page import final_start
    job = lambda t, at: {"type_id": t, "start": at}
    plan = N(builders=[N(jobs=[job(1, 0.0), job(9, 7200.0)]), N(jobs=[job(9, 3600.0), job(8, 9000.0)])])
    assert final_start(plan, {9}) == 3600.0 and final_start(plan, {8, 9}) == 3600.0
    assert final_start(plan, {5}) is None and final_start(None, {9}) is None


def test_the_sell_card_carries_the_profit_and_no_box_repeats_it(client, seeded, monkeypatch):  # noqa: F811
    from tests.test_manufacturing import HULL
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3.3b"})
    page = client.get("/industry/build/plan").text.replace("&#34;", '"')
    card = page.split('class="bw-cell is-sell"')[1].split("</div>")[0]
    assert "pn-kpis" not in page and "k-l" not in page.split('class="bw-track')[1].split("</nav>")[0]
    assert '["All costs", ' in card and "over cost" in card and re.search(r'bw-step-s (pos|neg)">[^<]+ · -?[\d.]+%</i>', card)
    assert "<span>Sells for</span>" in card and "<span>Costs</span>" in card
    buy = page.split('class="bw-cell is-buy"')[1].split("</div>")[0]
    assert all(f'["{x}", ' in buy for x in ("Materials", "From stock", "Job fees", "Cash needed")) and "<span>To pay</span>" in buy


def test_start_final_is_on_the_page_once_someone_can_build_it(client, seeded, monkeypatch):  # noqa: F811
    from app.models import Character
    from app.services import mfg
    from tests.test_db_locking import CHARS
    from tests.test_manufacturing import _skills
    _naglfar_x2(client, seeded, monkeypatch)
    for cid in CHARS:
        seeded.get(Character, cid).track_slots = True
        _skills(seeded, cid, {"Industry": 5, "Advanced Industry": 5, "Mass Production": 4, "Reactions": 5, "Capital Ship Construction": 3})
    seeded.commit()
    mfg.clear_caches()
    page = client.get("/industry/build/plan").text.replace("&#34;", '"')
    box = page.split('data-tip-at="')[1].split("</div>")[0]
    at = dict(json.loads(box.split(']]"')[0] + "]]"))
    assert re.search(r"<span>Start final</span><em>\d+[dhm]", box) and at["Start final"] < at["All done"]


def test_a_characters_implants_are_named_not_printed_as_data(client, seeded, monkeypatch):  # noqa: F811
    from app.models import Character
    from app.services import mfg, mfg_slots
    from tests.test_db_locking import CHARS
    from tests.test_manufacturing import _skills
    monkeypatch.setattr(mfg_slots.Builder, "relevant_implants", lambda self: [{"name": "Zainou 'Beancounter' Industry BX-804", "pct": 4, "activity": "manufacturing"}])
    _naglfar_x2(client, seeded, monkeypatch)
    for cid in CHARS:
        seeded.get(Character, cid).track_slots = True
        _skills(seeded, cid, {"Industry": 5, "Advanced Industry": 5, "Mass Production": 4, "Reactions": 5, "Capital Ship Construction": 3})
    seeded.commit()
    mfg.clear_caches()
    import html
    page = client.get("/industry/build/build").text
    tips = [json.loads(html.unescape(x)) for q, x in re.findall(r"data-tip-rows=(['\"])(.*?)\1", page)]
    mine = [r for rows in tips for r in rows if r[0] == "Implant"]
    assert mine and mine[0] == ["Implant", "Zainou 'Beancounter' Industry BX-804", "4% faster"]
    for rows in tips:                                           # no hover on the page prints a piece of data as it is stored
        assert not any(re.search(r"\{'|\['|<[a-z_.]+ object|None", str(c)) for r in rows for c in r if isinstance(c, str)), rows


def test_each_cards_gauge_is_drawn_from_the_builds_own_figures(client, seeded, monkeypatch):  # noqa: F811
    from tests.test_manufacturing import HULL
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/build/plan").text
    gauge = lambda p, k: [(c, float(n)) for c, n in re.findall(r'<i class="([\w-]+)" style="flex-grow:([\d.]+)">', p.split(f'bw-cell is-{k}"')[1].split("</div>")[0])]
    assert gauge(page, "plan") == [("g-none", 3.0)] and [c for c, _n in gauge(page, "buy")] == ["g-left"]      # nothing made, nothing owned
    assert gauge(page, "build") == [("wv-1", 1.0), ("wv-2", 1.0), ("wv-3", 1.0)] and gauge(page, "sell") == []     # no sale price yet: no split
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3.3b"})
    assert [c for c, _n in gauge(client.get("/industry/build/plan").text, "sell")] == ["g-cost", "g-own"]
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "1m"})
    assert [c for c, _n in gauge(client.get("/industry/build/plan").text, "sell")] == ["g-cost", "g-loss"]


def test_the_number_font_is_served_by_the_app_and_nothing_names_the_old_one():
    fonts = APP / "static/fonts"
    assert all((fonts / f"exo2-latin-{w}-normal.woff2").stat().st_size > 5000 for w in (400, 700)) and (fonts / "Exo2-OFL.txt").exists()
    for f in [*(APP / "static").rglob("*.css"), *(APP / "templates").rglob("*.html")]:
        text = f.read_text()
        assert "jetbrains" not in text.lower(), f
        assert "Exo 2\", monospace" not in text, f


def test_the_build_gauge_fills_as_jobs_run_and_finish(client, seeded, monkeypatch):  # noqa: F811
    """A part half in the hangar: half its wave is done. The other half in a job: that half is
    running, with the job's own times for the page to move it by."""
    from datetime import timedelta

    from pytest import approx

    from app.db import utcnow
    from app.models import Asset, AssetWatch, IndustryJob
    from app.services import build_page, mfg
    from tests.test_manufacturing import PART, _pin_sites
    csrf, site = _naglfar_x2(client, seeded, monkeypatch), 1_035_000_000_031
    _pin_sites(seeded, mfg_id=site)
    seeded.add(AssetWatch(kind="site", target_id=site, label="Build"))
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched", "use_jobs": "1"})

    def bars():
        seeded.expire_all()
        data = mfg.project_data(mfg.draft(seeded))
        res = mfg.compute(seeded, data)
        order = [{"n": n, "rows": items} for n, items in enumerate(build_page._build_order(res), 1)]
        need = sum(st.runs for st in res.before.steps if st.type_id == PART)
        return [(w["done"], w["run"], w["left"], w["n"], w["spans"]) for w in build_page.wave_bars(seeded, res, data, mfg.recipes(seeded), order)], need
    b, need = bars()
    assert b == [(0, 0, 1, 1, []), (0, 0, 1, 2, []), (0, 0, 1, 3, [])] and need % 2 == 0
    seeded.add(Asset(item_id=99, owner_type="character", owner_id=1, type_id=PART, quantity=need // 2, location_id=site,
                     location_flag="Hangar", is_singleton=False, site_id=site))
    seeded.commit()
    b, _n = bars()
    assert b[1][:3] == approx((.5, 0, .5)) and b[0][0] == 0              # one reaction run either way
    now = utcnow()
    seeded.add(IndustryJob(job_id=5, owner_type="character", owner_id=1, installer_id=1, activity_id=1, blueprint_id=1, blueprint_type_id=9002,
                           product_type_id=PART, runs=need // 2, status="active", start_date=now - timedelta(hours=1), end_date=now + timedelta(hours=3)))
    seeded.commit()
    b, _n = bars()
    assert b[1][:3] == approx((.5, .5, 0)) and b[0][:3] == approx((1, 0, 0)) and b[2][:4] == (0, 0, 1, 1)
    (start, end), = b[1][4]
    assert end - start == 4 * 3600
    for step in ("sell", "plan"):                                        # on every step, the short ones too
        page = client.get(f"/industry/build/{step}").text
        assert 'class="g-run"' in page and "data-job-bar=" in page.split('bw-cell is-build"')[1].split("</div>")[0], step


def test_a_started_builds_own_ship_in_a_job_fills_the_last_wave(client, seeded, monkeypatch):  # noqa: F811
    """One of two hulls is in its job: its parts are all done, and half the last wave is running."""
    from datetime import timedelta

    from pytest import approx

    from app.db import utcnow
    from app.models import Asset, AssetWatch, IndustryJob
    from app.services import build_page, mfg, planner
    from tests.test_manufacturing import HULL, PART, _pin_sites
    csrf, site, now = _naglfar_x2(client, seeded, monkeypatch), 1_035_000_000_031, utcnow()
    _pin_sites(seeded, mfg_id=site)
    seeded.add(AssetWatch(kind="site", target_id=site, label="Build"))
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched", "use_jobs": "1"})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Two hulls"})
    seeded.add(Asset(item_id=99, owner_type="character", owner_id=1, type_id=PART, quantity=10, location_id=site,
                     location_flag="Hangar", is_singleton=False, site_id=site))
    seeded.add(IndustryJob(job_id=6, owner_type="character", owner_id=1, installer_id=1, activity_id=1, blueprint_id=6, blueprint_type_id=9002,
                           product_type_id=HULL, runs=1, status="active", start_date=now + timedelta(minutes=1), end_date=now + timedelta(hours=6)))
    seeded.commit()
    planner.observe(seeded)
    seeded.commit()
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    data.update(planner.holds(seeded, data))
    res = mfg.compute(seeded, data)
    b = build_page.wave_bars(seeded, res, data, mfg.recipes(seeded), [{"n": n, "rows": r} for n, r in enumerate(build_page._build_order(res), 1)])
    assert [(w["done"], w["run"], w["left"]) for w in b] == [approx((1, 0, 0)), approx((1, 0, 0)), approx((0, .5, .5))]
    assert len(b[2]["spans"]) == 1 and not b[0]["spans"]
