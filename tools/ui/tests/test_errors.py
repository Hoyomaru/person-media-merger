"""A failed request is shown as an error toast in words (the server's own message, or what happened and what to
do), and the screen can be used again: the same key sends again."""
from __future__ import annotations

import pytest

from helpers import Posts, answer, open_page, see_toast, unreachable

SERVER_SAID = "テストのためにサーバーが断りました"
UNREACHABLE = "確認画面のサーバーに接続できません"


@pytest.fixture
def refused(page):
    page.watched.allowed.extend(["Failed to load resource", "net::ERR_CONNECTION_REFUSED"])
    return page


@pytest.mark.parametrize(("reply", "said"), [
    (answer(409, {"message": SERVER_SAID}), SERVER_SAID),
    (answer(500), "サーバーでエラーが起きました"),
    (answer(403), "この画面は古くなっています"),
    (unreachable, UNREACHABLE),
], ids=["message", "500", "403", "unreachable"])
def test_review_error_then_again(refused, reply, said):
    page = refused
    open_page(page, "/dups?lane=normal")
    posts = Posts(page, r"/dups/\d+/decide$", reply=reply)
    page.keyboard.press("Enter")
    see_toast(page, said, error=True)
    page.keyboard.press("Enter")  # the answer was not saved: Enter tries again
    page.wait_for_timeout(300)
    assert len(posts) == 2


@pytest.mark.parametrize(("path", "post", "key"), [
    ("/people?lane=pairs", r"/people/decide$", "Enter"),
    ("/pre/match", r"/pre/match/decide$", "Enter"),
    ("/pre", r"/pre/decide$", "Enter"),
    ("/lumps", r"/lumps/unknown$", "u"),
    ("/pre/match/bulk", r"/decide-bulk$", "Control+Enter"),  # a 500 with {message} is not a partial save
    ("/dups?lane=normal&view=list", r"/dups/decide-page$", "Control+Enter"),
])
def test_answer_error_is_a_toast(refused, path, post, key):
    page = refused
    open_page(page, path)
    posts = Posts(page, post, reply=answer(500, {"message": SERVER_SAID}))
    page.keyboard.press(key)
    see_toast(page, SERVER_SAID, error=True)
    page.keyboard.press(key)
    page.wait_for_timeout(300)
    assert len(posts) == 2


def test_structure_error_is_a_toast(refused):
    page = refused
    open_page(page, "/structure")
    page.locator("[data-target]").first.click()
    page.locator(".srow").first.click()
    Posts(page, r"/structure/assign$", reply=answer(500, {"message": SERVER_SAID}))
    page.keyboard.press("Enter")
    see_toast(page, SERVER_SAID, error=True)


def test_undo_that_cannot_be_done_leaves_the_list(refused):
    """409: it would fail again, so it leaves the undo list; the next Z says there is nothing more."""
    page = refused
    open_page(page, "/pre/match")
    page.keyboard.press("Enter")
    see_toast(page, "同じ人にしました")
    Posts(page, r"/pre/match/undo$", reply=answer(409, {"message": SERVER_SAID}))
    page.keyboard.press("z")
    see_toast(page, "もう取り消せないので外しました", error=True)
    page.keyboard.press("z")
    see_toast(page, "取り消せる判断はありません")


def test_undo_not_reached_stays_on_the_list(refused):
    page = refused
    open_page(page, "/pre/match")
    page.keyboard.press("Enter")
    see_toast(page, "同じ人にしました")
    posts = Posts(page, r"/pre/match/undo$", reply=unreachable)
    page.keyboard.press("z")
    see_toast(page, "Z でもう一度取り消せます", error=True)
    posts.reply = None  # the server is back
    page.keyboard.press("z")
    see_toast(page, "直前の判断を取り消しました")


def test_error_toast_stays_until_closed(refused):
    page = refused
    open_page(page, "/dups?lane=normal")
    Posts(page, r"/dups/\d+/decide$", reply=answer(500, {"message": SERVER_SAID}))
    page.keyboard.press("Enter")
    t = see_toast(page, SERVER_SAID, error=True)
    page.wait_for_timeout(5500)  # an ordinary toast is gone by now
    assert t.is_visible()
    t.get_by_role("button", name="閉じる").click()
    assert not t.is_visible()
