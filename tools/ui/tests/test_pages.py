"""Every main screen of the demo opens without a console error or an uncaught exception (the page fixture checks)."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from helpers import Posts, open_page

PAGES = [
    "/", "/dups?lane=normal", "/dups?lane=attention", "/dups?lane=sure", "/dups?lane=normal&view=list",
    "/dups?lane=sure&view=list", "/moves/preview?kind=dup_retreat", "/moves", "/moves/empty-folders", "/moves/retreated",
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


def test_a_picture_that_does_not_load_is_a_plain_square(page):
    """On every screen (parts.js): a thumbnail that fails shows as a raised square, not the broken-image mark."""
    page.watched.allowed.append("Failed to load resource")  # the 404 below is on purpose
    open_page(page, "/pre/leftovers")
    page.evaluate("""() => {
        const img = document.createElement("img");
        img.id = "gone"; img.width = 120; img.src = "/thumbs/999999";
        document.querySelector("main").append(img);
    }""")
    gone = page.locator("#gone")
    gone.and_(page.locator(".img-missing")).wait_for()
    assert gone.get_attribute("data-missing-src") == "/thumbs/999999"
    assert gone.evaluate("img => img.naturalWidth") == 120


def test_the_first_tab_reaches_the_skip_link(page):
    open_page(page, "/lookup/accuracy")
    assert page.locator('nav a[aria-current="page"]').count() == 0  # a page of its own, not home
    page.keyboard.press("Tab")
    link = page.locator(".skip-link")
    assert link.evaluate("a => a === document.activeElement") and link.is_visible()
    page.keyboard.press("Enter")
    assert page.evaluate("document.activeElement.id") == "main"


def test_undoing_a_same_that_splits_asks_in_the_page_dialog(page):
    """people.js used the browser's confirm(): now the page's own dialog, as every other hard step."""
    open_page(page, "/people/decisions?lane=pairs")
    row = page.locator("tr[data-same-pair]").first
    if not row.count():
        pytest.skip("the demo has no 同じ decision to undo")
    page.route("**/split", lambda route: route.fulfill(status=200, content_type="application/json",
                                                       body='{"split": ["A", "B"]}'))
    undos = Posts(page, r"/people/decisions/\d+/undo$")
    row.locator("[data-undo]").click()
    ask = page.locator("dialog#pmm-ask")
    ask.wait_for()
    assert "A と B の2つに分かれます" in ask.inner_text()
    ask.locator('button[value="cancel"]').click()
    expect(row.locator("[data-undo]")).to_be_enabled()  # answered no: nothing sent, the button is back
    assert len(undos) == 0
