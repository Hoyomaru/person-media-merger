"""Z takes back the last answer on every screen that keeps an undo list, and says so on the page it returns to."""
from __future__ import annotations

import re

from playwright.sync_api import expect

from helpers import Posts, open_page, see_toast


def test_review_decide_then_undo(page):
    open_page(page, "/dups?lane=normal")
    gid = page.locator(".review").get_attribute("data-group-id")
    page.keyboard.press("Enter")
    see_toast(page, "目を残すと決めました")
    expect(page).to_have_url(re.compile(r"after=" + gid))
    page.keyboard.press("z")
    see_toast(page, "直前の決定を取り消し、前のグループにもどりました")
    expect(page).to_have_url(re.compile(r"group=" + gid))


def test_review_toast_button_undoes(page):
    open_page(page, "/dups?lane=normal")
    page.keyboard.press("ArrowRight")  # later
    see_toast(page, "あとで決めることにしました").get_by_role("button", name=re.compile("取り消す")).click()
    see_toast(page, "「あとで」を取り消し")


def test_people_decide_then_undo(page):
    open_page(page, "/people?lane=pairs")
    item = page.locator(".people").get_attribute("data-proposal")
    page.keyboard.press("Enter")
    see_toast(page, "同じ人にしました")
    page.keyboard.press("z")
    see_toast(page, "直前の判断を取り消しました")
    expect(page).to_have_url(re.compile(r"item=" + item))


def test_pre_match_decide_then_undo(page):
    open_page(page, "/pre/match")
    head = page.locator(".pre-match").get_attribute("data-head")
    page.keyboard.press("Enter")
    see_toast(page, "同じ人にしました")
    page.keyboard.press("z")
    see_toast(page, "直前の判断を取り消しました")
    expect(page).to_have_url(re.compile(r"item=" + head))


def test_tiles_decide_then_undo(page):
    for path, root in (("/pre", ".pre"), ("/pre/main", ".pre-main"), ("/pre/scene", ".pre-scene")):
        open_page(page, path)
        item = page.locator(root).get_attribute("data-item")
        posts = Posts(page, r"/undo$")
        page.keyboard.press("Enter")
        see_toast(page, "しました")
        page.keyboard.press("z")
        see_toast(page, "直前の判断を取り消しました")
        assert len(posts) == 1, path
        expect(page).to_have_url(re.compile(r"item=" + re.escape(item).replace("\\|", "(%7C|\\|)")))
        page.unroute("**/*")


def test_structure_assign_then_undo(page):
    open_page(page, "/structure")
    page.locator("[data-target]").first.click()
    page.locator(".srow").first.click()
    page.keyboard.press("Enter")
    see_toast(page, "1 人を入れました")
    page.keyboard.press("z")
    see_toast(page, "直前の割り当てを戻しました")


def test_lumps_correct_then_undo(page):
    open_page(page, "/lumps")
    page.keyboard.press("u")
    see_toast(page, "人物不明へ送りました")
    page.keyboard.press("z")
    see_toast(page, "取り消しました")


def test_unknown_rest_then_undo(page):
    open_page(page, "/moves/preview?kind=person_move&unknown=1")
    page.locator("[data-rest-token]").click()
    page.locator("dialog[open] button[value=ok]").click()
    see_toast(page, "件を人物不明にしました")
    expect(page.locator("#rest-result")).to_contain_text("取り消せます")
    page.keyboard.press("z")
    see_toast(page, "件を人物不明にしたのを取り消しました")


def test_nothing_to_undo(page):
    for path, said in (("/dups?lane=normal", "取り消せる操作はありません"), ("/people?lane=pairs", "取り消せる判断はありません"),
                       ("/pre/match", "取り消せる判断はありません"), ("/pre", "取り消せる判断はありません"),
                       ("/structure", "取り消せる割り当てはありません"), ("/lumps", "取り消せる直しはありません"),
                       ("/moves/preview?kind=person_move&unknown=1", "取り消せる「人物不明にする」はありません")):
        open_page(page, path)
        page.keyboard.press("z")
        see_toast(page, said)
