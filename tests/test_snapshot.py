from __future__ import annotations

import json
import logging
import ssl
import time
from datetime import datetime, timedelta, UTC

import pytest

from pmm.config import Settings, SnapshotSettings
from pmm.move.snapshot import RpcError, SnapshotChecker, WebsocketTransport

NOW = datetime(2026, 11, 6, 12, 0, 0, tzinfo=UTC)
KEY = "1-SECRETKEYVALUE-abcdef"
CANDIDATES = ["zfs.resource.snapshot.query", "pool.snapshot.query", "zfs.snapshot.query"]


def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def snap(name: str, when: datetime) -> dict:
    return {"name": name, "properties": {"creation": {"parsed": {"$date": ms(when)}}}}


class FakeTransport:
    def __init__(self, methods=None, snaps=None, login=True, raises=None, query_raises=None):
        self.methods = methods if methods is not None else {CANDIDATES[0]: {}}
        self.snaps = snaps if snaps is not None else {}
        self.login = login
        self.raises = raises
        self.query_raises = query_raises
        self.calls: list[tuple[str, list]] = []
        self.closed = False

    def call(self, method, params):
        self.calls.append((method, params))
        if method == "auth.login_with_api_key":
            if self.raises is not None:
                raise self.raises
            return self.login
        if method == "core.get_methods":
            return self.methods
        if self.query_raises is not None:
            raise self.query_raises
        ds = params[0][0][2]
        return self.snaps.get(ds, [])

    def close(self):
        self.closed = True


@pytest.fixture
def keyfile(tmp_path):
    p = tmp_path / "key.txt"
    p.write_text(KEY + "\n", encoding="utf-8")
    return p


def make(keyfile, transport, datasets=("tank/a",), **kw):
    s = Settings(
        roots=(),
        snapshot=SnapshotSettings(
            host="nas.local", api_key_file=str(keyfile), datasets=tuple(datasets), **kw
        ),
    )
    return SnapshotChecker(s, transport=transport)


def test_ok_when_recent_snapshot(keyfile):
    t = FakeTransport(snaps={"tank/a": [
        snap("tank/a@old", NOW - timedelta(hours=5)),
        snap("tank/a@new", NOW - timedelta(minutes=10)),
    ]})
    st = make(keyfile, t).check(NOW)
    assert st.ok
    assert st.newest_name == "tank/a@new"
    assert st.newest_time == NOW - timedelta(minutes=10)
    assert st.newest_time.tzinfo is not None
    assert t.calls[0] == ("auth.login_with_api_key", [KEY])
    assert t.calls[2] == (CANDIDATES[0], [[["dataset", "=", "tank/a"]]])


def test_fail_when_older_than_60_minutes(keyfile):
    t = FakeTransport(snaps={"tank/a": [snap("tank/a@x", NOW - timedelta(minutes=61))]})
    st = make(keyfile, t).check(NOW)
    assert not st.ok
    assert st.message


def test_every_dataset_needs_a_fresh_snapshot(keyfile):
    t = FakeTransport(snaps={
        "tank/a": [snap("tank/a@x", NOW - timedelta(minutes=1))],
        "tank/b": [snap("tank/b@x", NOW - timedelta(hours=3))],
    })
    assert not make(keyfile, t, datasets=("tank/a", "tank/b")).check(NOW).ok


def test_no_snapshots_for_dataset_fails(keyfile):
    assert not make(keyfile, FakeTransport()).check(NOW).ok


@pytest.mark.parametrize("name", CANDIDATES)
def test_picks_available_method_name(keyfile, name):
    t = FakeTransport(methods={name: {}, "other.thing": {}},
                      snaps={"tank/a": [snap("tank/a@x", NOW)]})
    assert make(keyfile, t).check(NOW).ok
    assert t.calls[2][0] == name


def test_picks_first_candidate_in_order(keyfile):
    t = FakeTransport(methods={CANDIDATES[2]: {}, CANDIDATES[1]: {}},
                      snaps={"tank/a": [snap("tank/a@x", NOW)]})
    make(keyfile, t).check(NOW)
    assert t.calls[2][0] == CANDIDATES[1]


def test_get_methods_list_form(keyfile):
    t = FakeTransport(methods=["a.b", CANDIDATES[2]],
                      snaps={"tank/a": [snap("tank/a@x", NOW)]})
    assert make(keyfile, t).check(NOW).ok
    assert t.calls[2][0] == CANDIDATES[2]


def test_fail_when_no_snapshot_method(keyfile):
    t = FakeTransport(methods={"core.ping": {}})
    st = make(keyfile, t).check(NOW)
    assert not st.ok
    assert len(t.calls) == 2


@pytest.mark.parametrize("login", [False, None])
def test_fail_on_auth_error(keyfile, login):
    st = make(keyfile, FakeTransport(login=login)).check(NOW)
    assert not st.ok
    assert "認証" in st.message


def test_fail_on_auth_exception(keyfile):
    st = make(keyfile, FakeTransport(raises=RpcError("denied"))).check(NOW)
    assert not st.ok
    assert "認証" in st.message


def test_fail_closed_when_creation_unreadable(keyfile):
    bad = [
        {"name": "tank/a@x", "properties": {}},
        {"name": "tank/a@y", "properties": {"creation": {"rawvalue": "garbage"}}},
        {"name": "tank/a@z", "createtxg": "12345"},  # createtxg is not a time
        {"name": "tank/a@w"},
    ]
    st = make(keyfile, FakeTransport(snaps={"tank/a": bad})).check(NOW)
    assert not st.ok
    assert "確認できない" in st.message


def test_rawvalue_string_seconds(keyfile):
    sec = int((NOW - timedelta(minutes=5)).timestamp())
    s = {"name": "tank/a@r", "properties": {"creation": {"rawvalue": str(sec)}}}
    st = make(keyfile, FakeTransport(snaps={"tank/a": [s]})).check(NOW)
    assert st.ok and st.newest_time == NOW - timedelta(minutes=5)


def test_top_level_creation_seconds(keyfile):
    sec = int((NOW - timedelta(minutes=5)).timestamp())
    s = {"name": "tank/a@c", "creation": sec, "createtxg": 99}
    assert make(keyfile, FakeTransport(snaps={"tank/a": [s]})).check(NOW).ok


def test_future_timestamp_is_unreadable(keyfile):
    t = FakeTransport(snaps={"tank/a": [snap("tank/a@f", NOW + timedelta(hours=2))]})
    st = make(keyfile, t).check(NOW)
    assert not st.ok
    assert "確認できない" in st.message


def test_small_clock_skew_is_tolerated(keyfile):
    t = FakeTransport(snaps={"tank/a": [snap("tank/a@f", NOW + timedelta(minutes=2))]})
    assert make(keyfile, t).check(NOW).ok


@pytest.mark.parametrize("kw", [{"host": ""}, {"api_key_file": ""}, {"datasets": ()}])
def test_unset_settings_fail_closed_without_network(keyfile, kw, monkeypatch):
    import pmm.move.snapshot as m
    monkeypatch.setattr(m, "WebsocketTransport",
                        lambda *a, **k: pytest.fail("must not build a transport"))
    base = dict(host="nas.local", api_key_file=str(keyfile), datasets=("tank/a",))
    base.update(kw)
    s = Settings(roots=(), snapshot=SnapshotSettings(**base))
    st = SnapshotChecker(s).check(NOW)
    assert not st.ok and st.message


def test_missing_key_file_fails_closed(tmp_path):
    st = make(tmp_path / "nope.txt", FakeTransport()).check(NOW)
    assert not st.ok


def test_exception_fails_closed(keyfile):
    st = make(keyfile, FakeTransport(query_raises=TimeoutError("slow"))).check(NOW)
    assert not st.ok
    assert "TimeoutError" in st.message


def test_api_key_not_in_message(keyfile):
    cases = [
        FakeTransport(login=False),
        FakeTransport(raises=RpcError(f"bad key {KEY}")),
        FakeTransport(query_raises=ConnectionError(f"failed with {KEY} in url")),
        FakeTransport(methods={}),
        FakeTransport(snaps={"tank/a": [snap("tank/a@x", NOW - timedelta(hours=9))]}),
        FakeTransport(snaps={"tank/a": [snap("tank/a@x", NOW)]}),
    ]
    for t in cases:
        st = make(keyfile, t).check(NOW)
        assert KEY not in st.message
        assert KEY not in repr(st)


def test_api_key_not_in_logs(keyfile, caplog):
    caplog.set_level("DEBUG")
    make(keyfile, FakeTransport(raises=RpcError(f"x {KEY}"))).check(NOW)
    assert KEY not in caplog.text


def test_newest_is_across_datasets(keyfile):
    t = FakeTransport(snaps={
        "tank/a": [snap("tank/a@1", NOW - timedelta(minutes=30))],
        "tank/b": [snap("tank/b@1", NOW - timedelta(minutes=2))],
    })
    st = make(keyfile, t, datasets=("tank/a", "tank/b")).check(NOW)
    assert st.ok and st.newest_name == "tank/b@1"


def test_builds_wss_transport_and_closes_it(keyfile, monkeypatch):
    built = FakeTransport(snaps={"tank/a": [snap("tank/a@x", NOW)]})
    import pmm.move.snapshot as m
    seen = {}

    def fake_ws(url, ca_file, cert_sha256=""):
        seen["url"] = url
        return built

    monkeypatch.setattr(m, "WebsocketTransport", fake_ws)
    s = Settings(roots=(), snapshot=SnapshotSettings(
        host="nas.local", api_key_file=str(keyfile), datasets=("tank/a",)))
    assert SnapshotChecker(s).check(NOW).ok
    assert seen["url"] == "wss://nas.local/api/current"
    assert built.closed


@pytest.mark.parametrize("url", [
    "ws://nas.local/api/current", "http://x/api", "https://x", "nas.local", "",
])
def test_rejects_non_wss_scheme(url, monkeypatch):
    import pmm.move.snapshot as m
    monkeypatch.setattr(m, "_connect", lambda *a, **k: pytest.fail("connected"))
    with pytest.raises(ValueError):
        WebsocketTransport(url, "")


class FakeWs:
    def __init__(self, replies):
        self.sent = []
        self.replies = replies
        self.closed = False

    def send(self, data):
        self.sent.append(json.loads(data))

    def recv(self, timeout=None):
        r = self.replies.pop(0)
        return r(self.sent[-1]) if callable(r) else json.dumps(r)

    def close(self):
        self.closed = True


def test_websocket_transport_jsonrpc(monkeypatch):
    import pmm.move.snapshot as m
    ws = FakeWs([
        {"jsonrpc": "2.0", "method": "notify", "params": {}},  # notification, no id
        lambda req: json.dumps({"jsonrpc": "2.0", "id": 999, "result": "stale"}),
        lambda req: json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": [1]}),
        lambda req: json.dumps({"jsonrpc": "2.0", "id": req["id"], "error": {"message": "nope"}}),
    ])
    cap = {}

    def fake_connect(url, ssl_context, open_timeout, **kw):
        cap.update(url=url, ctx=ssl_context, kw=kw)
        return ws

    monkeypatch.setattr(m, "_connect", fake_connect)
    with WebsocketTransport("wss://nas.local/api/current", "") as t:
        assert t.call("a.b", [1]) == [1]
        with pytest.raises(RpcError):
            t.call("c.d", [])
    assert ws.sent[0] == {"jsonrpc": "2.0", "id": 1, "method": "a.b", "params": [1]}
    assert ws.sent[1]["id"] == 2
    assert ws.closed
    assert cap["ctx"].verify_mode == ssl.CERT_REQUIRED and cap["ctx"].check_hostname
    assert cap["kw"]["max_size"] is None or cap["kw"]["max_size"] >= 64 * 2**20
    lg = cap["kw"]["logger"]
    assert not lg.isEnabledFor(logging.DEBUG)


def _fake_conn(monkeypatch, ws):
    import pmm.move.snapshot as m
    monkeypatch.setattr(m, "_connect", lambda url, ctx, open_timeout, **kw: ws)


def test_call_has_overall_deadline(monkeypatch):
    import pmm.move.snapshot as m
    ws = FakeWs([{"jsonrpc": "2.0", "method": "n"}] * 50)
    _fake_conn(monkeypatch, ws)
    monkeypatch.setattr(m, "_CALL_TIMEOUT", 0.05)
    orig = ws.recv

    def slow(timeout=None):
        time.sleep(0.02)
        return orig(timeout)

    ws.recv = slow
    t = WebsocketTransport("wss://nas.local/api/current", "")
    with pytest.raises(TimeoutError):
        t.call("a.b", [])


def test_rpc_error_without_message_uses_dict(monkeypatch):
    ws = FakeWs([lambda req: json.dumps(
        {"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32000, "data": "boom"}})])
    _fake_conn(monkeypatch, ws)
    t = WebsocketTransport("wss://nas.local/api/current", "")
    with pytest.raises(RpcError, match="boom"):
        t.call("a.b", [])


def test_snapshots_of_other_dataset_do_not_count(keyfile):
    # server ignores the filter and returns tank/a's fresh snapshot for every query
    class Ignoring(FakeTransport):
        def call(self, method, params):
            r = super().call(method, params)
            if method == CANDIDATES[0]:
                return [{**snap("tank/a@new", NOW), "dataset": "tank/a"}]
            return r

    t = Ignoring()
    assert not make(keyfile, t, datasets=("tank/b",)).check(NOW).ok
    assert make(keyfile, Ignoring(), datasets=("tank/a",)).check(NOW).ok


def test_dataset_match_by_name_prefix(keyfile):
    t = FakeTransport(snaps={"tank/b": [snap("tank/ab@x", NOW), snap("tank/b/child@x", NOW)]})
    assert not make(keyfile, t, datasets=("tank/b",)).check(NOW).ok
    t = FakeTransport(snaps={"tank/b": [snap("tank/b@x", NOW)]})
    assert make(keyfile, t, datasets=("tank/b",)).check(NOW).ok


# --- certificate fingerprint pinning (TrueNAS' factory certificate is self-signed for "localhost")

_DER = b"fake certificate bytes"
_PIN = __import__("hashlib").sha256(_DER).hexdigest()


class _PeerSocket:
    def __init__(self, der):
        self.der = der

    def getpeercert(self, binary_form=False):
        assert binary_form
        return self.der


def _pinned_ws(monkeypatch, der):
    import pmm.move.snapshot as m
    ws = FakeWs([lambda req: json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": True})])
    ws.socket = _PeerSocket(der)
    cap = {}

    def fake_connect(url, ssl_context, open_timeout, **kw):
        cap["ctx"] = ssl_context
        return ws

    monkeypatch.setattr(m, "_connect", fake_connect)
    return ws, cap


def test_pinned_certificate_is_accepted_without_ca_or_name_check(monkeypatch):
    import ssl
    ws, cap = _pinned_ws(monkeypatch, _DER)
    pin = ":".join(_PIN[i:i + 2] for i in range(0, 64, 2)).upper()  # as TrueNAS / openssl print it
    with WebsocketTransport("wss://nas.local/api/current", "", cert_sha256=pin) as t:
        assert t.call("auth.login_with_api_key", ["k"]) is True
    assert cap["ctx"].check_hostname is False and cap["ctx"].verify_mode == ssl.CERT_NONE
    assert cap["ctx"].minimum_version >= ssl.TLSVersion.TLSv1_2
    assert cap["ctx"].options & ssl.OP_NO_RENEGOTIATION


def test_wrong_certificate_stops_before_anything_is_sent(monkeypatch):
    import pmm.move.snapshot as m
    ws, _ = _pinned_ws(monkeypatch, b"another certificate")
    with pytest.raises(m.CertificateMismatch, match="指紋"):
        WebsocketTransport("wss://nas.local/api/current", "", cert_sha256=_PIN)
    assert ws.sent == [] and ws.closed  # the API key never left the PC


def test_checker_passes_the_pin_and_reports_a_mismatch(keyfile, monkeypatch):
    ws, _ = _pinned_ws(monkeypatch, b"another certificate")
    s = Settings(roots=(), snapshot=SnapshotSettings(
        host="nas.local", api_key_file=str(keyfile), datasets=("tank/a",), cert_sha256=_PIN))
    st = SnapshotChecker(s).check(NOW)
    assert not st.ok and "指紋" in st.message and ws.sent == []


@pytest.mark.parametrize("bad", ["abc", "zz" * 32, _PIN[:-2]])
def test_malformed_pin_is_rejected_when_loading(tmp_path, bad):
    from pmm.config import load_settings
    p = tmp_path / "c.toml"
    p.write_text(
        "[[roots]]\nname='R'\npath='" + str(tmp_path).replace("\\", "/") + "'\nkind='person'\n"
        f"[snapshot]\ncert_sha256='{bad}'\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cert_sha256"):
        load_settings(p)


def test_pin_and_ca_file_together_are_rejected(tmp_path):
    from pmm.config import load_settings
    p = tmp_path / "c.toml"
    p.write_text(
        "[[roots]]\nname='R'\npath='" + str(tmp_path).replace("\\", "/") + "'\nkind='person'\n"
        f"[snapshot]\ncert_sha256='{_PIN}'\nca_file='x.pem'\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cert_sha256"):
        load_settings(p)
