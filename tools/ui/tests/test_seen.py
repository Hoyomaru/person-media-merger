"""The list pages confirm only the rows the owner has seen (wholly on screen once): the duplicates list view and the
bulk "same person" page of the Pre match. Unseen rows are never sent; the next page starts at the first of them."""
from __future__ import annotations

import re

from playwright.sync_api import expect

from helpers import Posts, answer, open_page, see_toast

LIST = "/dups?lane=normal&view=list"


def seen_count(page) -> int:
    m = re.search(r"見た (\d+) ", page.locator("#decision").inner_text())
    return int(m.group(1)) if m else 0


def unseen_count(page) -> int:
    dt = page.locator("#tally dt", has_text="まだ見ていない")
    return int(dt.locator("xpath=following-sibling::dd[1]").inner_text())


def test_list_confirms_the_seen_groups_only(page):
    open_page(page, LIST)
    expect(page.locator("#decision")).to_contain_text("見た")
    n = seen_count(page)
    ids = page.locator("tbody.grp").evaluate_all("els => els.map(e => Number(e.dataset.groupId))")
    assert 0 < n < len(ids)
    assert unseen_count(page) == len(ids) - n
    first = page.locator(".list").get_attribute("data-from")
    posts = Posts(page, r"/dups/decide-page$")
    page.keyboard.press("Control+Enter")
    see_toast(page, f"{n} グループを確定しました。")
    assert [g["id"] for g in posts.bodies[0]["groups"]] == ids[:n]
    expect(page).to_have_url(re.compile(rf"from={ids[n]}"))
    page.keyboard.press("z")
    see_toast(page, f"このページで確定した {n} グループを取り消しました")
    expect(page).to_have_url(re.compile(rf"from={first}"))


def test_list_rows_become_seen_as_the_owner_moves_down(page):
    open_page(page, LIST)
    expect(page.locator("#decision")).to_contain_text("見た")
    before = seen_count(page)
    for _ in range(page.locator("tbody.grp").count()):
        page.keyboard.press("ArrowDown")
        page.wait_for_timeout(60)  # a frame or two: the screen is read as it is drawn
    expect(page.locator("#tally dd.unseen")).to_have_count(0)
    assert unseen_count(page) == 0 and seen_count(page) > before
    expect(page.locator("#why")).to_contain_text("そのまま残ります")


def test_list_not_duplicate_folds_the_group(page):
    open_page(page, LIST)
    gid = page.locator("tbody.grp").first.get_attribute("data-group-id")
    page.keyboard.press("x")
    see_toast(page, "重複ではないとしました")
    expect(page.locator(f'tbody.grp[data-group-id="{gid}"]')).to_have_class(re.compile("dismissed"))
    page.keyboard.press("z")
    see_toast(page, "「重複ではない」を取り消しました")
    expect(page.locator(f'tbody.grp[data-group-id="{gid}"]')).not_to_have_class(re.compile("dismissed"))


def test_list_refused_group_shows_its_reason_after_the_reload(page):
    open_page(page, LIST)
    expect(page.locator("#decision")).to_contain_text("見た")
    ids = page.locator("tbody.grp").evaluate_all("els => els.map(e => Number(e.dataset.groupId))")
    failed = [{"id": g, "message": "テストで断りました"} for g in ids]
    Posts(page, r"/dups/decide-page$", reply=answer(200, {"decided": [], "failed": failed}))
    page.keyboard.press("Control+Enter")
    see_toast(page, "グループは確定できませんでした", error=True)
    expect(page.locator("tbody.grp .row-state.err").first).to_contain_text("テストで断りました。確定しません")
    expect(page.locator("#tally dt", has_text="確定できない").locator("xpath=following-sibling::dd[1]")).not_to_have_text("0")


def test_bulk_confirms_the_seen_rows(page):
    open_page(page, "/pre/match/bulk")
    expect(page.locator("#decision")).to_have_text("見た 1 件を同じ人にする")
    row = int(page.locator("tbody.pb-row").first.get_attribute("data-id"))
    posts = Posts(page, r"/pre/match/decide-bulk$")
    page.keyboard.press("Control+Enter")
    see_toast(page, "1 件を同じ人にしました。")
    assert posts.bodies[0]["rows"] == [row]
    page.keyboard.press("z")
    see_toast(page, "直前の判断を取り消しました")
    expect(page).to_have_url(re.compile(rf"/pre/match/bulk\?from={row}"))


def test_bulk_unticked_row_is_not_sent(page):
    open_page(page, "/pre/match/bulk")
    page.locator("tbody.pb-row").first.click()  # a click on the row unticks it
    expect(page.locator("#decision")).to_have_text("同じ人にする行はありません")
    page.keyboard.press(" ")  # and Space ticks it again
    expect(page.locator("#decision")).to_have_text("見た 1 件を同じ人にする")
    page.keyboard.press(" ")
    posts = Posts(page, r"/decide-bulk$")
    page.keyboard.press("Control+Enter")
    page.wait_for_url(re.compile(r"after="))
    assert len(posts) == 0
