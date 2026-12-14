"""Home, Characters, System, Logs and Notifications on the ORE look, with short hovers."""
import re
from pathlib import Path

from tests.test_characters import client, seeded  # noqa: F401

T = Path("app/web/templates")
PAGES = ["home.html", "characters.html", "system.html", "partials/system_tiles.html", "logs.html",
         "settings_notifications.html"]


def test_the_pages_load_the_ore_base_and_keep_hovers_short():
    for name in PAGES:
        src = (T / name).read_text()
        if not name.startswith("partials/") and '{% extends "discord_base.html" %}' not in src:   # the Discord frame loads them
            assert "/static/css/ore.css" in src and 'class="ore-hud' in src, name
        assert " title=" not in src.replace("{% block title", ""), name
        long_tips = [t for t in re.findall(r'data-tip="([^"{]*)"', src) if len(t) > 60]
        assert not long_tips, (name, long_tips)
        assert 'class="info-dot"' not in src and "warn-text\">No Director+" not in src, name


def test_notifications_use_the_shared_unsaved_drop(client):
    page = client.get("/discord/notifications").text
    assert '<form method="post" action="/discord/notifications" id="notify-form" data-unsaved>' in page
    assert "Save preferences" not in page and "save-bar" not in page
    ui = Path("app/web/static/ui.js").read_text()
    assert "form[data-unsaved]" in ui and "ud-unsaved" in ui and "beforeunload" in ui
    assert "Save them before you go?" in ui and 'data-v="discard"' in ui and 'data-v="stay"' in ui


def test_system_keeps_updater_help_in_a_pop_up_unless_something_is_wrong(client, monkeypatch):
    from app.services import updater
    page = client.get("/system").text
    assert 'data-pop="/system/updater"' in page
    assert 'id="updater"' not in page                         # not installed, never seen: nothing wrong yet
    pop = client.get("/system/updater").text
    assert 'class="ore-pop"' in pop and "User Scripts" in pop and "<html" not in pop
    real = updater.status

    def failed():
        st = real()
        st.installed, st.last_result, st.log_tail = True, "failed", "pull: manifest unknown"
        return st
    monkeypatch.setattr(updater, "status", failed)
    page = client.get("/system").text
    assert 'id="updater"' in page and "The last update failed" in page and "manifest unknown" in page


def test_home_hides_zero_lines_and_a_discord_that_was_never_set_up(client):
    page = client.get("/").text
    assert "Discord off" not in page and "0 expiring" not in page and "0 running" not in page
    assert "No hauls yet" in page
