"""Services (Command Center, Contracts, Jump Planner): one ORE look and one set of behaviours.

Every Services page loads the shared ore.css (and only its own sheet on top), has no native
title= tooltips and no explainer paragraphs, and leaves confirms and pop-ups to ui.js."""
import re
from pathlib import Path

from sqlalchemy import select

from tests.test_bulk import _map, _store, assign_jobs, bulk_raw
from tests.test_characters import client, seeded  # noqa: F401

APP = Path("app/web")
PAGES = ["hauling_v2.html", "hauling_v2_job.html", "hauling_v2_ledger.html", "hauling_v2_setup.html",
         "hauling_v2_winloss.html", "contracts.html", "jump.html",
         # Industry pages on the same base (Slots keeps its own filters and hovers on top)
         "industry_jobs.html", "market.html", "wallet.html", "industry_slots.html",
         # The Discord page and its tabs
         "discord_base.html", "discord_messages.html", "discord_customers.html", "discord_bot.html", "discord_logs.html"]
PARTS = ["contract_window.html", "partials/bulk_pop.html"] + \
    sorted(str(p.relative_to(APP / "templates")) for p in (APP / "templates" / "partials").glob("hv2_*.html")) + \
    sorted(str(p.relative_to(APP / "templates")) for p in (APP / "templates" / "partials").glob("dc_*.html"))


def test_services_pages_share_the_ore_base_and_nothing_older():
    for name in PAGES:
        src = (APP / "templates" / name).read_text()
        if '{% extends "discord_base.html" %}' in src:          # the Discord frame loads the base
            src = (APP / "templates" / "discord_base.html").read_text()
        assert 'class="ore-hud' in src and "/static/css/ore.css" in src, name
        assert "invention-ore.css" not in src and "hauls.css" not in src and "market.css" not in src, name
        if name not in ("industry_slots.html", "industry_jobs.html"):      # Jobs wears the Slots frame, on purpose
            assert "hud.css" not in src, name
    assert not (APP / "static" / "hauls.css").exists()
    assert not (APP / "templates" / "contract_detail.html").exists()


def test_services_text_and_hover_rules():
    for name in PAGES + PARTS + ["partials/more_scopes.html"]:
        src = (APP / "templates" / name).read_text().replace("{% block title", "")
        assert " title=" not in src, name
        assert not re.search(r'<p[ >]|<ol>|<ol class="small"', src), name      # no explainer paragraphs
        if name != "industry_slots.html":                           # Slots keeps its own hovers, on purpose
            assert "tip-body" not in src and "wb-tip" not in src, name
        for m in re.finditer(r"<table([^>]*)>", src):
            assert "sortable" in m.group(1) or "data-nosort" in m.group(1), name


def test_confirms_and_pop_ups_live_in_ui_js_only():
    ui = (APP / "static" / "ui.js").read_text()
    assert "form[data-confirm]" in ui and "[data-pop]" in ui and "data-pop-auto" in ui.replace("popAuto", "data-pop-auto")
    for f in [APP / "templates" / n for n in PAGES + PARTS] + [APP / "static" / "hauling-v2.js", APP / "static" / "jump.js"]:
        src = f.read_text()
        assert "form[data-confirm]" not in src and "cwin" not in src, f.name


def test_ore_css_rules_stay_scoped():
    css = re.sub(r"/\*.*?\*/", "", (APP / "static" / "css" / "ore.css").read_text(), flags=re.S)
    css = re.sub(r"@font-face\s*\{[^}]*\}", "", css)
    css = re.sub(r"@media[^{]*\{", "", css)
    sels = [s.strip() for b in re.findall(r"([^{}]+)\{", css) for s in b.split(",") if s.strip()]
    assert sels and all(s.startswith(".ore-hud") for s in sels)
    assert ".ore-hud.ore-pop-dlg" in css and ".ore-hud button.is-ask" in css


def test_bulk_jobs_open_a_pop_up_with_the_full_job_one_click_on(client, seeded):
    from app.models import BulkJob, Contract
    _map(seeded)
    _store(seeded, [bulk_raw(1, 5001, 30), bulk_raw(2, 5002, 20, reward=500_000_000.0)])
    assign_jobs(seeded, list(seeded.scalars(select(Contract))))
    seeded.commit()
    job = seeded.scalars(select(BulkJob)).one()
    page = client.get("/contracts").text
    assert f'data-pop="/contracts/bulk/{job.id}/window"' in page
    pop = client.get(f"/contracts/bulk/{job.id}/window").text
    assert 'class="ore-pop"' in pop and job.code in pop and f'href="/contracts/bulk/{job.id}">Open job' in pop
    assert "<html" not in pop
    assert client.get("/contracts/bulk/99999/window").status_code == 404
    assert "<html" in client.get(f"/contracts/bulk/{job.id}").text          # the full page stays
