"""The retreated files page (spec 2026-11-27-retreated): what 「確かめる」 answers is said, with the paths to look at
under their own heading. The check itself is answered here (no file of the demo is looked at)."""
from __future__ import annotations

from playwright.sync_api import expect

from helpers import Posts, answer, open_page

NO_KEEP = r"X:\未整理\_重複退避\a.jpg"
NOT_BACK = r"X:\未整理\_重複退避\b.jpg"


def test_the_check_says_each_kind_and_lists_the_paths_to_look_at(page):
    open_page(page, "/moves/retreated")
    row = page.locator("tbody[data-batch]").first
    Posts(page, r"/moves/retreated/\d+/check$", reply=answer(200, {
        "ok": 3, "no_keep": 1, "not_back": 2, "gone": 0, "unreachable": 0,
        "no_keep_paths": [NO_KEEP], "not_back_paths": [NOT_BACK]}))
    row.get_by_role("button", name="確かめる").click()
    said = row.locator("[data-check-result]")
    expect(said).to_contain_text("消してよさそう 3 件")
    expect(said).to_contain_text("残した側が見つからない 1 件")
    expect(said).to_contain_text("取り消しで戻せなかった 2 件")
    expect(said.locator("p.muted")).to_have_text(["残した側が見つからないもの", "取り消しで戻せなかったもの"])
    lists = said.locator("ul.folders")
    expect(lists).to_have_count(2)
    expect(lists.nth(0).locator("li")).to_have_text([NO_KEEP])
    expect(lists.nth(1).locator("li")).to_have_text([NOT_BACK, "ほか 1 件"])
