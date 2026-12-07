"""Pure-ASGI guard for the loopback review app (Host / session cookie / Origin / CSRF token)."""
from __future__ import annotations

import secrets
from urllib.parse import parse_qs

from starlette.responses import PlainTextResponse, Response

COOKIE_NAME = "pmm_session"
TOKEN_HEADER = "x-pmm-token"
_SAFE_METHODS = frozenset({"GET", "HEAD"})
# Only this app's own scripts, pictures and requests: a file name or folder name shown on a page can never run as
# a script or load something from elsewhere. Inline style attributes stay allowed (the pages size pictures with
# them); data: pictures are the grey square of a picture that cannot be read and the face crops of the search.
_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
).encode("ascii")


def _eq(a: str, b: str) -> bool:
    return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _cookie_values(headers: dict[str, list[str]], name: str) -> list[str]:
    out: list[str] = []
    for line in headers.get("cookie", []):
        for part in line.split(";"):
            k, sep, v = part.strip().partition("=")
            if sep and k == name:
                out.append(v)
    return out


class SecurityMiddleware:
    def __init__(self, app, token: str, port: int) -> None:
        self.app = app
        self.token = token
        self.hosts = frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})
        self.origins = frozenset({f"http://127.0.0.1:{port}", f"http://localhost:{port}"})

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":  # lifespan etc. must reach the app
            await self.app(scope, receive, send)
            return
        headers: dict[str, list[str]] = {}
        for k, v in scope["headers"]:
            headers.setdefault(k.decode("latin-1").lower(), []).append(v.decode("latin-1"))

        rejection = self._check(scope, headers)
        if rejection is not None:
            await self._send_wrapped(rejection, scope, receive, send)
            return
        if scope["path"] == "/open" and scope["method"] in _SAFE_METHODS:
            resp = Response(status_code=303, headers={"location": "/"})
            resp.set_cookie(COOKIE_NAME, self.token, httponly=True, samesite="strict", path="/")
            await self._send_wrapped(resp, scope, receive, send)
            return
        await self._send_wrapped(None, scope, receive, send)

    def _check(self, scope, headers) -> Response | None:
        hosts = headers.get("host", [])
        if len(hosts) != 1 or hosts[0].lower() not in self.hosts:
            return PlainTextResponse("misdirected request", status_code=421)
        method = scope["method"]
        if scope["path"] == "/open" and method in _SAFE_METHODS:
            q = parse_qs(scope.get("query_string", b"").decode("latin-1"))
            given = q.get("t", [])
            if len(given) == 1 and _eq(given[0], self.token):
                return None
            return PlainTextResponse("forbidden", status_code=403)
        if not any(_eq(v, self.token) for v in _cookie_values(headers, COOKIE_NAME)):
            return PlainTextResponse("forbidden", status_code=403)
        if method not in _SAFE_METHODS:
            origins = headers.get("origin", [])
            if len(origins) != 1 or origins[0].lower() not in self.origins:
                return PlainTextResponse("forbidden", status_code=403)
            tokens = headers.get(TOKEN_HEADER, [])
            if len(tokens) != 1 or not _eq(tokens[0], self.token):
                return PlainTextResponse("forbidden", status_code=403)
        return None

    async def _send_wrapped(self, response, scope, receive, send) -> None:
        async def wrapped_send(message) -> None:
            if message["type"] == "http.response.start":
                hdrs = list(message.get("headers", []))
                names = {k.lower() for k, _ in hdrs}
                is_html = any(k.lower() == b"content-type" and v.lower().startswith(b"text/html") for k, v in hdrs)
                if is_html and b"cache-control" not in names:
                    hdrs.append((b"cache-control", b"no-store"))
                hdrs.append((b"x-frame-options", b"DENY"))
                hdrs.append((b"content-security-policy", _CSP))
                hdrs.append((b"x-content-type-options", b"nosniff"))  # a file is never read as a script by its content
                hdrs.append((b"referrer-policy", b"no-referrer"))  # the address (and the /open?t= token) stays here
                message = {**message, "headers": hdrs}
            await send(message)

        if response is not None:
            await response(scope, receive, wrapped_send)
        else:
            await self.app(scope, receive, wrapped_send)
