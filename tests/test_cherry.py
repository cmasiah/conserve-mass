"""Cherry Orchard: pasted containers, hull and part counts, search, alerts."""
import re

from tests.test_blueprints_esi import fake  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)

import pytest
from sqlalchemy import select

from app.models import CherryBox, CherryItem, SdeGroup, SdeProduct, SdeType

BP_NAGLFAR, BP_PHOENIX = 22457, 19725
NAGLFAR, PHOENIX = 19722, 19724
FTL, TRIG = 21027, 21028


@pytest.fixture()
def sde(db):
    db.add(SdeGroup(group_id=485, name="Dreadnought", category_id=6))
    db.add(SdeGroup(group_id=547, name="Carrier", category_id=6))
    for tid, name, grp in ((NAGLFAR, "Naglfar", 485), (PHOENIX, "Phoenix", 547),
                           (BP_NAGLFAR, "Naglfar Blueprint", 1), (BP_PHOENIX, "Phoenix Blueprint", 1),
                           (FTL, "Ladar-FTL Interlink Communicator", 2), (TRIG, "R-O Trigger Neurolink Conduit", 2)):
        db.add(SdeType(type_id=tid, name=name, group_id=grp, category_id=17, volume=1.0, published=True))
    db.add(SdeProduct(blueprint_type_id=BP_NAGLFAR, activity="manufacturing", type_id=NAGLFAR, quantity=1))
    db.add(SdeProduct(blueprint_type_id=BP_PHOENIX, activity="manufacturing", type_id=PHOENIX, quantity=1))
    db.commit()


@pytest.fixture()
def client(db):
    from fastapi.testclient import TestClient
    from starlette.requests import Request

    from app.main import app

    async def fake_login(request: Request):
        request.session["user"] = {"character_id": 1, "name": "Boss"}
        return {"ok": True}
    app.add_api_route("/__test/login", fake_login)
    c = TestClient(app)
    c.get("/__test/login")
    try:
        yield c
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/__test/login"]


def _fill(db, name, text):
    from app.services import cherry
    box = cherry.box_named(db, name)
    out = cherry.fill_box(db, box, text)
    db.commit()
    return out


def test_mass_names_then_contents_replace_and_unknown_pastes_change_nothing(db, sde):
    from app.services import cherry
    made, dup = cherry.add_boxes(db, "Box A\nBox B\tx\nbox a\n\n")
    db.commit()
    assert (made, dup) == (2, 1)
    kinds, units, bad = _fill(db, "Box A", "Naglfar Blueprint\t1\nNaglfar Blueprint\t1\nR-O Trigger Neurolink Conduit\t300\nNope\t3")
    assert (kinds, units, bad) == (2, 302, ["Nope"])
    assert _fill(db, "Box A", "Nothing Real\t4")[0] == 0          # a bad paste leaves the box alone
    assert sum(i.quantity for i in db.scalars(select(CherryItem))) == 302
    _fill(db, "box a", "R-O Trigger Neurolink Conduit\t10")       # same name replaces
    assert [(b["name"], b["units"]) for b in cherry.boxes(db)] == [("Box A", 10), ("Box B", 0)]


def test_names_resolve_from_the_sde_and_copies_vs_originals(db, sde):
    from app.services import cherry
    _fill(db, "Vault", "Phoenix Blueprint (Copy)\t1\nPhoenix Blueprint (Original)\t1\nLadar-FTL Interlink Communicator\t7")
    kinds = {(i.type_id, i.kind): i.quantity for i in db.scalars(select(CherryItem))}
    assert kinds == {(BP_PHOENIX, "bpc"): 1, (BP_PHOENIX, "bpo"): 1, (FTL, "item"): 7}
    assert {p["name"] for p in cherry.parts(db)} == {"Ladar-FTL Interlink Communicator"}   # no "Type 123"


def test_hulls_by_class_low_and_out_and_where_is_it(db, sde):
    from app.services import cherry
    _fill(db, "Box 1", "Naglfar Blueprint\t1\nNaglfar Blueprint\t1\nNaglfar Blueprint\t1\nPhoenix Blueprint\t1")
    _fill(db, "Box 2", "Naglfar Blueprint\t1")
    g = {x["label"]: x for x in cherry.hull_groups(db)}
    dread, carrier = g["Dreadnoughts"]["hulls"][0], g["Carriers"]["hulls"][0]
    assert dread["name"] == "Naglfar" and dread["count"] == 4 and dread["state"] == "ok"
    assert dread["boxes"][0] == ("Box 1", 3)
    assert carrier["count"] == 1 and carrier["state"] == "low"           # one left: alert
    assert [p["name"] for p in cherry.low_parts(db)] == ["Phoenix hull copies"]
    assert [(f["box"], f["qty"]) for f in cherry.find(db, "naglfar")] == [("Box 1", 3), ("Box 2", 1)]
    _fill(db, "Box 1", "Naglfar Blueprint\t1")                              # Phoenix leaves: it shows as out
    out = {h["name"]: h["state"] for x in cherry.hull_groups(db) for h in x["hulls"]}
    assert out["Phoenix"] == "out"


def test_colour_numbers_alert_switches_and_category_editing(db, sde):
    from starlette.datastructures import FormData as MultiDict
    from app.services import cherry
    _fill(db, "Parts", "Ladar-FTL Interlink Communicator\t35\nR-O Trigger Neurolink Conduit\t5\nNaglfar Blueprint\t1")
    bands = {p["name"]: p["band"] for g in cherry.part_groups(db) for p in g["rows"]}
    assert bands == {"Ladar-FTL Interlink Communicator": 1, "R-O Trigger Neurolink Conduit": 3}   # ≤40 yellow, ≤10 red
    assert cherry.band(15, [40, 20, 10]) == 2 and cherry.band(41, [40, 20, 10]) == 0
    assert {h["name"]: h["band"] for x in cherry.hull_groups(db) for h in x["hulls"]}["Naglfar"] == 3   # hulls: 1 copy is at the red number
    assert [p["name"] for p in cherry.critical(db)] == ["R-O Trigger Neurolink Conduit", "Naglfar hull copies"]
    assert [p["name"] for p in cherry.low_parts(db)] == ["Naglfar hull copies"]       # parts don't alert until switched on
    cherry.save_alerts(db, MultiDict([("alert_parts", "1"), ("alert_hulls", "1")]))
    form = MultiDict([("th_parts_y", "100"), ("th_parts_o", "50"), ("th_parts_r", "40"),
                      ("th_hulls_y", "5"), ("th_hulls_o", "10"), ("th_hulls_r", "15")])
    cherry.save_settings(db, form)
    db.commit()
    assert cherry.thresholds(db) == {"parts": [100, 50, 40], "hulls": [15, 10, 5]}    # sorted so yellow ≥ orange ≥ red
    assert len(cherry.low_parts(db)) == 3
    # silence a category, then one item; saving the settings drawer leaves the alert choices alone
    assert cherry.toggle_mute_cat(db, "hull:Dreadnoughts") is True
    assert [p["name"] for p in cherry.low_parts(db)] == ["Ladar-FTL Interlink Communicator", "R-O Trigger Neurolink Conduit"] or len(cherry.low_parts(db)) == 2
    cherry.save_alerts(db, MultiDict([("alert_parts", "1"), ("alert_hulls", "1"), ("mute_item", str(TRIG))]))
    assert all(p["type_id"] != TRIG for p in cherry.low_parts(db))
    nag = next(h for g in cherry.hull_groups(db) for h in g["hulls"] if h["name"] == "Naglfar")
    assert nag["band"] == 0 and nag["state"] == "ok" and nag["muted"]            # silenced: plain, no flag, no colour
    assert "Naglfar" not in cherry.report(db)
    cherry.toggle_mute_cat(db, "hull:Dreadnoughts")
    db.commit()
    cherry.save_settings(db, MultiDict([("th_parts_y", "100")]))
    assert cherry.alert_flags(db) == {"hulls": True, "parts": True} and cherry.muted(db)["skip"] == {TRIG}
    cherry.save_alerts(db, MultiDict([("alert_parts", "1"), ("alert_hulls", "1")]))
    # rename, add and fill a category by pasted names; the old name's assignments carry over
    form = MultiDict([("cat_old", "FTLs"), ("cat_name", "Comms"), ("cat_words", "FTL"), ("cat_items", ""),
                      ("cat_old", ""), ("cat_name", "Specials"), ("cat_words", ""), ("cat_items", "R-O Trigger Neurolink Conduit\nNot Real")])
    cherry.save_settings(db, form)
    db.commit()
    by = {g["label"]: [p["name"] for p in g["rows"]] for g in cherry.part_groups(db)}
    assert by == {"Comms": ["Ladar-FTL Interlink Communicator"], "Specials": ["R-O Trigger Neurolink Conduit"]}
    assert cherry.category_items(db) == {"Specials": ["R-O Trigger Neurolink Conduit"]}


def test_core_temps_life_autos_and_advanced_flags(db, sde):
    from app.services import cherry
    assert "Core Temps, Life & Autos" in cherry.cats(db)
    db.add(SdeGroup(group_id=30, name="Titan", category_id=6))
    db.add(SdeType(type_id=60001, name="Avatar", group_id=30, category_id=6, volume=1.0, published=True, meta_group_id=1))
    db.add(SdeType(type_id=60002, name="Chimera Variant", group_id=547, category_id=6, volume=1.0, published=True, meta_group_id=4))
    for t in (60001, 60002):
        db.add(SdeProduct(blueprint_type_id=t + 1000, activity="manufacturing", type_id=t, quantity=1))
    db.commit()
    adv = {h["name"]: h["advanced"] for g in cherry.hull_groups(db) for h in g["hulls"]}
    assert adv["Avatar"] and adv["Chimera Variant"] and not adv["Phoenix"]


def test_pages_render_and_forms_work(db, client, sde):
    page = client.get("/cherry").text
    assert 'aria-label="Find an item"' in page and "Blueprint Dispensary" in page
    page = client.get("/cherry?tab=containers").text
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = client.post("/cherry/boxes", data={"csrf": token, "names": "Box A\nBox B"}, follow_redirects=False)
    assert r.status_code == 303
    r = client.post("/cherry/fill", data={"csrf": token, "name": "Box A", "text": "Naglfar Blueprint\t2\nR-O Trigger Neurolink Conduit\t5"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert db.scalar(select(CherryBox).where(CherryBox.name == "Box A")) is not None
    page = client.get("/cherry").text
    assert "Naglfar" in page and "Trigger" in page and "? Type" not in page
    assert 'class="ch-flag cm-tag lv-3"><i class="cm-sq" aria-hidden="true"></i>Low' in page
    assert "Use this character" in client.get("/cherry?tab=containers").text and "Use this character" not in page
    searched = client.get("/cherry?q=naglfar").text
    assert "Box A" in searched and 'class="loc"' in searched and 'class="sortable ore-t" data-sort-key="cherry-find"' not in searched
    assert "Naglfar Blueprint\t2" in client.get("/cherry/export.txt").text
    assert client.get("/cherry?tab=parts").status_code == 200           # old bookmark


def test_export_is_a_pop_up_with_needed_all_or_by_container_to_copy_or_download(db, client, sde):
    """Export no longer leaves the page: the button opens a pop-up with three choices. Needed
    is everything flagged (out, low, warn, attention) with how many more clear the flag; All is
    every blueprint and part; By container is the old paste-back backup. Each comes as rows
    for the pop-up with text to copy, and as a .txt or .csv download."""
    import csv
    import io
    page = client.get("/cherry?tab=containers").text
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    client.post("/cherry/boxes", data={"csrf": token, "names": "Box A\n=Odd Box"})
    client.post("/cherry/fill", data={"csrf": token, "name": "Box A", "text":
                                      "Naglfar Blueprint\t2\nR-O Trigger Neurolink Conduit\t5\nLadar-FTL Interlink Communicator\t100"})
    client.post("/cherry/fill", data={"csrf": token, "name": "=Odd Box", "text": "Ladar-FTL Interlink Communicator\t20"})
    page = client.get("/cherry").text
    assert 'id="exp-open">Export</button>' in page and 'href="/cherry/export.txt"' not in page          # a button, not a link away
    dlg = page.split('<dialog id="exp-dlg"')[1].split("</dialog>")[0]
    assert 'data-base="/cherry"' in dlg and [m for m in re.findall(r'data-exp="(\w+)"', dlg)] == ["needed", "all", "backup"]
    assert "data-exp-copy" in dlg and 'data-exp-dl="txt" download' in dlg and 'data-exp-dl="csv" download' in dlg
    assert "data-exp-out hidden" in dlg                                                                 # nothing shown until a choice is made
    assert "/static/cherry-export.js" in page

    need = client.get("/cherry/export/needed.json").json()
    rows = {r["name"]: r for r in need["rows"]}
    assert [c["label"] for c in need["cols"]] == ["Item", "Have", "Refill", "Level", "Category"]
    # hulls colour at 3 / 2 / 1 and parts at 40 / 20 / 10: refill is what gets back over the first number
    assert (rows["Naglfar Blueprint"]["have"], rows["Naglfar Blueprint"]["level"], rows["Naglfar Blueprint"]["refill"]) == (2, "Warn", 2)
    trig = rows["R-O Trigger Neurolink Conduit"]
    assert (trig["have"], trig["level"], trig["refill"]) == (5, "Low", 36)
    assert rows["Phoenix Blueprint"]["level"] == "Out" and rows["Phoenix Blueprint"]["refill"] == 4      # never held counts as out, as on the report
    assert "Ladar-FTL Interlink Communicator" not in rows                                              # 120 of them: fine
    assert [r["level"] for r in need["rows"]] == sorted((r["level"] for r in need["rows"]), key=["Out", "Low", "Warn", "Attention"].index)
    assert need["count"] == len(need["rows"]) and need["text"].splitlines()[0] == "Item\tHave\tRefill\tLevel\tCategory"
    assert f"R-O Trigger Neurolink Conduit\t5\t36\tLow\t{trig['category']}" in need["text"].splitlines()

    everything = client.get("/cherry/export/all.json").json()
    allrows = {r["name"]: r for r in everything["rows"]}
    assert set(rows) < set(allrows) and allrows["Ladar-FTL Interlink Communicator"]["have"] == 120
    assert allrows["Ladar-FTL Interlink Communicator"]["level"] == "OK" and allrows["Ladar-FTL Interlink Communicator"]["refill"] == 0

    # The files: sent as downloads (the page stays put), named for what and when.
    txt = client.get("/cherry/export/needed.txt")
    assert txt.text == need["text"] and txt.headers["content-type"].startswith("text/plain")
    assert re.fullmatch(r'attachment; filename="cherry-orchard-needed-\d{4}-\d\d-\d\d\.txt"', txt.headers["content-disposition"])
    got = client.get("/cherry/export/all.csv")
    assert got.headers["content-type"].startswith("text/csv") and got.headers["content-disposition"].endswith('.csv"')
    table = list(csv.reader(io.StringIO(got.text)))
    assert table[0] == ["Item", "Have", "Refill", "Level", "Category"] and len(table) == everything["count"] + 1
    assert ["Ladar-FTL Interlink Communicator", "120", "0", "OK", allrows["Ladar-FTL Interlink Communicator"]["category"]] in table

    # By container: the same backup as before, to paste back; as a file it is one row per stack,
    # and a container named like a formula cannot run as one in a spreadsheet.
    back = client.get("/cherry/export/backup.json").json()
    assert back["text"] == client.get("/cherry/export.txt").text and "## Box A" in back["text"] and "Naglfar Blueprint\t2" in back["text"]
    assert [c["label"] for c in back["cols"]] == ["Container", "Item", "Quantity"] and back["count"] == 4
    table = list(csv.reader(io.StringIO(client.get("/cherry/export/backup.csv").text)))
    assert ["Box A", "Naglfar Blueprint", "2"] in table and ["'=Odd Box", "Ladar-FTL Interlink Communicator", "20"] in table
    assert client.get("/cherry/export/nothing.json").status_code == 404 and client.get("/cherry/export/all.xml").status_code == 404

    # Silenced items are not "needed", and say so in All.
    from app.services import cherry
    cherry.mute_item(db, TRIG)
    db.commit()
    assert "R-O Trigger Neurolink Conduit" not in {r["name"] for r in client.get("/cherry/export/needed.json").json()["rows"]}
    quiet = next(r for r in client.get("/cherry/export/all.json").json()["rows"] if r["name"] == "R-O Trigger Neurolink Conduit")
    assert quiet["level"] == "Muted" and quiet["refill"] == 0
    js = open("app/web/static/cherry-export.js").read()
    assert "showModal" in js and "cmassCopy" in js and "location" not in js                             # a pop-up; it never navigates


def test_own_categories_beat_the_component_group_and_t2_products_get_their_own(db):
    from app.services import cherry
    cm = cherry.cats(db)
    cc = lambda n, g: cherry.category_of(n, 1, g, None, cm, {})
    assert cc("Ladar-FTL Interlink Communicator", "Advanced Capital Construction Components") == "FTLs"
    assert cc("Neurolink Protection Cell", "Capital Construction Components") == cherry.NEURO
    assert cc("Capital Thermonuclear Trigger Unit", "Advanced Capital Construction Components") == cherry.T2_PROD
    assert cc("Capital Core Temperature Regulator", "Advanced Capital Construction Components") == "Core Temps, Life & Autos"
    assert cc("Capital Armor Plates", "Advanced Capital Construction Components") == cherry.T2_PROD
    assert cc("Capital Jump Drive", "Capital Construction Components") == cherry.COMPONENTS


def test_pasting_names_without_blueprint_still_files_the_copies(db, sde):
    from starlette.datastructures import FormData as MultiDict
    from app.services import cherry
    db.add(SdeType(type_id=21099, name="Ladar-FTL Interlink Communicator Blueprint", group_id=3, category_id=9, volume=.01, published=True))
    db.commit()
    _fill(db, "Box", "Ladar-FTL Interlink Communicator Blueprint\t3")
    cherry.save_settings(db, MultiDict([("cat_old", ""), ("cat_name", "Mine"), ("cat_words", ""), ("cat_items", "Ladar-FTL Interlink Communicator")]))
    db.commit()
    assert {g["label"] for g in cherry.part_groups(db)} == {"Mine"}


def test_report_lists_outages_critical_warning_and_heads_up(db, sde):
    from app.services import cherry
    _fill(db, "Box", "Ladar-FTL Interlink Communicator\t35\nR-O Trigger Neurolink Conduit\t5\nNaglfar Blueprint\t1")
    text = cherry.report(db)
    head = text.split("\n")
    assert head[0].startswith("## Cherry Orchard stock report") and head[1].startswith("### ") and " out · " in head[1] and " attention" in head[1]
    assert "### 🔴 OUT (" in text and "### 🟠 LOW — parts ≤" in text and "### 🔵 ATTENTION — parts ≤" in text and "\n\n" not in text
    assert set(head[2]) == {"─"} and head[3].startswith("### 🔴 OUT")        # a rule between the headline and the levels
    assert "WARN" not in text and "0 warn" in head[1]             # a level with nothing in it is left out
    for old in ("OUTAGE", "CRITICAL", "WARNING", "HEADS UP", "🩷", "⚫", "Capital components", " hull\n", " hull (", "none left", "Dreadnoughts", "Force Auxiliaries", "MARKED"):
        assert old not in text, old
    out = text.split("🟠")[0]
    assert "__**Carriers:**__\n* Phoenix\n" in out and "__**Dreads:**__\n* Naglfar (1)\n" in text   # a hull never held is out; one item per bullet
    assert "* Naglfar (1)\n" in text and "* R-O Trigger Neurolink Conduit (5)\n" in text and "* Ladar-FTL Interlink Communicator (35)\n" in text
    assert "None" not in text


def test_the_report_is_built_from_the_levels_switched_on_with_muted_items_on_request(db, sde, client):
    """The report pop-up builds its text from pieces: any level can be left out, muted items can
    be added (tagged), and the counts line follows what is in."""
    from app.services import cherry
    _fill(db, "Box", "Ladar-FTL Interlink Communicator\t35\nR-O Trigger Neurolink Conduit\t5\nNaglfar Blueprint\t1")
    trigger = next(p for p in cherry.parts(db) if p["name"].startswith("R-O Trigger"))
    full = cherry.report(db)
    only = cherry.report(db, levels={"out", "head"})
    assert "🟠 LOW" in full and "🟠 LOW" not in only and "🔵 ATTENTION" in only
    assert only.split("\n")[1] == "### 1 out · 1 attention"                    # the headline counts only what is in
    cherry.mute_item(db, trigger["type_id"])
    db.commit()
    quiet, loud = cherry.report(db), cherry.report(db, muted=True)
    assert "R-O Trigger" not in quiet and "* R-O Trigger Neurolink Conduit (5) (muted)" in loud
    assert quiet.split("\n")[1].startswith("### 1 out · 1 low") and loud.split("\n")[1].startswith("### 1 out · 2 low")
    # the pieces the page builds from: each level both ways, and the page puts them together the same
    parts = client.get("/cherry/report.json").json()
    low = next(lv for lv in parts["levels"] if lv["key"] == "crit")
    assert [lv["label"] for lv in parts["levels"]] == ["OUT", "LOW", "WARN", "ATTENTION"]
    assert (low["n"], low["n_muted"]) == (1, 1) and "(muted)" in low["text_muted"] and "(muted)" not in low["text"]
    assert parts["marked"] == {"n": 0, "text": ""}
    body = "\n".join([parts["title"], "### " + " · ".join(f"{lv['n']} {lv['word']}" for lv in parts["levels"]), parts["rule"]]
                     + [lv["text"] for lv in parts["levels"] if lv["text"]]) + "\n"
    assert body.split("\n")[1:] == quiet.split("\n")[1:]
    page = client.get("/cherry").text
    assert 'id="rep-pick"' in page and "report.json" in page and 'id="rep-marked"' not in page


def test_part_copies_come_off_stock_and_a_bpc_note_forces_copies(db, sde):
    from datetime import datetime, timedelta, timezone
    from app.models import CherryContract, CherryContractItem
    from app.services import cherry, cherry_contracts as cc
    db.add(SdeType(type_id=21099, name="Capital Armor Plates Blueprint", group_id=3, category_id=9, volume=.01, published=True))
    db.commit()
    _fill(db, "Box", "Capital Armor Plates Blueprint\t10")
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    db.add(CherryContract(contract_id=50, status="outstanding", date_issued=later, title="",
                          items=[CherryContractItem(type_id=21099, quantity=3, kind="bpc")]))
    db.add(CherryContract(contract_id=51, status="finished", date_issued=later, title=" BPC ",
                          items=[CherryContractItem(type_id=21099, quantity=2, kind="item")]))      # ESI didn't flag it
    db.add(CherryContract(contract_id=52, status="finished", date_issued=later, title="",
                          items=[CherryContractItem(type_id=21099, quantity=4, kind="item")]))      # no flag, no note: a copy all the same
    db.commit()
    # ESI never flags the copies in a contract, so a blueprint with no flag counts as a copy too
    assert {p["name"]: p["have"] for p in cherry.parts(db)}["Capital Armor Plates Blueprint"] == 1      # 10 - 3 - 2 - 4
    assert sorted(c["id"] for c in cc.contracts(db)) == [50, 51, 52]


def test_undoing_a_deduction_returns_the_copies_and_can_be_redone(db, sde):
    from datetime import datetime, timedelta, timezone
    from app.models import CherryContract, CherryContractItem
    from app.services import cherry, cherry_contracts as cc
    _fill(db, "Box", "Naglfar Blueprint\t5")
    db.add(CherryContract(contract_id=60, status="finished", date_issued=datetime.now(timezone.utc) + timedelta(hours=1), title="",
                          items=[CherryContractItem(type_id=BP_NAGLFAR, quantity=2, kind="bpc")]))
    db.commit()
    count = lambda: {x["label"]: x for x in cherry.hull_groups(db)}["Dreadnoughts"]["hulls"][0]["count"]
    assert count() == 3
    cc.record_history(db)
    db.commit()
    assert len(cc.history(db)) == 1
    cc.undo(db, 60)
    db.commit()
    assert count() == 5 and cc.history(db) == []
    assert [c["status"] for c in cc.contracts(db)] == ["undone"] and cc.detail(db, 60)["undone"]
    cc.redo(db, 60)
    cc.record_history(db)
    db.commit()
    assert count() == 3 and len(cc.history(db)) == 1


def test_contract_item_kind_uses_copy_flag_or_raw_quantity():
    from app.services import cherry_contracts as cc
    assert cc._kind({"is_blueprint_copy": True}) == "bpc" and cc._kind({"raw_quantity": -2}) == "bpc"
    assert cc._kind({"is_blueprint_copy": False}) == "bpo" and cc._kind({"raw_quantity": -1}) == "item" and cc._kind({}) == "item"


def test_attention_list_and_silencing_one_item(db, sde):
    from app.services import cherry
    _fill(db, "Box", "Ladar-FTL Interlink Communicator\t35\nR-O Trigger Neurolink Conduit\t5\nNaglfar Blueprint\t1")
    def rows():
        hulls, groups = cherry.hull_groups(db), cherry.part_groups(db)
        return {a["name"]: a for a in cherry.attention(db, hulls, groups)}
    got = rows()
    assert got["R-O Trigger Neurolink Conduit"]["band"] == 3 and got["Ladar-FTL Interlink Communicator"]["band"] == 1
    assert got["Phoenix hull"]["have"] == 0                                        # out counts too
    cherry.mute_item(db, TRIG)
    db.commit()
    assert "R-O Trigger Neurolink Conduit" not in rows() and "R-O Trigger" not in cherry.report(db)
    assert TRIG in cherry.muted(db)["skip"]


def test_zirnitra_counts_as_advanced(db):
    from app.services import cherry
    assert "Zirnitra" in cherry.ADVANCED_NAMES


def test_missing_and_low_filters_and_missing_sorted_first(db, client, sde):
    page = client.get("/cherry?tab=containers").text
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    client.post("/cherry/boxes", data={"csrf": token, "names": "Box A"}, follow_redirects=False)
    client.post("/cherry/fill", data={"csrf": token, "name": "Box A", "text": "Naglfar Blueprint\t1\nR-O Trigger Neurolink Conduit\t5"},
                follow_redirects=False)
    page = client.get("/cherry").text
    assert 'data-pane-id="cherry-alerts"' in page and 'data-mute="hull:' in page
    assert 'data-band="0"' in page and 'data-band="3"' in page and 'data-band="2"' in page and 'data-band="1"' in page
    assert "Component copies" in page and ">Containers</span><span class=\"k-v\"" not in page
    assert re.search(r'class="ch-tile[^>]*data-tid="\d+" data-n="\d+"', page)        # tiles carry id and count for the live totals
    # Large tiles are mostly picture: hulls carry their full render, swapped in by the size switch
    assert re.search(r'<img src="/img/types/\d+/bpc\?size=64"', page) and "/render?size=256" not in page.split("bg-schem")[0]
    from pathlib import Path
    css = Path("app/web/static/css/cherry-ore.css").read_text()
    assert ".ore-hud .ch-tile.hull img { width: 100%;" not in css          # hulls show their blueprint copy at tile size
    assert 'data-filter="miss"' in page and 'data-filter="low"' in page
    assert 'data-st="miss"' in page and 'data-st="low"' in page
    from app.services import cherry as svc
    for g in svc.hull_groups(db):
        counts = [h["count"] != 0 for h in g["hulls"]]
        assert counts == sorted(counts)                     # missing hulls come first in each class


# ------------------------------------------------------------------ Aldois's contracts

ALDOIS = 2119000001


def _aldois(db):
    from tests.test_blueprints_esi import _add_char
    _add_char(db, ALDOIS, "Aldois", "esi-contracts.read_character_contracts.v1")
    db.commit()


def _contract(cid, status, issued):
    return {"contract_id": cid, "type": "item_exchange", "issuer_id": ALDOIS, "status": status,
            "date_issued": issued, "price": 5_000_000, "title": ""}


def test_only_blueprint_copy_contracts_count_with_history_and_returns(db, sde, fake, client):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from app.models import CherryBox, CherryHistory
    from app.services import cherry, cherry_contracts as cc
    _fill(db, "Box 1", "Naglfar Blueprint\t1\nNaglfar Blueprint\t1\nNaglfar Blueprint\t1\nLadar-FTL Interlink Communicator\t7")
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _aldois(db)
    bpc = lambda q=1: {"type_id": BP_NAGLFAR, "quantity": q, "is_included": True, "is_blueprint_copy": True}  # noqa: E731
    routes = {("GET", f"/characters/{ALDOIS}/contracts"): [
                  {**_contract(1, "outstanding", later), "assignee_id": 555, "availability": "personal"},
                  {**_contract(2, "finished", later), "acceptor_id": 556},
                  _contract(3, "deleted", later),
                  _contract(5, "outstanding", later),                          # a copy plus an item: ignored
                  _contract(6, "finished", later),                             # a stack of ships, not copies: ignored
                  _contract(7, "finished", (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")),   # before monitoring began
                  {**_contract(4, "outstanding", later), "type": "courier"}],
              ("GET", f"/characters/{ALDOIS}/contracts/1/items/"): [bpc()],
              ("GET", f"/characters/{ALDOIS}/contracts/2/items/"): [bpc()],
              ("GET", f"/characters/{ALDOIS}/contracts/3/items/"): [bpc()],
              ("GET", f"/characters/{ALDOIS}/contracts/6/items/"): [{"type_id": NAGLFAR, "quantity": 6, "is_included": True}],
              ("GET", f"/characters/{ALDOIS}/contracts/7/items/"): [bpc()],
              ("GET", f"/characters/{ALDOIS}/contracts/5/items/"): [bpc(), {"type_id": FTL, "quantity": 2, "is_included": True}],
              ("POST", "/universe/names"): [{"id": 555, "name": "Buyer One", "category": "character"},
                                            {"id": 556, "name": "Buyer Two", "category": "character"}]}
    fake(routes)
    assert cc.tracked(db).name == "Aldois"
    asyncio.run(cc.sync_contracts())
    db.expire_all()
    assert sorted(c["id"] for c in cc.contracts(db)) == [1, 2, 3]       # copies only; 4 is a courier, 5 has an item, 6 is ships, 7 is older
    # stale data can't sneak ships in: a row marked as copies whose type isn't a blueprint is dropped on read
    from app.models import CherryContract, CherryContractItem
    db.add(CherryContract(contract_id=99, status="finished", date_issued=datetime.now(timezone.utc) + timedelta(hours=1), relevant=True,
                          items=[CherryContractItem(type_id=NAGLFAR, quantity=6, kind="bpc")]))
    db.commit()
    assert 99 not in [c["id"] for c in cc.contracts(db)] and cc.detail(db, 99) is None
    assert {c["id"]: c["to"] for c in cc.contracts(db)}[2] == "Buyer Two"
    hull = {x["label"]: x for x in cherry.hull_groups(db)}["Dreadnoughts"]["hulls"][0]
    assert hull["count"] == 1 and hull["contracted"] == 2               # 3 − posted − accepted (deleted doesn't count)
    assert {p["name"]: p["have"] for p in cherry.parts(db)}["Ladar-FTL Interlink Communicator"] == 7   # item contract ignored
    hist = [(h["name"], h["delta"], h["before"], h["after"]) for h in reversed(cc.history(db))]
    assert hist == [("Naglfar", -1, 3, 2), ("Naglfar", -1, 2, 1)]
    d = cc.detail(db, 2)
    assert d["to"] == "Buyer Two" and d["went"] == "Accepted by" and [i[:2] for i in d["items"]] == [("Naglfar", 1)]
    assert cc.detail(db, 5) is None
    # the posted contract is cancelled: its copy comes back, logged in green
    routes[("GET", f"/characters/{ALDOIS}/contracts")][0] = {**_contract(1, "deleted", later), "assignee_id": 555}
    from app.models import SyncState
    db.execute(__import__("sqlalchemy").delete(SyncState).where(SyncState.key.like("cherry:contracts:%")))
    db.commit()
    asyncio.run(cc.sync_contracts())
    db.expire_all()
    assert any(h["delta"] == 1 and h["after"] == 2 for h in cc.history(db))
    # a container pasted again after those contracts already reflects them
    box = db.scalar(select(CherryBox))
    box.pasted_at = datetime.now(timezone.utc) + timedelta(hours=2)
    db.commit()
    assert {x["label"]: x for x in cherry.hull_groups(db)}["Dreadnoughts"]["hulls"][0]["count"] == 3
    # history is kept three months
    old = db.scalar(select(CherryHistory))
    old.at = datetime.now(timezone.utc) - timedelta(days=100)
    db.commit()
    cc.record_history(db)
    db.commit()
    assert all(h["name"] for h in cc.history(db)) and len(cc.history(db)) == 2
    page = client.get("/cherry?tab=containers").text + client.get("/cherry").text     # contracts: Containers tab; history: Overview pane
    assert "Recent history" in page and "Buyer Two" in page and "built-in method" not in page
    assert "Buyer Two" in client.get("/cherry/contracts/2").text
    # "Recent history" opens the same contracts as a table to read in bulk: order, from, to, time,
    # blueprints (with the copies each took), copies in all and status, with a search over them.
    pop = page[page.index('id="hist-dlg"'):]
    pop = pop[:pop.index("</dialog>")]
    assert 'id="hist-open"' in page and 'id="hq-q"' in pop and 'data-contract="2"' in pop
    for head in ("Order", "From", "To", "Time", "Blueprints", "Copies", "Status"):
        assert f">{head}</th>" in pop
    assert "Buyer Two" in pop and 'class="ch-req-l ch-hq-l"' in pop and "ch-h-badge" in pop
    # The drawer lists one compact line per contract; its blueprints and Undo are in the window.
    drawer = page[page.index('data-pane-id="cherry-hist"'):]
    drawer = drawer[:drawer.index("</section>")]
    assert "ch-h-ln" not in drawer and "/undo" not in drawer and "1 blueprint" in drawer
    win = client.get("/cherry/contracts/2").text
    assert 'class="ch-h-ln"' in win and "Naglfar" in win and "→" in win


def test_copies_aldois_contracts_to_the_corp_count_without_his_contracts_allowed(db, sde, fake):
    """A hand-out to your own corporation is in the corp's contract list too: its copies come off
    the stock (with a history line) even when Aldois hasn't allowed his own contracts."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    from app.models import Contract, Corporation, Customer
    from app.services import cherry, cherry_contracts as cc
    from tests.test_blueprints_esi import CORP as HOME, _add_char
    _fill(db, "Box 1", "Naglfar Blueprint\t1\nNaglfar Blueprint\t1\nNaglfar Blueprint\t1")
    _add_char(db, ALDOIS, "Aldois", "")                                      # no contracts scope
    _add_char(db, 2113999999, "Director", "esi-contracts.read_corporation_contracts.v1")
    db.merge(Corporation(corporation_id=HOME, name="Home Corp", is_home=True, sync_character_id=2113999999))
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    db.add(Customer(character_id=ALDOIS, name="Aldois"))
    db.flush()
    db.add(Contract(contract_id=700, corporation_id=HOME, issuer_id=ALDOIS, issuer_corp_id=98000777, assignee_id=HOME,
                    type="item_exchange", status="outstanding", title="", date_issued=later, volume_m3=0.04))
    db.commit()
    fake({("GET", f"/corporations/{HOME}/contracts/700/items"): [
        {"record_id": 1, "type_id": BP_NAGLFAR, "quantity": 1, "is_included": True, "raw_quantity": -2},
        {"record_id": 2, "type_id": BP_NAGLFAR, "quantity": 1, "is_included": True, "raw_quantity": -2}]})
    asyncio.run(cc.sync_contracts())
    db.expire_all()
    assert [c["id"] for c in cc.contracts(db)] == [700]
    assert {x["label"]: x for x in cherry.hull_groups(db)}["Dreadnoughts"]["hulls"][0]["count"] == 1
    assert [(h["delta"], h["before"], h["after"]) for h in reversed(cc.history(db))] == [(-1, 3, 2), (-1, 2, 1)] or \
        [(h["delta"], h["before"], h["after"]) for h in reversed(cc.history(db))] == [(-2, 3, 1)]
    assert "aren't allowed yet" in cc.status(db)


def test_copies_cooking_show_on_the_tile_with_progress_and_who(db, sde, client):
    """A copying job in the blueprint holder's corp: +N beside the count, a bar, the time left,
    and who is copying on hover. Other corps' jobs and other activities don't count."""
    from datetime import datetime, timedelta, timezone
    from app.models import Character, IndustryJob
    from app.services import cherry, cherry_contracts as cc
    _fill(db, "Box 1", "Naglfar Blueprint\t1")
    db.add(Character(character_id=ALDOIS, name="Aldois", corporation_id=98000777))
    db.add(Character(character_id=4242, name="Elsewhere", corporation_id=1))
    cc.choose(db, ALDOIS)
    now = datetime.now(timezone.utc)
    job = lambda jid, who, act=5, **kw: IndustryJob(job_id=jid, owner_type="character", owner_id=who, installer_id=who,  # noqa: E731
        activity_id=act, blueprint_type_id=BP_NAGLFAR, runs=10, status="active",
        start_date=now - timedelta(days=3), end_date=now + timedelta(days=1), **kw)
    db.add_all([job(1, ALDOIS), job(2, 4242), job(3, ALDOIS, act=1)])
    db.commit()
    ck = cherry.cooking(db)
    assert set(ck) == {BP_NAGLFAR} and ck[BP_NAGLFAR]["copies"] == 10
    assert 0.74 < ck[BP_NAGLFAR]["pct"] < 0.76 and ck[BP_NAGLFAR]["left"].endswith("left")
    assert "Aldois" in ck[BP_NAGLFAR]["tip"]
    page = client.get("/cherry").text
    assert 'class="ch-cook"' in page and ">+10</b>" in page and "<span>Aldois</span><b>+10</b>" in page


def test_corp_copy_jobs_feed_the_tiles_and_nothing_else(db, sde, client):
    """"Orchard copy jobs" on a corp reads only its copying jobs into their own table: the tile
    shows them, the Jobs data stays empty, and switching it off clears them."""
    from datetime import datetime, timedelta, timezone
    from app.models import Character, CherryCopyJob, Corporation, IndustryJob
    from app.services import cherry, cherry_contracts as cc, corps as corps_svc
    from app.services.industry import _replace_copy_jobs
    _fill(db, "Box 1", "Naglfar Blueprint\t1")
    db.add(Character(character_id=ALDOIS, name="Aldois", corporation_id=98000777))
    corp = Corporation(corporation_id=98000777, name="Cherry Defence Shipyards", is_tracked=False)
    db.add(corp)
    cc.choose(db, ALDOIS)
    db.commit()
    now = datetime.now(timezone.utc)
    iso = lambda d: (now + d).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    row = lambda jid, act, status="active": {"job_id": jid, "installer_id": 5, "activity_id": act,  # noqa: E731
        "blueprint_type_id": BP_NAGLFAR, "runs": 7, "status": status,
        "start_date": iso(timedelta(days=-1)), "end_date": iso(timedelta(days=1))}
    kept = _replace_copy_jobs(db, 98000777, [row(1, 5), row(2, 1), row(3, 5, "delivered")])
    db.commit()
    assert kept == 1 and db.query(IndustryJob).count() == 0       # Jobs views see none of it
    assert cherry.cooking(db)[BP_NAGLFAR]["copies"] == 7
    assert 'class="ch-cook"' in client.get("/cherry").text
    corps_svc.set_copy_jobs(db, corp, False)
    db.commit()
    assert db.query(CherryCopyJob).count() == 0 and not cherry.cooking(db)


def test_copy_jobs_switch_only_on_the_orchard_corp(client, seeded):
    from app.models import Corporation
    from app.services import cherry
    for cid, name in ((98805299, "Cherry Defence Shipyards"), (98000001, "Some Other Corp")):
        c = seeded.get(Corporation, cid) or Corporation(corporation_id=cid, is_tracked=False)
        c.name = name
        seeded.add(c)
    cherry._put(seeded, "orchard:corp", {"id": 98805299, "name": "Cherry Defence Shipyards"})
    seeded.commit()
    html = client.get("/characters").text
    assert 'action="/corporations/98805299/copy-jobs"' in html
    assert 'action="/corporations/98000001/copy-jobs"' not in html
    csrf = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = client.post("/corporations/98000001/copy-jobs", data={"csrf": csrf, "on": "1"}, follow_redirects=False)
    assert r.status_code == 303
    r = client.post("/corporations/98805299/copy-jobs", data={"csrf": csrf, "on": "1"}, follow_redirects=False)
    assert r.status_code == 303
    seeded.expire_all()
    assert seeded.get(Corporation, 98805299).copy_jobs and not seeded.get(Corporation, 98805299).is_tracked
    assert not seeded.get(Corporation, 98000001).copy_jobs


def test_tile_hover_is_a_card_not_a_text_dump(db, sde, client):
    """Each tile carries a Slots-style card: name, state, the numbers, where the copies sit,
    and the colour numbers; no plain-text tooltip on the tile."""
    _fill(db, "Box 1", "Naglfar Blueprint\t2")
    db.commit()
    page = client.get("/cherry").text
    tile = page[page.index('data-name="naglfar"'):]
    tile = tile[:tile.index('<span class="loc">')]
    assert 'data-tip-class="tip ch-tipc"' in page and 'class="ch-tile tip hull' in page
    assert '<div class="tip-body ch-card">' in tile and 'class="tip-head">Naglfar Blueprint' in tile
    assert "Copies available" in tile and "Stored in" in tile and "<span>Box 1</span><b>2</b>" in tile
    assert 'class="tip-legend ch-legend"' in tile
    assert not re.search(r'class="ch-tile[^"]*"[^>]*\sdata-tip="', page)
    assert 'class="ch-shut-h" hidden' in page


def test_a_corp_side_contract_reaches_history_even_when_his_own_list_is_unchanged(db, sde, fake, monkeypatch):
    """Aldois has allowed his contracts and ESI says his list hasn't changed (304): a hand-out
    picked up from the corp's list on this run still gets its history line."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from app.esi import client as esi
    from app.esi.sso import CONTRACT_CHAR_SCOPES
    from app.models import Contract, Corporation, Customer
    from app.services import cherry_contracts as cc
    from tests.test_blueprints_esi import CORP as HOME, _add_char
    _fill(db, "Box 1", "Naglfar Blueprint\t1\nNaglfar Blueprint\t1\nNaglfar Blueprint\t1")
    _add_char(db, ALDOIS, "Aldois", " ".join(CONTRACT_CHAR_SCOPES))
    _add_char(db, 2113999999, "Director", "esi-contracts.read_corporation_contracts.v1")
    db.merge(Corporation(corporation_id=HOME, name="Home Corp", is_home=True, sync_character_id=2113999999))
    db.add(Customer(character_id=ALDOIS, name="Aldois"))
    db.flush()
    db.add(Contract(contract_id=701, corporation_id=HOME, issuer_id=ALDOIS, issuer_corp_id=98000777, assignee_id=HOME,
                    type="item_exchange", status="finished", title="", volume_m3=0.04,
                    date_issued=datetime.now(timezone.utc) + timedelta(hours=1)))
    db.commit()
    fake({("GET", f"/corporations/{HOME}/contracts/701/items"): [
        {"record_id": 5, "type_id": BP_NAGLFAR, "quantity": 1, "is_included": True, "raw_quantity": -2}]})

    async def unchanged(*a, **k):
        return SimpleNamespace(not_modified=True, data=[])
    monkeypatch.setattr(esi, "get_cached_paged", unchanged)
    asyncio.run(cc.sync_contracts())
    db.expire_all()
    assert [(h["contract"], h["delta"]) for h in cc.history(db)] == [(701, -1)]


def test_unflagged_blueprints_in_his_contracts_count_as_copies(db, sde, fake):
    """ESI lists the copies in Aldois's contracts as plain items, with no copy flag: a 0-ISK
    hand-out of blueprints still counts, gets its history lines and comes off the stock.
    Blueprints next to a real item don't."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    from app.services import cherry, cherry_contracts as cc
    _fill(db, "Box 1", "Naglfar Blueprint\t1\nNaglfar Blueprint\t1\nNaglfar Blueprint\t1")
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _aldois(db)
    plain = {"type_id": BP_NAGLFAR, "quantity": 1, "is_included": True, "is_singleton": False}
    fake({("GET", f"/characters/{ALDOIS}/contracts"): [{**_contract(11, "finished", later), "price": 0},
                                                       {**_contract(12, "finished", later), "price": 0}],
          ("GET", f"/characters/{ALDOIS}/contracts/11/items/"): [plain, plain],
          ("GET", f"/characters/{ALDOIS}/contracts/12/items/"): [plain, {"type_id": NAGLFAR, "quantity": 1, "is_included": True}]})
    asyncio.run(cc.sync_contracts())
    db.expire_all()
    assert [c["id"] for c in cc.contracts(db)] == [11]
    assert sorted(h["delta"] for h in cc.history(db)) == [-1, -1] and {h["contract"] for h in cc.history(db)} == {11}
    assert {x["label"]: x for x in cherry.hull_groups(db)}["Dreadnoughts"]["hulls"][0]["count"] == 1


def test_a_standard_hull_with_no_copies_reads_empty_even_if_never_held(db, sde, client):
    """Phoenix was never pasted: its tile still says Empty (flag and hover card), not Never held."""
    _fill(db, "Box 1", "Naglfar Blueprint\t2")
    db.commit()
    page = client.get("/cherry").text
    tile = page[page.index('data-name="phoenix"'):]
    tile = tile[:tile.index('<span class="loc">')]
    assert 'class="ch-flag cm-tag lv-out"' in tile and '<span class="ch-st out">Empty</span>' in tile and "Never held" not in tile


def test_history_is_grouped_by_contract_with_who_it_went_to(db, sde):
    from datetime import datetime, timedelta, timezone
    from app.models import CherryContract, CherryContractItem, EntityName, OrchardOrder
    from app.services import cherry_contracts as cc
    _fill(db, "Box", "Naglfar Blueprint\t5\nPhoenix Blueprint\t4")
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    db.add_all([EntityName(entity_id=98000123, name="Alt Indy Corp", category="corporation"),
                EntityName(entity_id=7001, name="Buyer One", category="character")])
    db.add(CherryContract(contract_id=80, status="finished", date_issued=later, title="", assignee_id=98000123, acceptor_id=7001, relevant=True,
                          items=[CherryContractItem(type_id=BP_NAGLFAR, quantity=1, kind="bpc"), CherryContractItem(type_id=BP_NAGLFAR, quantity=1, kind="bpc"),
                                 CherryContractItem(type_id=BP_PHOENIX, quantity=1, kind="bpc")]))
    db.add(OrchardOrder(character_id=7001, name="Buyer One", status="delivered", contract_id=80, contract_to="Alt Indy Corp"))
    db.commit()
    cc.record_history(db)
    db.commit()
    got = cc.history_by_contract(db)
    assert len(got) == 1 and len(cc.history(db)) == 3
    h = got[0]
    assert (h["contract"], h["delta"], h["to"], h["by"]) == (80, -3, "Alt Indy Corp", "Buyer One")
    assert h["order"]["contract_to"] == "Alt Indy Corp" and h["order"]["name"] == "Buyer One"
    assert [(ln["name"], ln["delta"], ln["before"], ln["after"]) for ln in h["lines"]] == [("Naglfar", -2, 5, 3), ("Phoenix", -1, 4, 3)]


def test_orchard_users_tab_holds_the_people_and_the_orchard_settings(db, sde, client):
    """The Orchard's settings left the Cherry settings pane: Orchard Users lists who signed in
    (roles saved from the table) and its own pull-out holds corporation, stock and copy sizes."""
    from app.models import OrchardMember, OrchardOrder
    from app.services import orchard
    db.add_all([OrchardMember(character_id=7001, name="Mate One", role="member"), OrchardMember(character_id=7002, name="Mate Two", role="officer")])
    db.add(OrchardOrder(character_id=7001, name="Mate One", status="pending"))
    db.commit()
    main = client.get("/cherry").text
    assert 'href="/cherry?tab=users"' in main and "Orchard Users" in main
    assert 'name="orchard_rules"' not in main and 'name="orchard_corp"' not in main          # moved out
    page = client.get("/cherry?tab=users").text
    assert "Mate One" in page and "Mate Two" in page and 'name="role_7001"' in page and 'data-pane-id="cherry-orchard"' in page
    assert 'name="orchard_rules"' in page and 'action="/cherry/orchard-settings"' in page and 'class="ore-t sortable ch-users"' in page
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = client.post("/cherry/users", data={"csrf": tok, "role_7001": "officer", "role_7002": "remove"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/cherry?tab=users"
    db.expire_all()
    assert [(m.character_id, m.role) for m in orchard.members(db)] == [(7001, "officer")]
    r = client.post("/cherry/orchard-settings", data={"csrf": tok, "orchard_rules": "widget = 7", "orchard_stock": "1", "orchard_corp": ""}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert orchard.show_stock(db) and "widget = 7" in orchard.rules_text(db)
    # saving the Cherry settings no longer touches the Orchard's
    client.post("/cherry/settings", data={"csrf": tok, "th_parts_y": "40", "th_parts_o": "20", "th_parts_r": "10", "th_hulls_y": "3", "th_hulls_o": "2", "th_hulls_r": "1"})
    db.expire_all()
    assert orchard.show_stock(db) and "widget = 7" in orchard.rules_text(db)


def test_every_cherry_view_has_the_same_tab_row_and_the_orchard_page_card_is_a_switch(db, sde, client, monkeypatch):
    """Orchard Users draws its tabs from the shared macro (no count on Overview, Requests is
    there). With the Orchard set up, the Orchard page card is a button that turns it off and on."""
    from app.config import get_settings
    from app.services import orchard
    pat = r'<div class="ch-bar-top">(.*?)<span class="spacer">'
    tabs = lambda html: re.findall(r'<a href="([^"]+)" class="ore-preset[^"]*">([A-Za-z ]+)', re.search(pat, html, re.S).group(1))   # noqa: E731
    users, main = client.get("/cherry?tab=users").text, client.get("/cherry").text
    assert tabs(users) == tabs(main) == tabs(client.get("/cherry?tab=copiers").text)
    assert [label for _h, label in tabs(users)] == ["Overview", "Requests", "Containers", "Orchard Users", "Copiers"]
    assert ">Overview</a>" in users
    assert "Not set up" in users and 'action="/cherry/orchard-open"' not in users              # not set up: nothing to switch
    s = get_settings()
    for k in ("orchard_client_id", "orchard_client_secret", "orchard_base_url"):
        monkeypatch.setattr(s, k, "https://orchard.example.test")
    page = client.get("/cherry?tab=users").text
    assert 'action="/cherry/orchard-open"' in page and 'name="open" value="0"' in page and 'k-v ch-pos">On<' in page
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert client.post("/cherry/orchard-open", data={"open": "0"}, follow_redirects=False).status_code in (400, 403)
    client.post("/cherry/orchard-open", data={"csrf": tok, "open": "0"})
    db.expire_all()
    page = client.get("/cherry?tab=users").text
    assert orchard.closed(db) and 'name="open" value="1"' in page and 'k-v ch-neg">Off<' in page
    client.post("/cherry/orchard-open", data={"csrf": tok, "open": "1"})
    db.expire_all()
    assert not orchard.closed(db)


def test_the_sidebar_cherries_ring_while_a_request_is_waiting():
    """The count beside Cherry Orchard is what switches the icon from its slow sway to the bell shake."""
    from pathlib import Path
    css = Path("app/web/static/app.css").read_text()
    assert ".nav-item:has(.nav-count) .nav-ico .ch-sway { animation: ch-ring" in css and "@keyframes ch-ring" in css
    assert ".nav-ico .ch-sway, .nav-ico .ch-fall { animation: none !important; }" in css          # still for reduced motion


def test_an_excluded_container_is_searchable_but_never_counted(client, db, sde):  # noqa: F811
    from app.models import CherryBox
    from app.services import cherry
    _fill(db, "Good copies", "Naglfar Blueprint\t3\nLadar-FTL Interlink Communicator\t7")
    _fill(db, "Poor ME/TE", "Naglfar Blueprint\t5\nLadar-FTL Interlink Communicator\t40")
    db.commit()

    def naglfar():
        return next(h for g in cherry.hull_groups(db) for h in g["hulls"] if h["name"] == "Naglfar")

    def part():
        return next(p for p in cherry.parts(db) if p["name"] == "Ladar-FTL Interlink Communicator")
    assert naglfar()["count"] == 8 and part()["have"] == 47
    poor = db.scalar(__import__("sqlalchemy").select(CherryBox).where(CherryBox.name == "Poor ME/TE"))
    token = re.search(r'name="csrf" value="([^"]+)"', client.get("/cherry?tab=containers").text).group(1)
    r = client.post("/cherry/boxes/exclude", data={"csrf": token, "id": poor.id, "excluded": "1"}, follow_redirects=False)
    assert r.status_code == 303
    db.commit()                                   # a new request would start fresh: forget what was worked out
    h, p = naglfar(), part()
    assert h["count"] == 3 and h["boxes"] == [("Good copies", 3)] and h["aside"] == [("Poor ME/TE", 5)]
    assert p["have"] == 7 and p["aside"] == [("Poor ME/TE", 40)]
    found = {(f["box"], f["excluded"]) for f in cherry.find(db, "naglfar")}
    assert found == {("Good copies", False), ("Poor ME/TE", True)}                 # search still sees both
    page = client.get("/cherry?tab=containers").text
    assert "not counted</span>" in page and ">Count it</button>" in page
    over = client.get("/cherry").text
    assert "Poor ME/TE · 5 not counted" in over and "Not counted <span class=\"ch-dim\">" in over
    client.post("/cherry/boxes/exclude", data={"csrf": token, "id": poor.id, "excluded": "0"})
    db.commit()
    assert naglfar()["count"] == 8 and naglfar()["aside"] == []


def test_a_part_held_only_in_an_excluded_container_still_has_a_tile_to_find(db, sde):  # noqa: F811
    from app.models import CherryBox
    from app.services import cherry
    _fill(db, "Spare", "Ladar-FTL Interlink Communicator\t9")
    db.commit()
    box = db.scalar(__import__("sqlalchemy").select(CherryBox).where(CherryBox.name == "Spare"))
    cherry.set_excluded(db, box.id, True)
    db.commit()
    p = next(x for x in cherry.parts(db) if x["name"] == "Ladar-FTL Interlink Communicator")
    assert p["have"] == 0 and p["aside"] == [("Spare", 9)]


def test_exclude_and_empty_save_in_place_so_the_table_keeps_its_page(client, db, sde):  # noqa: F811
    from app.models import CherryBox
    from app.services import cherry
    _fill(db, "Needs Sorted", "Naglfar Blueprint\t4")
    db.commit()
    box = db.scalar(__import__("sqlalchemy").select(CherryBox).where(CherryBox.name == "Needs Sorted"))
    page = client.get("/cherry?tab=containers").text
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert 'data-inplace="exclude"' in page and 'data-inplace="remove"' in page      # sent by fetch, no reload
    assert 'name="do" value="empty"' in page and ">Empty it</button>" in page
    row = page[page.index('class="dock-row ch-fill-row"'):]
    assert row.index("ch-empty-it") < row.index("Save contents")          # Empty it on the left, Save on the right
    assert 'class="ore-preset danger ch-empty-it" name="do" value="empty" formnovalidate>' in page   # red, no hover text
    inplace = page[page.index("form[data-inplace]"):]
    assert "dataset.tip" not in inplace[:inplace.index("})();")]           # Exclude / Count it: no hover text
    fx = {"X-Requested-With": "fetch"}
    r = client.post("/cherry/boxes/exclude", data={"csrf": token, "id": box.id, "excluded": "1"}, headers=fx)
    assert r.json()["ok"] and r.json()["excluded"] is True
    client.post("/cherry/boxes/exclude", data={"csrf": token, "id": box.id, "excluded": "0"}, headers=fx)
    # A blank paste still changes nothing; "Empty it" is the deliberate way to clear a container.
    r = client.post("/cherry/fill", data={"csrf": token, "name": "Needs Sorted", "text": ""}, headers=fx)
    db.commit()
    assert db.get(CherryBox, box.id).items
    r = client.post("/cherry/fill", data={"csrf": token, "name": "Needs Sorted", "text": "", "do": "empty"}, headers=fx)
    assert r.json()["ok"] and r.json()["empty"] and r.json()["row"]["units"] == 0
    db.commit()
    db.expire_all()
    assert db.get(CherryBox, box.id).items == [] and db.get(CherryBox, box.id) is not None   # the name stays
    assert not any(h["name"] == "Naglfar" and h["count"] for g in cherry.hull_groups(db) for h in g["hulls"])
    r = client.post("/cherry/boxes/remove", data={"csrf": token, "id": box.id}, headers=fx)
    assert r.json()["ok"]


def test_paging_inside_a_drawer_does_not_close_it():
    """A pager's Next/Prev rebuilds its own buttons, so the clicked button is gone from the page by the
    time the drawer checks for an outside click. The drawer must not read that as clicking outside."""
    src = open("app/web/static/dock.js").read()
    guard, close = src.index("if (!e.target.isConnected) return;"), src.index("!d.contains(e.target)")
    assert guard < close


def test_drawer_save_sits_beside_close_on_settings_and_alerts_only(client, db, sde):  # noqa: F811
    """No Save bar at the foot of a drawer: Save sits beside ✕ in the header (Settings and Alerts),
    quiet until something changes, then it sparkles. History has none."""
    page = client.get("/cherry").text
    assert 'class="dock-row dock-save"' not in page
    for form in ("ch-set-form", "ch-alert-form"):
        assert f'type="submit" form="{form}" class="ore-preset small dock-hsave"' in page and f'id="{form}"' in page
    hist = page[page.index('data-pane-id="cherry-hist"'):]
    assert "dock-hsave" not in hist[:hist.index("</section>")]
    assert 'class="ch-attn-x act"' in page or "Nothing needs attention" in page      # its red ✕ keeps a red hover
    css = open("app/web/static/css/cherry-ore.css").read()
    assert ".dock-pane.is-dirty .dock-hsave" in css and "@keyframes ch-save-glint" in css and ".ch-attn-x:hover" in css
    assert 'class="dock-row dock-save"' not in client.get("/cherry/users").text


def test_history_rows_put_the_time_right_with_a_status_badge_under_it(db, sde, fake, client):  # noqa: F811
    import asyncio
    from datetime import datetime, timedelta, timezone
    from app.services import cherry_contracts as cc
    _fill(db, "Box 1", "Naglfar Blueprint\t1\nNaglfar Blueprint\t1")
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _aldois(db)
    bpc = {"type_id": BP_NAGLFAR, "quantity": 1, "is_included": True, "is_blueprint_copy": True}
    fake({("GET", f"/characters/{ALDOIS}/contracts"): [{**_contract(1, "outstanding", later), "assignee_id": 555, "availability": "personal"},
                                                        {**_contract(2, "finished", later), "acceptor_id": 556}],
          ("GET", f"/characters/{ALDOIS}/contracts/1/items/"): [bpc], ("GET", f"/characters/{ALDOIS}/contracts/2/items/"): [bpc],
          ("POST", "/universe/names"): [{"id": 555, "name": "Buyer One", "category": "character"},
                                        {"id": 556, "name": "Buyer Two", "category": "character"}]})
    asyncio.run(cc.sync_contracts())
    db.expire_all()
    page = client.get("/cherry").text
    assert '<i class="ch-h-badge ch-st-done">accepted</i>' in page          # grey once accepted
    assert '<i class="ch-h-badge ch-st-wait">posted</i>' in page            # stands out until it is
    side = page[page.index('class="ch-h-side"'):]
    assert side.index('class="ch-when"') < side.index('class="ch-h-badge')


def test_the_members_stock_title_matches_the_others_and_explains_itself():
    css = open("app/web/static/orchard/orchard.css").read()
    assert '.or-list th.num { font-family: "Rajdhani", sans-serif; }' in css
    page = open("app/web/templates/orchard.html").read()
    assert 'class="or-i" aria-expanded="false" aria-controls="or-stock-info"' in page
    assert "Available blueprint copies. Blueprint runs are typically maxed." in page
    assert "i.e. 1 Capital Component blueprint copy will cover 40 runs. Hulls are always 1 run." in page
    assert "e.stopPropagation(); set(pop.hidden)" in page                    # opening it doesn't sort the column


def test_a_paste_says_what_it_changed_in_the_container_and_the_log_keeps_it(db, client, sde):
    """Pasting into a container answers with what changed, for the note on its row: item
    types that are new, gone, or hold more (green) or fewer (red) than before, each with its
    units. Every paste that changed something is kept in the paste log, with the totals."""
    an, bn, cn = "Naglfar Blueprint", "R-O Trigger Neurolink Conduit", "Ladar-FTL Interlink Communicator"
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/cherry?tab=containers").text).group(1)
    client.post("/cherry/boxes", data={"csrf": csrf, "names": "Box A"})

    def paste(text, **more):
        return client.post("/cherry/fill", data={"csrf": csrf, "name": "Box A", "text": text, **more},
                           headers={"x-requested-with": "fetch"}).json()
    first = paste(f"{an}\t100\n{bn}\t50")
    assert first["ok"] and first["changed"]["parts"] == [["2 new +150", "up"]]
    second = paste(f"{an}\t140\n{cn}\t7")
    assert second["changed"]["parts"] == [["1 new +7", "up"], ["1 gone −50", "down"], ["1 more +40", "up"]]
    assert ["+40", an, "100 → 140"] in second["changed"]["lines"]
    assert ["−50", bn, "gone"] in second["changed"]["lines"] and ["+7", cn, "new"] in second["changed"]["lines"]
    assert second["changed"]["units"] == -3
    third = paste(f"{an}\t111\n{cn}\t7")
    assert third["changed"]["parts"] == [["1 fewer −29", "down"]]
    assert paste(f"{an}\t111\n{cn}\t7")["changed"]["parts"] == [["No change", "same"]]
    assert paste("", do="empty")["changed"]["parts"] == [["2 gone −118", "down"]]
    # the log: the four pastes that changed something, newest first, and what came and went in all
    from app.services import cherry
    db.expire_all()
    log = cherry.paste_log(db)
    assert [(r["in"], r["out"]) for r in log["rows"]] == [(0, 118), (0, 29), (47, 50), (150, 0)] and log["total"] == 4
    assert log["spans"][0] == {"label": "24 hours", "n": 4, "in": 197, "out": 197, "net": 0}
    assert log["rows"][0]["box"] == "Box A" and "naglfar blueprint" in log["rows"][0]["find"]
    page = client.get("/cherry?tab=containers").text
    assert 'id="paste-log-dlg"' in page and "1 fewer −29" in page and "ch-pill-diff is-down" in page
    assert 'Paste log <span class="ch-n">4</span>' in page
    # only so many entries are kept
    cherry.PASTE_LOG_KEEP, kept = 2, cherry.PASTE_LOG_KEEP
    try:
        paste(f"{an}\t5")
    finally:
        cherry.PASTE_LOG_KEEP = kept
    db.expire_all()
    assert cherry.paste_log(db)["total"] == 2


def test_every_search_field_says_search_in_one_look():
    """One helper text and one look for search fields, app-wide: "Search..", styled once in
    the stylesheets every page loads (not per page)."""
    import pathlib
    root = pathlib.Path("app/web")
    bad = []
    for f in list((root / "templates").rglob("*.html")) + list((root / "static").glob("*.js")):
        for tag in re.findall(r"<input\b[^>]*>", f.read_text(), flags=re.S):
            ph = re.search(r'placeholder="([^"]*)"', tag)
            if ph and ('type="search"' in tag or re.match(r"\s*(search|find|filter)\b", ph.group(1), re.I)) and ph.group(1) != "Search..":
                bad.append(f"{f.name}: {ph.group(1)}")
    assert not bad, bad
    for css in ("static/app.css", "static/orchard/orchard.css"):
        assert 'input[placeholder="Search.."]::placeholder' in (root / css).read_text()
    # the reply box on a request wears the same look
    assert 'input[placeholder="Reply.."]::placeholder' in (root / "static/app.css").read_text()
    assert 'placeholder="Reply.."' in (root / "templates/cherry.html").read_text()


def test_a_contracts_copies_show_as_one_line_per_blueprint():
    """EVE lists every copy in a contract as its own item; the contract window adds them up."""
    from types import SimpleNamespace as I
    from app.services import cherry_contracts as cc
    items = [I(type_id=5, quantity=1) for _ in range(30)] + [I(type_id=9, quantity=2), I(type_id=9, quantity=1)]
    assert cc._merged(items, {5: "Capital Cargo Bay Blueprint", 9: "Armor Plates Blueprint"}) == [
        (cc._nice("Armor Plates Blueprint"), 3, 9), (cc._nice("Capital Cargo Bay Blueprint"), 30, 5)]
