"""The route study: every Fountain route through the real quote engine at each load class,
beside the competitor model, with the top and bottom tenth to ask the competitor about."""
from app.services.hauling_v2 import pricing, route_study
from tests.test_assets import client  # noqa: F401 (fixture: signed in, csrf "t")
from tests.test_hauling_v2_center import center  # noqa: F401 (fixture)


def test_every_route_and_class_is_quoted_by_the_engine(center):  # noqa: F811
    db, _ = center
    res = route_study.compute(db)
    rows = res["rows"]
    s = pricing.load_settings(db)
    names = {"AC2E-3", "A", "B", "C-N4OD", "D", "E", "H"}
    assert {r[0] for r in rows} <= names and res["systems"] == 7
    assert {r[route_study.I["cls"]] for r in rows} == {1, 2, 3, 4}
    assert {r[route_study.I["m3"]] for r in rows} == {*s.load_limits[:3], s.courier_max_m3}   # full holds, capped at the courier limit
    for r in rows:                                           # every price clears fuel plus the minimum profit
        assert r[route_study.I["price"]] >= r[route_study.I["fuel"]] + s.min_profit - 1
    one = next(r for r in rows if r[0] == "A" and r[1] == "C-N4OD" and r[3] == 4)
    q, _plan = __import__("app.services.hauling_v2.quoting", fromlist=["courier"]).courier(db, "A", "C-N4OD", s.courier_max_m3)
    assert one[route_study.I["fuel"]] == round(_plan.isk)                   # the same trip /freight would plan


def test_the_summary_finds_the_spread_and_the_outliers_and_the_page_shows_them(client, center):  # noqa: F811
    db, _ = center
    from app.services import jump
    jump._set_json(db, route_study.RESULT_KEY, route_study.compute(db))
    db.commit()
    sm = route_study.summary(route_study.result(db))
    assert sm["cls"] == 4 and sm["n"] > 10 and sm["p10"] <= sm["median"] <= sm["p90"]
    k = max(1, round(sm["n"] * route_study.TOP))
    assert len(sm["high"]) == len(sm["low"]) == k and sm["high"][0]["isk_m3"] >= sm["low"][0]["isk_m3"]
    assert sum(n for _b, n in sm["buckets"]) == sm["n"] and sm["losing"] == 0
    page = client.get("/hauling-v2/study").text
    assert "Highest 10%" in page and "Lowest 10%" in page and "Class 4" in page and "Add their quote" in page
    assert 'href="/hauling-v2/study"' in client.get("/hauling-v2/setup").text          # Route study is a part of Setup
    csv = client.get("/hauling-v2/study.csv").text.splitlines()
    assert csv[0].startswith("pickup,drop,ly,load class") and len(csv) == len(route_study.result(db)["rows"]) + 1
    form = client.get("/hauling-v2/setup?frm=A&to=C-N4OD&m3=330000").text
    assert 'name="frm" list="hv-systems" autocomplete="off" required value="A"' in form


def test_before_any_run_the_page_says_what_it_does(client, center):  # noqa: F811
    page = client.get("/hauling-v2/study").text
    assert "Run the study" in page and "It takes a few minutes" in page



def test_the_csv_carries_each_real_quote_with_its_load(center):  # noqa: F811
    db, _ = center
    from app.services.hauling_v2 import competitors
    competitors.add(db, "C-N4OD", "A", 40_000_000, m3=250_000, note="flat-rate guy")
    db.commit()
    res = route_study.compute(db)
    lines = route_study.csv_text(res).splitlines()
    assert lines[0].endswith("real competitor quote,real quote m3,real quote isk/m3,real quote asked as,real quote date,real quote note")
    a = [ln for ln in lines if ln.startswith("A,C-N4OD,")]
    assert len(a) == 4 and all(",40000000,250000,160.0,C-N4OD → A," in ln and ln.endswith(",flat-rate guy") for ln in a)
    old = {"rows": [r[:11] for r in res["rows"]]}                              # a study run before this change
    assert len(route_study.csv_text(old).splitlines()) == len(lines)


def test_amounts_read_dotted_thousands_as_pasted_from_discord():
    from app.utils import parse_amount
    assert parse_amount("54.400.000") == 54_400_000 and parse_amount("1.500.000.000 ISK") == 1_500_000_000
    assert parse_amount("54.4m") == 54_400_000 and parse_amount("54,400,000") == 54_400_000
    assert parse_amount("54.4") == 54.4 and parse_amount("54.400") == 54.4                     # one dot stays a decimal
    assert parse_amount("54.40.000") is None                                                   # not a number at all
