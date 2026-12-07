"""The screens that once showed their failures each in a way of their own (the move screens, the search, Pre by
person) now show them as the error toast, and ask before a hard step with the one confirm dialog."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from helpers import Posts, answer, open_page, see_toast

SAID = "テストのためにサーバーが断りました"


@pytest.fixture
def refused(page):
    page.watched.allowed.extend(["Failed to load resource", "net::ERR_CONNECTION_REFUSED"])
    return page


def test_move_plan_error(refused):
    page = refused
    open_page(page, "/moves/preview?kind=dup_retreat")
    Posts(page, r"/moves/plan$", reply=answer(500, {"message": SAID}))
    page.locator("#plan").click()
    see_toast(page, "予定を作れませんでした: " + SAID, error=True)
    expect(page.locator("#plan")).to_be_enabled()


def test_person_move_plan_error(refused):
    page = refused
    open_page(page, "/moves/preview?kind=person_move&unknown=1")
    posts = Posts(page, r"/moves/plan$", reply=answer(500, {"message": SAID}))
    page.locator("[data-plan-unknown]").click()
    see_toast(page, "予定を作れませんでした: " + SAID, error=True)
    page.locator("[data-plan-unknown]").click()  # enabled again
    see_toast(page, SAID, error=True)
    assert len(posts) == 2


def test_empty_folders_ask_first(refused):
    page = refused
    open_page(page, "/moves/empty-folders")
    page.locator("input[data-pick]").first.check()
    posts = Posts(page, r"/moves/empty-folders$", reply=answer(500, {"message": SAID}))
    page.locator("#clean").click()
    dialog = page.locator("dialog.confirm[open]")
    expect(dialog).to_contain_text("選んだ 1 か所の")
    dialog.get_by_role("button", name="やめる").click()
    expect(dialog).to_have_count(0)
    assert len(posts) == 0
    page.locator("#clean").click()
    page.locator("dialog.confirm[open]").get_by_role("button", name="続ける").click()
    see_toast(page, "消せませんでした: " + SAID, error=True)
    assert len(posts) == 1


def test_search_error(refused):
    page = refused
    open_page(page, "/search")
    posts = Posts(page, r"/search$", reply=answer(503, {"message": SAID}))
    page.set_input_files("#pick", {"name": "q.png", "mimeType": "image/png", "buffer": b"\x89PNG not really"})
    see_toast(page, "調べられませんでした: " + SAID, error=True)
    assert posts.bodies == [{"raw": len(b"\x89PNG not really")}]  # the file itself, not JSON
    expect(page.locator("#busy")).to_be_hidden()


def test_search_finds_the_demo_people(page):
    """The upload goes through pmmPost as the raw file; the fake face model answers with two demo people."""
    import struct
    import zlib

    w, h = 40, 30
    raw = b"".join(b"\x00" + b"\x80\x80\x80" * w for _ in range(h))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    open_page(page, "/search")
    page.set_input_files("#pick", {"name": "q.png", "mimeType": "image/png", "buffer": png})
    expect(page.locator("#cands .cand").first).to_be_visible(timeout=30000)


def test_pre_by_person_error(refused):
    page = refused
    open_page(page, "/pre/by-person/sure?t=確実")
    Posts(page, r"/pre/by-person/plan$", reply=answer(500, {"message": SAID}))
    page.locator(".bp-sure [data-go]").click()
    see_toast(page, SAID + "（それまでに 0 フォルダは済んでいます）", error=True)
    expect(page.locator(".bp-sure [data-go]")).to_be_enabled()
