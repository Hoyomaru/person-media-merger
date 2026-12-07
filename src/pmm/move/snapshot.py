"""Snapshot status types and the TrueNAS freshness check (JSON-RPC 2.0 over wss).

The move executor refuses to run unless this says a recent snapshot exists, so every
failure path returns ok=False. The API key is never put into messages or logs.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import ssl
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, UTC
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

_OPEN_TIMEOUT = 10.0
_CALL_TIMEOUT = 30.0
# A dataset with many snapshots can exceed websockets' 1 MiB default and be closed (1009).
# The peer is the authenticated NAS, so allow large replies (64 MiB).
_MAX_MESSAGE_BYTES = 64 * 2**20
# Never let websockets log frames (the login frame carries the API key).
_WS_LOGGER = logging.getLogger("pmm.snapshot.ws")
_WS_LOGGER.setLevel(logging.WARNING)
_WS_LOGGER.propagate = False
_WS_LOGGER.addHandler(logging.NullHandler())
_FUTURE_SKEW = timedelta(minutes=5)
_METHOD_CANDIDATES = (
    "zfs.resource.snapshot.query",
    "pool.snapshot.query",
    "zfs.snapshot.query",
)


@dataclass
class SnapshotStatus:
    ok: bool
    newest_name: str | None
    newest_time: datetime | None
    message: str


class SnapshotCheckerProtocol(Protocol):
    def check(self, now: datetime | None = None) -> SnapshotStatus: ...


class SnapshotRequired(Exception):
    """Raised before anything is touched when no fresh, verified snapshot exists."""


class RpcError(Exception):
    """The server answered a JSON-RPC call with an error member."""


class CertificateMismatch(Exception):
    """The NAS presented a certificate other than the pinned one; nothing was sent."""


class RpcTransport(Protocol):
    def call(self, method: str, params: list) -> Any: ...


def _connect(url: str, ssl_context: ssl.SSLContext, open_timeout: float, **kwargs):
    from websockets.sync.client import connect

    return connect(url, ssl=ssl_context, open_timeout=open_timeout, **kwargs)


def _fingerprint(hexdigest: str) -> str:
    return ":".join(hexdigest[i:i + 2] for i in range(0, len(hexdigest), 2)).upper()


class WebsocketTransport:
    """Synchronous JSON-RPC 2.0 client. Only wss://, always with the certificate checked: by the CA store
    (or ca_file) and host name, or, with cert_sha256, by its exact fingerprint (self-signed certificates)."""

    def __init__(self, url: str, ca_file: str = "", cert_sha256: str = "") -> None:
        if urlsplit(url).scheme != "wss":
            raise ValueError("only wss:// URLs are allowed")
        cert_sha256 = "".join(cert_sha256.split()).replace(":", "").lower()
        if cert_sha256:
            # the pin replaces the CA and name checks, never the check itself: see below, before any send
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.options |= ssl.OP_NO_RENEGOTIATION  # the checked certificate stays the one in use
        else:
            ctx = ssl.create_default_context(cafile=ca_file or None)
        self._next_id = 0
        self._ws = _connect(url, ctx, _OPEN_TIMEOUT,
                            max_size=_MAX_MESSAGE_BYTES, logger=_WS_LOGGER)
        if cert_sha256:
            try:
                der = self._ws.socket.getpeercert(binary_form=True) or b""
            except Exception:  # noqa: BLE001 - no certificate: the pin check below fails closed
                der = b""
            got = hashlib.sha256(der).hexdigest()
            if not der or not hmac.compare_digest(got, cert_sha256):
                # drop the connection without sending anything more to an unverified peer
                getattr(self._ws, "close_socket", self._ws.close)()
                raise CertificateMismatch(
                    f"NAS の証明書の指紋が設定と違う (受け取った指紋 {_fingerprint(got) if der else 'なし'})")

    def call(self, method: str, params: list) -> Any:
        self._next_id += 1
        rid = self._next_id
        self._ws.send(json.dumps(
            {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}))
        deadline = time.monotonic() + _CALL_TIMEOUT  # overall, not per message
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"no reply to {method} within {_CALL_TIMEOUT:g}s")
            msg = json.loads(self._ws.recv(timeout=remaining))
            if not isinstance(msg, dict) or msg.get("id") != rid:
                continue  # notifications and stale replies
            if "error" in msg:
                err = msg["error"]
                text = err.get("message") if isinstance(err, dict) else None
                raise RpcError(str(text or err))
            return msg.get("result")

    def close(self) -> None:
        self._ws.close()

    def __enter__(self) -> WebsocketTransport:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _seconds_to_dt(v: Any) -> datetime | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        return datetime.fromtimestamp(float(v), tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _creation_time(item: dict) -> datetime | None:
    """Order: properties.creation.parsed.$date (ms) -> .rawvalue (s) -> top-level creation (s).

    `createtxg` is a transaction id, never a time, and is not consulted.
    """
    props = item.get("properties")
    creation = props.get("creation") if isinstance(props, dict) else None
    if isinstance(creation, dict):
        parsed = creation.get("parsed")
        if isinstance(parsed, dict):
            d = parsed.get("$date")
            if isinstance(d, (int, float)) and not isinstance(d, bool):
                t = _seconds_to_dt(d / 1000.0)
                if t is not None:
                    return t
        t = _seconds_to_dt(creation.get("rawvalue"))
        if t is not None:
            return t
    return _seconds_to_dt(item.get("creation"))


def _belongs(item: dict, ds: str) -> bool:
    d = item.get("dataset")
    if isinstance(d, str):
        return d == ds
    return any(isinstance(v, str) and v.startswith(ds + "@")
               for v in (item.get("name"), item.get("id")))


def _method_names(result: Any) -> set[str]:
    if isinstance(result, dict):
        return {k for k in result if isinstance(k, str)}
    names: set[str] = set()
    if isinstance(result, (list, tuple)):
        for x in result:
            if isinstance(x, str):
                names.add(x)
            elif isinstance(x, dict) and isinstance(x.get("name"), str):
                names.add(x["name"])
    return names


class SnapshotChecker:
    def __init__(self, settings, transport: RpcTransport | None = None) -> None:
        self._cfg = settings.snapshot
        self._transport = transport

    def check(self, now: datetime | None = None) -> SnapshotStatus:
        now = now or datetime.now(UTC)
        cfg = self._cfg
        if not cfg.host or not cfg.api_key_file or not cfg.datasets:
            return self._fail("config.toml に [snapshot] の設定がないため、スナップショットを確認できない")
        key = ""
        try:
            key = Path(cfg.api_key_file).read_text(encoding="utf-8").strip()
            if not key:
                return self._fail("APIキーが空: スナップショットを確認できない")
            transport = self._transport
            owned = transport is None
            if transport is None:
                transport = WebsocketTransport(f"wss://{cfg.host}/api/current", cfg.ca_file, cfg.cert_sha256)
            try:
                return self._run(transport, key, now)
            finally:
                if owned:
                    try:
                        transport.close()  # type: ignore[attr-defined]
                    except Exception:  # noqa: BLE001, S110 - closing a transport that already broke
                        pass
        except Exception as e:  # noqa: BLE001 - fail closed on anything
            return self._fail(f"確認できない: {type(e).__name__}: {e}", key)

    def _fail(self, message: str, key: str = "") -> SnapshotStatus:
        if key:
            message = message.replace(key, "***")
        log.warning("snapshot check failed: %s", message)
        return SnapshotStatus(False, None, None, message)

    def _run(self, t: RpcTransport, key: str, now: datetime) -> SnapshotStatus:
        cfg = self._cfg
        try:
            logged_in = t.call("auth.login_with_api_key", [key])
        except Exception:  # noqa: BLE001 - a failed login fails closed below
            logged_in = False
        if logged_in is not True:
            return self._fail("認証に失敗 (authentication failed)")

        available = _method_names(t.call("core.get_methods", []))
        method = next((m for m in _METHOD_CANDIDATES if m in available), None)
        if method is None:
            return self._fail("スナップショット照会の命令が見つからない")

        max_age = timedelta(minutes=cfg.max_age_minutes)
        newest: tuple[datetime, str] | None = None
        for ds in cfg.datasets:
            items = t.call(method, [[["dataset", "=", ds]]])
            best: tuple[datetime, str] | None = None
            for it in items if isinstance(items, list) else []:
                if not isinstance(it, dict):
                    continue
                if not _belongs(it, ds):
                    continue  # server ignored the filter: another dataset's snapshot
                when = _creation_time(it)
                if when is None or when > now + _FUTURE_SKEW:
                    continue  # unreadable or implausible: never counts as fresh
                name = str(it.get("name") or it.get("snapshot_name") or "")
                if best is None or when > best[0]:
                    best = (when, name)
            if best is None:
                return self._fail(f"{ds}: 作成日時が読めるスナップショットがなく確認できない")
            if now - best[0] > max_age:
                mins = int((now - best[0]).total_seconds() // 60)
                return self._fail(
                    f"{ds}: 最新のスナップショットが古い ({mins}分前、上限{cfg.max_age_minutes}分)。TrueNASで新しいスナップショットを取ってください")
            if newest is None or best[0] > newest[0]:
                newest = best
        assert newest is not None
        return SnapshotStatus(True, newest[1], newest[0], "スナップショットは最新")
