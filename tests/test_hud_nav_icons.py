"""The sidebar: the Assets section and the Assets page under it have icons of their own."""
import os
import re

BASE = os.path.join(os.path.dirname(__file__), "..", "app", "web", "templates", "base.html")


def test_the_assets_section_has_its_own_still_icon():
    page = open(BASE, encoding="utf-8").read()
    assert "section('assets', 'Assets', 'vault'" in page and "item('/industry/assets', 'Assets', 'assets'" in page
    vault = re.search(r"'vault': '(.*?)',\n", page).group(1)
    assert set(re.findall(r'class="([^"]+)"', vault)) == {"hx-dim"}          # no moving part: every animated one has a class of its own
