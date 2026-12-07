"""Enter answers once: a second Enter (or a held one) while the first answer is still out sends nothing more.
The same for Z: one undo request, however often it is pressed."""
from __future__ import annotations

import pytest

from helpers import Posts, open_page, see_toast

# (page, POST path the answer goes to, what the next page says)
ENTER = [
    ("/dups?lane=normal", r"/dups/\d+/decide$", "目を残すと決めました"),
    ("/people?lane=pairs", r"/people/decide$", "同じ人にしました"),
    ("/pre/match", r"/pre/match/decide$", "同じ人にしました"),
    ("/pre", r"/pre/decide$", "同じ人にしました"),
    ("/pre/main", r"/pre/main/decide$", "この人物にしました"),
    ("/pre/scene", r"/pre/scene/decide$", "にしました"),  # the first one starts with nothing ticked
]


@pytest.mark.parametrize(("path", "post", "said"), ENTER, ids=[e[0] for e in ENTER])
def test_enter_answers_once(page, path, post, said):
    open_page(page, path)
    posts = Posts(page, post, hold=True)
    page.keyboard.press("Enter")
    page.keyboard.press("Enter")
    page.keyboard.down("Enter")  # held: the browser repeats it
    page.keyboard.down("Enter")
    page.keyboard.up("Enter")
    page.wait_for_timeout(200)
    assert len(posts) == 1
    posts.release()
    see_toast(page, said)
    assert len(posts) == 1


def test_structure_enter_assigns_once(page):
    open_page(page, "/structure")
    page.locator("[data-target]").first.click()
    page.locator(".srow").first.click()
    posts = Posts(page, r"/structure/assign$", hold=True)
    page.keyboard.press("Enter")
    page.keyboard.press("Enter")
    page.wait_for_timeout(200)
    assert len(posts) == 1
    posts.release()
    see_toast(page, "1 人を入れました")


def test_undo_sent_once(page):
    open_page(page, "/pre/match")
    page.keyboard.press("Enter")
    see_toast(page, "同じ人にしました")
    posts = Posts(page, r"/pre/match/undo$", hold=True)
    page.keyboard.press("z")
    page.keyboard.press("z")
    page.locator(".toasts .toast button", has_text="取り消す").first.click()
    page.wait_for_timeout(200)
    assert len(posts) == 1
    posts.release()
    see_toast(page, "直前の判断を取り消しました")
    assert len(posts) == 1


def test_click_and_enter_answer_once(page):
    """The answer button and Enter share the one request."""
    open_page(page, "/people?lane=pairs")
    posts = Posts(page, r"/people/decide$", hold=True)
    page.locator('[data-verdict="same"]').first.click()
    page.keyboard.press("Enter")
    page.wait_for_timeout(200)
    assert len(posts) == 1
    posts.release()
    see_toast(page, "同じ人にしました")
