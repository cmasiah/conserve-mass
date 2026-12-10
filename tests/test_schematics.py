"""Ship schematics: capital and freight hulls drawn from CCP's renders by an SVG filter."""
from pathlib import Path
import re

from tests.test_characters import client, seeded      # noqa: F401


def test_schematics_page_lists_capital_hulls_with_the_filter(client, seeded):
    from app.models.manufacturing import SdeGroup, SdeType
    seeded.add_all([SdeGroup(group_id=547, name="Carrier", category_id=6), SdeGroup(group_id=513, name="Freighter", category_id=6),
                    SdeGroup(group_id=25, name="Frigate", category_id=6)])
    seeded.add_all([SdeType(type_id=23757, name="Archon", group_id=547, published=True),
                    SdeType(type_id=20185, name="Charon", group_id=513, published=True),
                    SdeType(type_id=587, name="Rifter", group_id=25, published=True)])
    seeded.commit()
    page = client.get("/industry/schematics").text
    assert "Archon" in page and "Charon" in page and "Rifter" not in page
    assert page.index("Carrier") < page.index("Freighter")
    assert '/img/types/23757/render?size=512' in page and 'filter="url(#schem-blue)"' in page and 'id="schem-blue"' in page
    assert "CONFIDENTIAL - CHERRY DEFENCE" in page and "CLASSIFIED" not in page
    assert 'filter="url(#schem-amber)"' in client.get("/industry/schematics?tone=amber").text
    css = Path("app/web/static/css/schematic.css").read_text()
    sels = [s.strip() for b in re.findall(r"([^{}]+)\{", re.sub(r"/\*.*?\*/", "", css, flags=re.S)) for s in b.split(",") if s.strip()]
    assert sels and all(s.startswith(".ore-hud") for s in sels)


def test_a_hull_sits_faintly_behind_every_page_and_keeps_to_its_section(client, seeded):
    from app.models.manufacturing import SdeGroup, SdeType
    from app.web import templating
    seeded.add(SdeGroup(group_id=547, name="Carrier", category_id=6))
    seeded.add(SdeType(type_id=23757, name="Archon", group_id=547, published=True))
    seeded.commit()
    templating._HULLS["at"] = 0
    page = client.get("/industry/schematics").text
    bg = page.split('class="bg-pair"')[1]
    assert 'data-hulls="23757"' in bg and 'data-section="industry/schematics"' in bg and "schem-line" in bg
    assert 'class="bg-schem bg-left"' in bg and 'class="bg-schem bg-right"' in bg     # one in each margin
    assert 'mask="url(#bg-mask-left)"' in bg and 'mask="url(#bg-mask-right)"' in bg
    assert "Archon \\u00b7 Carrier" in bg and 'class="bg-name bg-left"' in bg and 'class="bg-name bg-right"' in bg
    s = templating._bg_section
    assert s("/hauling-v2") == s("/hauling-v2/ledger") == s("/hauling-v2/job/5") == "hauling-v2"
    assert s("/industry/invention/calc") == s("/industry/invention") != s("/industry/jobs") and s("/") == "home"
    templating._HULLS.update(at=9e18, ids=[])
    assert 'class="bg-pair"' not in client.get("/industry/schematics").text      # nothing loaded: no background
    templating._HULLS["at"] = 0
