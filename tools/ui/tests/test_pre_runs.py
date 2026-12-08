"""The Pre screens that move in the background (the leftovers, the by-person plan) share their pieces (app.js):
the run is followed to its end, what it did is said after the reload, a failed look at it is said once, and a
skipped folder is put back. The run itself is answered here (no file of the demo moves)."""
from __future__ import annotations

import json

from playwright.sync_api import expect

from helpers import Posts, answer, open_page, see_toast


def progress_answers(page, url: str, replies: list[tuple[int, dict]]):
    """Answer the GETs of `url` with these (status, body) in turn, the last one again and again."""
    left = list(replies)

    def handle(route):
        if route.request.method != "GET":
            route.fallback()
            return
        status, body = left.pop(0) if len(left) > 1 else left[0]
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body, ensure_ascii=False))

    page.route("**" + url, handle)


DONE = {"running": False, "error": "", "run": {"moved": 2, "dups": 1, "changed": 0, "skipped": {"held": 1},
                                                "left": 1, "stopped": [], "current": ""}}


def test_a_leftovers_run_is_followed_and_said_after_the_reload(page):
    open_page(page, "/pre/leftovers")
    runs = Posts(page, r"/pre/leftovers/run$", reply=answer(200, {}))
    progress_answers(page, "/pre/leftovers/progress", [
        (200, {"running": True, "run": {"current": "人物A", "dests_done": 0, "dests_total": 1, "moved": 0}}),
        (200, DONE),
    ])
    page.locator(".lo-form [data-go]").click()
    expect(page.locator("#lo-progress")).to_contain_text("移しています: 人物A（0 / 1 か所）")
    said = page.locator("#bp-result")
    expect(said).to_contain_text("2 件移しました（重複 1 件はよけました）")
    expect(said).to_contain_text("動かさなかったファイル 1。まだ何か残っているフォルダ 1。取り消しは移動の履歴から")
    assert len(runs) == 1 and runs.bodies[0]["picks"]
    page.reload()
    expect(page.locator("#bp-result")).to_have_text("")  # said once, then forgotten


def test_a_failed_look_is_said_once_and_asked_again(page):
    page.watched.allowed.append("500")
    open_page(page, "/pre/leftovers")
    Posts(page, r"/pre/leftovers/run$", reply=answer(200, {}))
    progress_answers(page, "/pre/leftovers/progress", [
        (500, {"message": "一時的に読めません"}),
        (500, {"message": "一時的に読めません"}),
        (200, DONE),
    ])
    page.locator(".lo-form [data-go]").click()
    see_toast(page, "移動の進み具合を確かめられませんでした", error=True)
    expect(page.locator("#lo-progress")).to_contain_text("3 秒後にもう一度確かめます")
    expect(page.locator("#bp-result")).to_contain_text("2 件移しました", timeout=15000)


def titled(path: str) -> str:
    """A CSS selector for the path shown with this title (a backslash is an escape in CSS)."""
    return '.path[title="' + path.replace("\\", "\\\\") + '"]'


def test_a_skipped_folder_is_put_back(page):
    open_page(page, "/pre/leftovers")
    first = page.locator("fieldset.lo-row").first
    path = first.locator(".lo-head .path").get_attribute("title")
    first.locator("[data-skip]").click()
    expect(page.locator("#bp-result")).to_contain_text("1 フォルダを見送りました")
    expect(page.locator("fieldset.lo-row .lo-head " + titled(path))).to_have_count(0)
    open_page(page, "/pre/leftovers/skipped")
    row = page.locator(".bp-rows > li").filter(has=page.locator(titled(path)))
    unskips = Posts(page, r"/pre/leftovers/unskip$")
    row.locator("[data-unskip]").click()
    expect(page.locator(".bp-rows > li").filter(has=page.locator(titled(path)))).to_have_count(0)
    assert len(unskips) == 1
    open_page(page, "/pre/leftovers")
    expect(page.locator("fieldset.lo-row .lo-head " + titled(path))).to_have_count(1)


def test_a_refused_put_back_keeps_the_button(page):
    page.watched.allowed.append("409")
    open_page(page, "/pre/leftovers")
    page.locator("fieldset.lo-row").first.locator("[data-skip]").click()
    expect(page.locator("#bp-result")).to_contain_text("1 フォルダを見送りました")
    open_page(page, "/pre/leftovers/skipped")
    Posts(page, r"/pre/leftovers/unskip$", reply=answer(409, {"message": "もう戻せません"}))
    b = page.locator(".bp-rows [data-unskip]").first
    b.click()
    see_toast(page, "もう戻せません", error=True)
    expect(b).to_be_enabled()
