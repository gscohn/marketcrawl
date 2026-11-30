"""Tests for the feed core: documents, paging, routing (no sockets)."""

from __future__ import annotations

import ast
import datetime
import json
import pathlib
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from sportscrawl import feedgen
from sportscrawl.feedgen import (
    FeedApp,
    did_document,
    describe,
    generator_record,
    make_cursor,
    merge_newest_first,
    parse_cursor,
)

FEED = "at://did:plc:exampleexampleexampleexa/app.bsky.feed.generator/demo"
SVC = "did:web:feed.example.com"


class FakeAdapter:
    def __init__(self, boom=False):
        self.boom = boom
        self.interest_calls = []
        self.post_calls = []

    def interests(self, viewer):
        self.interest_calls.append(viewer)
        if self.boom:
            raise RuntimeError("secret detail")
        return ["a", "b"]

    def posts_for(self, interests, cursor, limit):
        self.post_calls.append((interests, cursor, limit))
        return {"feed": [{"post": "at://x/app.bsky.feed.post/1"}], "cursor": None}


def _app(adapter=None, verifier=None):
    adapter = adapter or FakeAdapter()
    return FeedApp(SVC, [FEED], adapter, verifier or (lambda h: None), lambda: 0.0), adapter


def _get(app, path, headers=None):
    return app.handle("GET", path, headers or {})


def test_did_document_exact():
    assert did_document("feed.example.com") == {
        "@context": ["https://www.w3.org/ns/did/v1"],
        "id": SVC,
        "service": [{"id": "#bsky_fg", "type": "BskyFeedGenerator",
                     "serviceEndpoint": "https://feed.example.com"}],
    }
    app, _ = _app()
    assert _get(app, "/.well-known/did.json") == (200, did_document("feed.example.com"))


def test_describe_and_record():
    app, _ = _app()
    status, body = _get(app, "/xrpc/app.bsky.feed.describeFeedGenerator")
    assert status == 200 and body == describe(SVC, [FEED]) == {"did": SVC, "feeds": [{"uri": FEED}]}
    rec = generator_record(SVC, "Name", "Desc", datetime.datetime(2026, 1, 2, 3, 4, 5))
    assert rec["$type"] == "app.bsky.feed.generator" and rec["did"] == SVC
    assert rec["createdAt"].endswith("Z") and rec["createdAt"].startswith("2026-01-02T03:04:05")


def test_skeleton_errors():
    app, _ = _app()
    base = "/xrpc/app.bsky.feed.getFeedSkeleton"
    assert _get(app, base) == (400, {"error": "InvalidRequest", "message": "feed is required"})
    assert _get(app, base + "?feed=at://nope") == (
        400, {"error": "UnsupportedAlgorithm", "message": "Unsupported algorithm"})
    assert _get(app, base + "?feed=" + FEED + "&limit=abc")[0] == 400
    assert _get(app, base + "?feed=" + FEED + "&cursor=xyz") == (
        400, {"error": "InvalidRequest", "message": "malformed cursor"})


def test_limit_clamping_and_first_param():
    base = "/xrpc/app.bsky.feed.getFeedSkeleton?feed=" + FEED
    for suffix, want in (("", 30), ("&limit=0", 1), ("&limit=500", 100), ("&limit=7&limit=9", 7)):
        app, adapter = _app()
        assert _get(app, base + suffix)[0] == 200
        assert adapter.post_calls[0][2] == want


def test_skeleton_omits_null_cursor():
    app, _ = _app()
    status, body = _get(app, "/xrpc/app.bsky.feed.getFeedSkeleton?feed=" + FEED)
    assert status == 200 and "cursor" not in body and len(body["feed"]) == 1


def test_other_routes():
    app, _ = _app()
    assert _get(app, "/xrpc/app.bsky.feed.other")[0] == 501
    assert _get(app, "/nothing") == (404, {"error": "NotFound"})
    assert app.handle("POST", "/.well-known/did.json", {})[0] == 405


def test_adapter_failure_is_opaque():
    app, _ = _app(FakeAdapter(boom=True))
    status, body = _get(app, "/xrpc/app.bsky.feed.getFeedSkeleton?feed=" + FEED)
    assert status == 500 and body == {"error": "InternalServerError", "message": "internal error"}
    assert "secret" not in json.dumps(body)


def test_invalid_token_is_anonymous():
    app, adapter = _app(verifier=lambda h: None)
    status, _ = _get(app, "/xrpc/app.bsky.feed.getFeedSkeleton?feed=" + FEED,
                     {"Authorization": "Bearer junk"})
    assert status == 200 and adapter.interest_calls == [None]


def test_verified_and_raising_verifier():
    app, adapter = _app(verifier=lambda h: "did:plc:exampleexampleexampleexa")
    _get(app, "/xrpc/app.bsky.feed.getFeedSkeleton?feed=" + FEED, {"authorization": "Bearer x"})
    assert adapter.interest_calls == ["did:plc:exampleexampleexampleexa"]

    def boom(h):
        raise ValueError("x")

    app, adapter = _app(verifier=boom)
    assert _get(app, "/xrpc/app.bsky.feed.getFeedSkeleton?feed=" + FEED,
                {"Authorization": "Bearer x"})[0] == 200
    assert adapter.interest_calls == [None]


# ---------------------------------------------------------------- cursors

def _u(n):
    return "at://did:plc:exampleexampleexampleexa/app.bsky.feed.post/%d" % n


def test_cursor_round_trip_and_rejects():
    assert make_cursor(123, _u(1)) == "123::" + _u(1)
    assert parse_cursor(make_cursor(123, _u(1))) == (123, _u(1))
    for bad in ("", "xyz", "12::http://x", "a1::at://x", "::at://x", "12:at://x", "-1::at://x"):
        with pytest.raises(ValueError):
            parse_cursor(bad)


def test_merge_dedupes_orders_and_breaks_ties():
    items = [(5, _u(1)), (5, _u(2)), (9, _u(3)), (5, _u(1)), (1, _u(4))]
    page, cur = merge_newest_first(items, None, 10)
    assert page == [(9, _u(3)), (5, _u(2)), (5, _u(1)), (1, _u(4))] and cur is None
    page, cur = merge_newest_first(items, None, 2)
    assert page == [(9, _u(3)), (5, _u(2))] and cur == make_cursor(5, _u(2))
    page, cur = merge_newest_first(items, cur, 2)
    assert page == [(5, _u(1)), (1, _u(4))] and cur is None


def test_paging_covers_everything_once():
    items = [(100 - i // 2, _u(i)) for i in range(7)]  # includes equal times
    seen, cursor, pages = [], None, 0
    while True:
        page, cursor = merge_newest_first(items, cursor, 3)
        seen += page
        pages += 1
        if cursor is None:
            break
    assert pages == 3 and len(seen) == 7 and len({u for _, u in seen}) == 7
    assert merge_newest_first(items, None, 6)[1] is not None
    assert merge_newest_first(items[:6], None, 6)[1] is None


# --------------------------------------------------------------- isolation

def test_core_imports_stay_neutral():
    banned = ("market_", "yahoo", "edgar", "db", "repo", "commands")
    root = pathlib.Path(feedgen.__file__).parent
    for name in ("feedgen.py", "feedgen_auth.py"):
        tree = ast.parse((root / name).read_text())
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [(node.module or "")] + [a.name for a in node.names]
            for mod in mods:
                for part in mod.split("."):
                    assert not part.startswith(banned), (name, mod)


def test_core_has_no_stock_words():
    root = pathlib.Path(feedgen.__file__).parent
    for name in ("feedgen.py", "feedgen_auth.py"):
        text = (root / name).read_text().lower()
        for word in ("ticker", "stock", "cashtag", "nasdaq", "market"):
            assert word not in text, (name, word)


# ----------------------------------------------------------- real server

def test_http_server_round_trip():
    app, _ = _app()
    server = ThreadingHTTPServer(("127.0.0.1", 0), feedgen.make_http_handler(app))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = "http://127.0.0.1:%d/.well-known/did.json" % server.server_address[1]
        with urllib.request.urlopen(url, timeout=5) as resp:
            assert resp.headers["Content-Type"] == "application/json"
            assert json.loads(resp.read()) == did_document("feed.example.com")
    finally:
        server.shutdown()
        server.server_close()


def test_handler_hangs_up_on_idle_connections():
    handler = feedgen.make_http_handler(None)
    assert handler.timeout == feedgen.CONNECTION_TIMEOUT == 15
