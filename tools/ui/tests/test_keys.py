"""A key means the same on every screen (the Keys table in DESIGN.md): N is later, → moves inside the screen, V looks
large, + switches the zoom, F keeps this folder's person, T keeps the largest person. The keys these used to be on do
nothing now."""
from __future__ import annotations

import re

from playwright.sync_api import expect

from helpers import TOAST, Posts, open_page


def nothing_happens(page, key: str, url: str, posts: Posts) -> None:
    page.keyboard.press(key)
    page.wait_for_timeout(300)  # a key that did something would have navigated, posted or toasted by now
    assert page.url == url
    assert len(posts) == 0
    expect(page.locator(TOAST)).to_have_count(0)


def test_dups_n_is_later_and_the_right_arrow_is_not(page):
    open_page(page, "/dups?lane=normal")
    gid = page.locator(".review").get_attribute("data-group-id")
    nothing_happens(page, "ArrowRight", page.url, Posts(page, r"/dups/"))
    page.keyboard.press("n")
    expect(page).to_have_url(re.compile(r"after=" + gid))


def test_attention_plus_switches_the_zoom_and_f_does_not(page):
    open_page(page, "/dups?lane=attention")
    root = page.locator(".review.pair-view")
    expect(root).to_have_count(1)
    page.keyboard.press("f")
    expect(root).not_to_have_class(re.compile(r"\bz100\b"))
    page.keyboard.press("+")
    expect(root).to_have_class(re.compile(r"\bz100\b"))
    page.keyboard.press("+")
    expect(root).to_have_class(re.compile(r"\bz200\b"))


def test_list_n_is_later_and_h_is_not(page):
    open_page(page, "/dups?lane=normal&view=list")
    later = page.locator(".row-state").filter(has_text="「あとで」にしました")
    page.keyboard.press("h")
    page.keyboard.press("ArrowRight")
    page.wait_for_timeout(300)
    expect(later).to_have_count(0)
    page.keyboard.press("n")
    expect(later).to_have_count(1)
    expect(later).to_contain_text("N で戻す")
    page.keyboard.press("n")
    expect(later).to_have_count(0)


def test_people_n_is_later_and_the_right_arrow_is_not(page):
    open_page(page, "/people?lane=pairs")
    item = page.locator(".people").get_attribute("data-proposal")
    nothing_happens(page, "ArrowRight", page.url, Posts(page, r"/people/"))
    page.keyboard.press("n")
    expect(page).to_have_url(re.compile(r"after=" + item))


def test_people_mix_f_keeps_this_folders_person(page):
    open_page(page, "/people?lane=mix")
    expect(page.locator('[data-verdict="move"]')).to_have_count(1)  # the demo names a person here
    posts = Posts(page, r"/people/decide$", hold=True)
    page.keyboard.press("f")
    page.wait_for_timeout(300)
    assert [b["verdict"] for b in posts.bodies] == ["member"]


def test_pre_match_right_arrow_shows_the_next_candidate_and_n_is_later(page):
    open_page(page, "/pre/match")
    m = page.locator(".pre-match")
    expect(m).to_have_attribute("data-person", re.compile(r"."))  # a candidate is shown
    head, k = m.get_attribute("data-head"), int(m.get_attribute("data-k"))
    page.keyboard.press("ArrowRight")
    expect(page).to_have_url(re.compile(r"item=" + head + r"&k=" + str(k + 1)))
    page.keyboard.press("n")
    expect(page).to_have_url(re.compile(r"after=" + head))


def test_lumps_v_looks_large_and_enter_does_not(page):
    open_page(page, "/lumps")
    viewer = page.locator("dialog[data-viewer]")
    page.keyboard.press("Enter")
    page.wait_for_timeout(300)
    expect(viewer).not_to_be_visible()
    page.keyboard.press("v")
    expect(viewer).to_be_visible()
    page.keyboard.press("v")
    expect(viewer).not_to_be_visible()


def test_structure_main_t_keeps_the_largest_and_x_does_not(page):
    open_page(page, "/structure/main")
    btns = page.locator(".mainpick [data-person]")
    ratios = [(float(b.get_attribute("data-ratio")), int(b.get_attribute("data-person"))) for b in btns.all()]
    posts = Posts(page, r"/structure/main$", hold=True)
    nothing_happens(page, "x", page.url, posts)
    page.keyboard.press("t")
    page.wait_for_timeout(300)
    assert len(posts) == 1
    assert posts.bodies[0]["person_ids"] == [max(ratios)[1]]
