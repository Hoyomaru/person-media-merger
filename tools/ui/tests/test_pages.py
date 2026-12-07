"""Every main screen of the demo opens without a console error or an uncaught exception (the page fixture checks)."""
from __future__ import annotations

import pytest

from helpers import open_page

PAGES = [
    "/", "/dups?lane=normal", "/dups?lane=attention", "/dups?lane=sure", "/dups?lane=normal&view=list",
    "/dups?lane=sure&view=list", "/moves/preview?kind=dup_retreat", "/moves", "/moves/empty-folders",
    "/people?lane=pairs", "/people?lane=files", "/people?lane=mix", "/people?lane=kinds", "/people?lane=pairs&view=bulk",
    "/people/decisions?lane=pairs", "/lumps", "/pre", "/pre/faceless", "/pre/match", "/pre/match/bulk", "/pre/main",
    "/pre/scene", "/pre/by-person", "/pre/leftovers", "/pre/leftovers/skipped", "/structure", "/structure?cat=2", "/structure/main", "/structure/person/1",
    "/moves/preview?kind=person_move", "/moves/preview?kind=person_move&cats=2",
    "/moves/preview?kind=person_move&additions=1", "/moves/preview?kind=person_move&single=1",
    "/moves/preview?kind=person_move&unknown=1", "/search", "/lookup/accuracy",
]


@pytest.mark.parametrize("path", PAGES)
def test_page_opens_cleanly(page, path):
    open_page(page, path)
    assert page.locator("main").inner_text().strip()
