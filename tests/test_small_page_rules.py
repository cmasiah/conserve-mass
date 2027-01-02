"""Small rules that hold on every page: maps, pop-ups, filters that clear, slots that open their jobs."""
import re
from datetime import timedelta
from pathlib import Path

from tests.test_characters import client, seeded  # noqa: F401
from tests.test_manufacturing import _as_logged_in_pilot  # noqa: F401

WEB = Path(__file__).parent.parent / "app" / "web"


def test_every_map_has_the_one_fit_button_in_it():
    maps = [f for f in WEB.glob("templates/**/*.html") if re.search(r'class="(hv-map-box|pm-box)"', f.read_text())]
    assert len(maps) == 4                                     # Command Center and Simulate, the customer site, Jump Planner, Planets
    for f in maps:
        box = re.split(r'class="(?:hv-map-box|pm-box)"', f.read_text())[1]
        assert 'include "partials/map_fit.html"' in box, f
    assert "data-pm-fit" not in "".join(p.read_text() for p in WEB.rglob("*.html"))
    for js in ("hauling-v2.js", "planet-map.js"):
        text = (WEB / "static" / js).read_text()
        down = text.split("'pointerdown', e => {")[1][:160]
        assert "[data-map-fit]" in down, js                  # pressing it does not start a drag
        assert text.count("[data-map-fit]") >= 2, js


def test_a_characters_slots_open_their_jobs_and_the_filter_clears(client, seeded):  # noqa: F811
    from app.db import utcnow
    from app.models import Character, IndustryJob
    from tests.test_db_locking import CHARS
    from tests.test_manufacturing import _skills
    me, now = CHARS[0], utcnow()
    seeded.get(Character, me).track_slots = True
    _skills(seeded, me, {"Industry": 5, "Mass Production": 3, "Reactions": 5})
    for i, (act, pid) in enumerate(((1, 34), (9, 35))):
        seeded.add(IndustryJob(job_id=900 + i, owner_type="character", owner_id=me, installer_id=me, activity_id=act, blueprint_id=i, blueprint_type_id=pid,
                               product_type_id=pid, runs=3, status="active", start_date=now, end_date=now + timedelta(hours=9)))
    seeded.commit()
    link = f"/industry/jobs?cat=manufacturing&who={me}"
    slots = client.get("/industry/slots").text.replace("&amp;", "&")
    assert f'href="{link}"' in slots and f'href="/industry/jobs?cat=reactions&who={me}"' in slots
    page = client.get(link).text
    name = seeded.get(Character, me).name
    assert page.count('<tr class="grp-row') == 1 and "Installer</span>" in page
    chip = page.split('<span class="tab-group">Installer</span>')[1].split("</a>")[0]
    assert name in chip and 'class="active"' in chip and 'href="?cat=manufacturing"' in " ".join(chip.split())      # clicked again, it clears
    assert '<span class="tab-group">Installer</span>' not in client.get("/industry/jobs").text


def test_the_orchards_chosen_filter_clears_when_clicked_again():
    js = (WEB / "static/orchard/orchard.js").read_text()
    assert "preset = c.dataset.preset === preset ? '' : c.dataset.preset" in js
    orders = (WEB / "templates/orchard_orders.html").read_text()
    assert """href="/orders{{ '?status=' ~ s if status != s }}\"""" in orders
