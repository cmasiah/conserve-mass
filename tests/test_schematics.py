"""Ship schematics: capital and freight hulls drawn from CCP's renders by an SVG filter."""
from pathlib import Path

from tests.test_characters import client, seeded      # noqa: F401


def test_the_schematics_page_is_gone_but_the_background_filter_stays(client, seeded):
    assert client.get("/industry/schematics").status_code == 404
    assert 'href="/industry/schematics"' not in client.get("/industry/assets").text
    assert not Path("app/web/templates/schematics.html").exists() and not Path("app/web/static/css/schematic.css").exists()


def test_a_hull_sits_faintly_behind_every_page_and_keeps_to_its_section(client, seeded):
    from app.models.manufacturing import SdeGroup, SdeType
    from app.web import templating
    seeded.add(SdeGroup(group_id=547, name="Carrier", category_id=6))
    seeded.add(SdeType(type_id=23757, name="Archon", group_id=547, published=True))
    seeded.commit()
    templating._HULLS["at"] = 0
    page = client.get("/industry/assets").text
    bg = page.split('class="bg-pair"')[1]
    assert 'data-hulls="23757"' in bg and 'data-section="industry/assets"' in bg and "schem-line" in bg
    assert 'class="bg-schem bg-left"' in bg and 'class="bg-schem bg-right"' in bg     # one in each margin
    assert 'mask="url(#bg-mask-left)"' in bg and 'mask="url(#bg-mask-right)"' in bg
    assert "Archon \\u00b7 Carrier" in bg and 'class="bg-name bg-left"' in bg and 'class="bg-name bg-right"' in bg
    s = templating._bg_section
    assert s("/hauling-v2") == s("/hauling-v2/ledger") == s("/hauling-v2/job/5") == "hauling-v2"
    assert s("/industry/invention/calc") == s("/industry/invention") != s("/industry/jobs") and s("/") == "home"
    templating._HULLS.update(at=9e18, ids=[])
    assert 'class="bg-pair"' not in client.get("/industry/assets").text      # nothing loaded: no background
    templating._HULLS["at"] = 0
