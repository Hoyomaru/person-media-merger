"""Small helpers shared by the browser tests."""
from __future__ import annotations

import json
import re

from playwright.sync_api import expect

TOAST = ".toasts .toast"


def open_page(page, path: str) -> None:
    page.goto(page.demo + path)
    page.wait_for_load_state("networkidle")


def see_toast(page, text: str, error: bool = False):
    """A toast holding `text` is shown (an error toast when error=True); returns its locator."""
    t = page.locator(TOAST + (".error" if error else ":not(.error)")).filter(has_text=text)
    expect(t.first).to_be_visible()
    return t.first


class Posts:
    """The POSTs whose path matches a regex: their JSON bodies, in order.

    hold=True keeps each one from the server until release() (to press a key again while the first is out);
    reply(route) answers them instead of the server (an error, an unreachable server).
    """

    def __init__(self, page, pattern: str, hold: bool = False, reply=None):
        self.bodies: list[dict] = []
        self.held = []
        self.hold, self.reply = hold, reply
        rx = re.compile(pattern)

        def handle(route):
            req = route.request
            if req.method != "POST" or not rx.search(req.url.split("?")[0]):
                route.fallback()
                return
            try:
                self.bodies.append(json.loads(req.post_data or "{}"))
            except ValueError:
                self.bodies.append({"raw": len(req.post_data_buffer or b"")})
            if self.hold:
                self.held.append(route)
            elif self.reply:
                self.reply(route)
            else:
                route.fallback()

        page.route("**/*", handle)

    def release(self) -> None:
        held, self.held, self.hold = self.held, [], False
        for r in held:
            if self.reply:
                self.reply(r)
            else:
                r.fallback()

    def __len__(self) -> int:
        return len(self.bodies)


def answer(status: int, body=None):
    """A reply for Posts: this status, with this JSON body (or an empty body)."""
    def reply(route):
        if body is None:
            route.fulfill(status=status, body="")
        else:
            route.fulfill(status=status, content_type="application/json", body=json.dumps(body, ensure_ascii=False))
    return reply


def unreachable(route):
    """A reply for Posts: the server is not reached."""
    route.abort("connectionrefused")
