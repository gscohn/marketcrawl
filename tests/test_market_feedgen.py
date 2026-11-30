"""Tests for the stock side of the My tickers feed. No network: all fakes."""

from __future__ import annotations

import json
import logging
import pathlib
import sqlite3
import threading
import time

from sportscrawl import market_feedgen as mf
from sportscrawl.feedgen import FeedApp
from sportscrawl.feedgen_auth import DidDoc

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "bsky"
READER = "did:plc:exampleexampleexampleexa"
HOWTO = "at://did:plc:exampleexampleexampleexa/app.bsky.feed.post/3howto"


def _load(name):
    return json.loads((FIXTURES / name).read_text())


def _post(uri, indexed="2026-11-20T12:00:00.000Z", text="$NVDA up"):
    return {"uri": uri, "indexedAt": indexed, "record": {"text": text}}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeResolver:
    def __init__(self, pds="https://pds.example.com"):
        self.pds = pds
        self.calls = 0

    def resolve(self, did, force=False):
        self.calls += 1
        return DidDoc(did, "zQ3sexample", self.pds) if self.pds else None


class Fakes:
    """Counts every call so tests can say 'nothing was touched'."""

    def __init__(self, record=None, follows=None, posts=None):
        self.record = record
        self.follows = follows or []
        self.posts = posts or {}
        self.record_calls = []
        self.search_calls = []
        self.follow_calls = []

    def get_record(self, pds, did, collection, rkey):
        self.record_calls.append((pds, did, collection, rkey))
        return self.record

    def search(self, q, limit):
        self.search_calls.append((q, limit))
        value = self.posts.get(q, [])
        if isinstance(value, Exception):
            raise value
        return value

    def db_follows(self, did):
        self.follow_calls.append(did)
        return self.follows


def _feed(fakes, clock=None, howto=HOWTO, resolver=None):
    clock = clock or Clock()
    resolver = resolver or FakeResolver()
    return mf.MarketFeed(fakes.get_record, fakes.search, fakes.db_follows,
                         resolver, clock, howto), clock, resolver


def _calls(fakes):
    return len(fakes.record_calls) + len(fakes.search_calls) + len(fakes.follow_calls)


# --------------------------------------------------------------- AC7 pure


def test_parse_watchlist_fixture():
    symbols = mf.parse_watchlist(_load("watchlist_record.json"))
    assert len(symbols) == 20 and len(set(symbols)) == 20
    assert symbols[:4] == ["NVDA", "AAPL", "MSFT", "AMZN"]
    for bad in ("^GSPC", "BRK-B", "SHOP.TO", "NOT A SYMBOL!!", ""):
        assert bad not in symbols


def test_parse_watchlist_rejects():
    good = {"$type": mf.WATCHLIST_COLLECTION, "symbols": ["NVDA"]}
    assert mf.parse_watchlist(good) == ["NVDA"]
    assert mf.parse_watchlist(dict(good, **{"$type": "other.thing"})) is None
    assert mf.parse_watchlist({"$type": mf.WATCHLIST_COLLECTION}) is None
    assert mf.parse_watchlist(dict(good, symbols="NVDA")) is None
    assert mf.parse_watchlist(dict(good, symbols=["^GSPC", "BRK-B", 5, ""])) is None
    assert mf.parse_watchlist(None) is None and mf.parse_watchlist([]) is None


def test_only_first_hundred_entries_are_read():
    symbols = ["^GSPC"] * 100 + ["NVDA"]
    assert mf.parse_watchlist({"$type": mf.WATCHLIST_COLLECTION, "symbols": symbols}) is None


def test_keep_post_on_fixture():
    posts = _load("search_posts.json")["posts"]
    kept = {p["uri"].rsplit("/", 1)[1] for p in posts if mf.keep_post(p)}
    assert "3ccc" not in kept  # six cashtags
    assert "3ddd" not in kept  # labelled spam
    assert {"3aaa", "3bbb", "3eee"} <= kept  # five cashtags, and repeats count once


def test_post_items_drop_unreadable_posts():
    items = mf.post_items(_load("search_posts.json")["posts"])
    assert [uri.rsplit("/", 1)[1] for _, uri in items] == ["3aaa", "3bbb", "3eee"]
    assert items[0][0] == 1795176003500


def test_parse_indexed_at():
    assert mf.parse_indexed_at("2026-11-20T12:00:00Z") == 1795176000000
    assert mf.parse_indexed_at("2026-11-20T13:00:00.5+01:00") == 1795176000500
    assert mf.parse_indexed_at("yesterday") is None
    assert mf.parse_indexed_at(None) is None


# ---------------------------------------------------------- AC7 sources


def test_watchlist_comes_first_and_dm_is_not_read():
    fakes = Fakes(record=_load("watchlist_record.json"), follows=["TSLA"])
    feed, _, _ = _feed(fakes)
    source, symbols = feed.interests_with_source(READER)
    assert source == "watchlist" and symbols[0] == "NVDA"
    assert fakes.follow_calls == []
    assert fakes.record_calls[0] == (
        "https://pds.example.com", READER, mf.WATCHLIST_COLLECTION, "self")


def test_dm_follows_when_no_watchlist_filtered():
    fakes = Fakes(record=None, follows=["TSLA", "^GSPC", "BRK-B", "SHOP.TO"])
    feed, _, _ = _feed(fakes)
    assert feed.interests_with_source(READER) == ("dm", ["TSLA"])


def test_none_when_nothing_found():
    fakes = Fakes(record={"$type": "wrong"}, follows=[])
    feed, _, _ = _feed(fakes)
    assert feed.interests_with_source(READER) == ("none", [])
    assert feed.interests(READER) == []


def test_anonymous_touches_nothing():
    fakes = Fakes(record=_load("watchlist_record.json"), follows=["TSLA"])
    feed, _, resolver = _feed(fakes)
    assert feed.interests(None) == []
    assert _calls(fakes) == 0 and resolver.calls == 0


def test_dm_follows_capped_at_twenty():
    fakes = Fakes(follows=["A%s" % chr(65 + i) for i in range(25)])
    feed, _, _ = _feed(fakes)
    assert len(feed.interests_with_source(READER)[1]) == 20


def test_watchlist_cache_five_minutes_and_no_record_cached():
    fakes = Fakes(record=_load("watchlist_record.json"))
    feed, clock, _ = _feed(fakes)
    feed.interests(READER)
    clock.now += 299
    feed.interests(READER)
    assert len(fakes.record_calls) == 1
    clock.now += 2
    feed.interests(READER)
    assert len(fakes.record_calls) == 2
    # "no record" is remembered too
    empty = Fakes(record=None)
    feed2, clock2, _ = _feed(empty)
    feed2.interests(READER)
    feed2.interests(READER)
    assert len(empty.record_calls) == 1


def test_watchlist_failure_is_treated_as_no_record():
    def boom(*args):
        raise RuntimeError("detail")
    feed = mf.MarketFeed(boom, lambda q, n: [], lambda d: ["TSLA"], FakeResolver(), Clock(), None)
    assert feed.interests_with_source(READER) == ("dm", ["TSLA"])


def test_unresolvable_account_has_no_watchlist():
    fakes = Fakes(record=_load("watchlist_record.json"))
    feed, _, _ = _feed(fakes, resolver=FakeResolver(pds=None))
    assert feed.interests_with_source(READER) == ("none", [])
    assert fakes.record_calls == []


# ------------------------------------------------------------ AC7 posts


def test_search_cache_150_seconds():
    fakes = Fakes(posts={"$NVDA": [_post("at://x/app.bsky.feed.post/1")]})
    feed, clock, _ = _feed(fakes)
    feed.posts_for(["NVDA"], None, 10)
    clock.now += 149
    feed.posts_for(["NVDA"], None, 10)
    assert fakes.search_calls == [("$NVDA", mf.SEARCH_LIMIT)]
    clock.now += 2
    feed.posts_for(["NVDA"], None, 10)
    assert len(fakes.search_calls) == 2


def test_failed_search_uses_stale_or_skips():
    fakes = Fakes(posts={"$NVDA": [_post("at://x/app.bsky.feed.post/1")]})
    feed, clock, _ = _feed(fakes)
    feed.posts_for(["NVDA"], None, 10)
    fakes.posts["$NVDA"] = RuntimeError("down")
    fakes.posts["$AAPL"] = RuntimeError("down")
    clock.now += 1000
    result = feed.posts_for(["NVDA", "AAPL"], None, 10)
    assert [e["post"] for e in result["feed"]] == ["at://x/app.bsky.feed.post/1"]


def test_search_budget_per_minute():
    fakes = Fakes()
    feed, clock, _ = _feed(fakes)
    symbols = ["S%s" % chr(65 + i % 26) + chr(65 + i // 26) for i in range(mf.MAX_SEARCHES_PER_MINUTE + 5)]
    for i in range(0, len(symbols), 20):
        feed.posts_for(symbols[i:i + 20], None, 10)
    assert len(fakes.search_calls) == mf.MAX_SEARCHES_PER_MINUTE
    clock.now += 61
    feed.posts_for(symbols[-3:], None, 10)
    assert len(fakes.search_calls) > mf.MAX_SEARCHES_PER_MINUTE


def test_anonymous_first_page_has_howto_then_defaults():
    posts = {"$" + s: [_post("at://x/app.bsky.feed.post/%s" % s, "2026-11-20T12:00:0%d.000Z" % i,
                             "$%s up" % s)]
             for i, s in enumerate(mf.DEFAULT_SYMBOLS)}
    fakes = Fakes(posts=posts)
    feed, _, _ = _feed(fakes)
    result = feed.posts_for(feed.interests(None), None, 4)
    uris = [e["post"] for e in result["feed"]]
    assert uris[0] == HOWTO and len(uris) == 4  # the how-to counts toward the limit
    assert uris[1] == "at://x/app.bsky.feed.post/TSLA"  # newest default-symbol post
    assert sorted(q for q, _ in fakes.search_calls) == sorted("$" + s for s in mf.DEFAULT_SYMBOLS)
    # a later page has no how-to
    second = feed.posts_for([], result["cursor"], 4)
    assert HOWTO not in [e["post"] for e in second["feed"]]


def test_howto_ignored_when_invalid_or_for_readers_with_a_list():
    fakes = Fakes(posts={"$NVDA": [_post("at://x/app.bsky.feed.post/1")]})
    feed, _, _ = _feed(fakes, howto="https://not-an-at-uri")
    uris = [e["post"] for e in feed.posts_for([], None, 5)["feed"]]
    assert uris == ["at://x/app.bsky.feed.post/1"]  # the default list, no how-to
    feed2, _, _ = _feed(fakes)
    uris = [e["post"] for e in feed2.posts_for(["NVDA"], None, 5)["feed"]]
    assert uris == ["at://x/app.bsky.feed.post/1"]


def test_paging_through_symbol_results():
    posts = [_post("at://x/app.bsky.feed.post/%d" % i, "2026-11-20T12:00:%02d.000Z" % i)
             for i in range(7)]
    fakes = Fakes(posts={"$NVDA": posts})
    feed, _, _ = _feed(fakes)
    seen, cursor = [], None
    for _ in range(5):
        page = feed.posts_for(["NVDA"], cursor, 3)
        seen += [e["post"] for e in page["feed"]]
        cursor = page["cursor"]
        if cursor is None:
            break
    assert len(seen) == 7 and len(set(seen)) == 7


# ----------------------------------------------------------- AC7 follows

_SCHEMA = (ROOT / "migrations" / "001_initial.sql").read_text()


def _db():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    from sportscrawl.db import _statements
    for statement in _statements(_SCHEMA):
        connection.execute(statement)
    return connection


def _subscriber(connection, did, state, symbol):
    connection.execute("INSERT INTO subscribers (did, state, created_at) VALUES (?, ?, 'x')",
                       (did, state))
    connection.execute("INSERT INTO subs (did, kind, league, team_id) VALUES (?, 'ticker', ?, NULL)",
                       (did, "market/" + symbol))


def test_feed_follows_states():
    connection = _db()
    _subscriber(connection, "did:plc:exampleactive", "active", "ACT")
    _subscriber(connection, "did:plc:examplepaused", "paused", "PAU")
    _subscriber(connection, "did:plc:exampledeleted", "deleted", "DEL")
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("INSERT INTO subs (did, kind, league, team_id)"
                       " VALUES ('did:plc:exampleorphan', 'ticker', 'market/ORP', NULL)")
    assert mf.feed_follows(connection, "did:plc:exampleactive") == ["ACT"]
    assert mf.feed_follows(connection, "did:plc:examplepaused") == ["PAU"]
    assert mf.feed_follows(connection, "did:plc:exampledeleted") == []
    assert mf.feed_follows(connection, "did:plc:exampleorphan") == []
    assert mf.feed_follows(connection, "did:plc:exampleunknown") == []


# ---------------------------------------------------------------- AC8


def test_privacy_nothing_private_in_logs_or_errors(caplog):
    # Another test may have run logs.configure(), which stops records
    # reaching the root logger; listen on the package's own logger instead.
    package_log = logging.getLogger("sportscrawl")
    package_log.addHandler(caplog.handler)
    package_log.setLevel(logging.DEBUG)
    try:
        _privacy_body(caplog)
    finally:
        package_log.removeHandler(caplog.handler)


def _privacy_body(caplog):
    secret_symbol = "ZZQX"
    fakes = Fakes(follows=[secret_symbol, "NVDA"],
                  posts={"$ZZQX": RuntimeError("detail about " + secret_symbol),
                         "$NVDA": [_post("at://x/app.bsky.feed.post/1")]})
    feed, _, _ = _feed(fakes)
    app = FeedApp("did:web:feed.example.com", ["at://p/app.bsky.feed.generator/f"], feed,
                  lambda header: READER, Clock())
    status, body = app.handle(
        "GET", "/xrpc/app.bsky.feed.getFeedSkeleton?feed=at://p/app.bsky.feed.generator/f",
        {"Authorization": "Bearer x"})
    assert status == 200 and body["feed"]
    crash = FeedApp("did:web:feed.example.com", ["f"], mf.MarketFeed(
        fakes.get_record, fakes.search,
        lambda did: (_ for _ in ()).throw(RuntimeError(READER + secret_symbol)),
        FakeResolver(), Clock(), None), lambda header: READER, Clock())
    # a failing follows lookup is survivable; the reader just gets defaults
    assert crash.handle("GET", "/xrpc/app.bsky.feed.getFeedSkeleton?feed=f",
                        {"Authorization": "Bearer x"})[0] == 200
    text = " ".join(r.getMessage() for r in caplog.records) + json.dumps(body)
    assert caplog.records
    assert secret_symbol not in text and READER not in text and "detail" not in text
    assert "NVDA" not in " ".join(r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------- AC12


def test_lexicon_matches_code():
    lexicon = json.loads((ROOT / "lexicons" / "com.example.marketcrawl.watchlist.json").read_text())
    main = lexicon["defs"]["main"]
    props = main["record"]["properties"]
    assert lexicon["id"] == mf.WATCHLIST_COLLECTION
    assert main["type"] == "record" and main["key"] == "literal:self"
    assert main["record"]["required"] == ["symbols", "updatedAt"]
    assert props["symbols"]["maxLength"] == mf.MAX_TICKERS == 20
    assert props["updatedAt"]["format"] == "datetime"
    item_max = props["symbols"]["items"]["maxLength"]
    assert mf.SYMBOL.match("A" * item_max) and not mf.SYMBOL.match("A" * (item_max + 1))
    many = [chr(65 + i) + chr(65 + j) for i in range(5) for j in range(6)]
    assert len(mf.parse_watchlist({"$type": lexicon["id"], "symbols": many})) == 20
    assert mf.parse_watchlist({"$type": "x." + lexicon["id"], "symbols": many}) is None


# ---------------------------------------------------------------- AC13


class FakeTransport:
    """Pretends to be Bluesky. Records every request."""

    def __init__(self):
        self.requests = []
        self.lock = threading.Lock()

    def __call__(self, method, url, headers, payload, params=None):
        with self.lock:
            self.requests.append((method, url, dict(headers or {}), payload, params))
        if url.endswith("createSession"):
            return {"accessJwt": "not-a-real-token", "did": "did:plc:exampleexampleexampleexa"}
        return {"posts": [], "value": {"a": 1}, "did": "did:plc:exampleexampleexampleexa"}

    def logins(self):
        return [r for r in self.requests if r[1].endswith("createSession")]


def test_search_client_logs_in_once_and_goes_to_own_pds():
    transport = FakeTransport()
    client = mf.SearchClient("bot", "pw", transport=transport, pds="https://bot-pds.example.com")
    client.search_posts("$NVDA", 25)
    client.search_posts("$AAPL", 25)
    searches = [r for r in transport.requests if r[1].endswith("app.bsky.feed.searchPosts")]
    assert len(transport.logins()) == 1 and len(searches) == 2
    for method, url, headers, _, params in searches:
        assert url == "https://bot-pds.example.com/xrpc/app.bsky.feed.searchPosts"
        assert "atproto-proxy" not in headers
    assert searches[0][4] == {"q": "$NVDA", "sort": "latest", "limit": 25}


def test_search_client_threads_share_one_login():
    transport = FakeTransport()
    client = mf.SearchClient("bot", "pw", transport=transport, pds="https://bot-pds.example.com")
    gate = threading.Barrier(8)

    def work():
        gate.wait()
        client.search_posts("$NVDA", 5)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(transport.logins()) == 1
    assert len(transport.requests) == 9


def test_record_client_calls():
    transport = FakeTransport()
    client = mf.RecordClient("bot", "pw", transport=transport, pds="https://bot-pds.example.com")
    client.put_record("some.collection", "self", {"x": 1})
    client.delete_record("some.collection", "self")
    assert client.get_record("did:plc:exampleexampleexampleexa", "c", "self") == {"a": 1}
    assert client.resolve_handle("reader.example.com") == "did:plc:exampleexampleexampleexa"
    put = [r for r in transport.requests if r[1].endswith("putRecord")][0]
    assert put[3] == {"repo": "did:plc:exampleexampleexampleexa", "collection": "some.collection",
                      "rkey": "self", "record": {"x": 1}}
    assert any(r[1].endswith("deleteRecord") for r in transport.requests)


def test_public_get_record_reads_value_and_survives_errors():
    seen = []

    def fetch(url):
        seen.append(url)
        return {"value": {"k": 1}}

    assert mf.public_get_record("https://pds.example.com", "did:plc:examplex", "c.d", "self", fetch) == {"k": 1}
    assert seen[0].startswith("https://pds.example.com/xrpc/com.atproto.repo.getRecord?")

    def broken(url):
        raise mf.FetchError("bad status")

    assert mf.public_get_record("https://pds.example.com", "d", "c", "self", broken) is None


# ---------------------------------------------------------------- config


def test_feed_config():
    env = {"FEEDGEN_HOSTNAME": "feed.example.com", "FEEDGEN_PUBLISHER_DID": READER}
    config = mf.feed_config(env, "default.db")
    assert (config.bind_host, config.port, config.database) == ("127.0.0.1", 8090, "default.db")
    assert config.feed_uri == "at://%s/app.bsky.feed.generator/my-tickers" % READER
    assert config.service_did == "did:web:feed.example.com"
    for bad in ({}, {"FEEDGEN_HOSTNAME": "localhost", "FEEDGEN_PUBLISHER_DID": READER},
                {"FEEDGEN_HOSTNAME": "feed.example.com"},
                dict(env, FEEDGEN_PORT="abc"), dict(env, FEEDGEN_PORT="99999"),
                dict(env, FEED_HOWTO_URI="nope")):
        try:
            mf.feed_config(bad, "d")
        except mf.ConfigError:
            continue
        raise AssertionError("accepted %r" % bad)


def test_search_client_concurrent_401s_relogin_once():
    from sportscrawl.chat import Unauthorized

    class Rejecting(FakeTransport):
        """Rejects the first token it ever handed out, accepts later ones."""

        def __init__(self):
            super().__init__()
            self.count = 0

        def __call__(self, method, url, headers, payload, params=None):
            if url.endswith("createSession"):
                with self.lock:
                    self.count += 1
                    number = self.count
                super().__call__(method, url, headers, payload, params)
                return {"accessJwt": "token-%d" % number,
                        "did": "did:plc:exampleexampleexampleexa"}
            if (headers or {}).get("Authorization") == "Bearer token-1":
                time.sleep(0.05)  # let every thread get its 401 together
                raise Unauthorized("expired")
            return super().__call__(method, url, headers, payload, params)

    transport = Rejecting()
    client = mf.SearchClient("bot", "pw", transport=transport, pds="https://bot-pds.example.com")
    client.login()  # token-1
    gate = threading.Barrier(8)
    results = []

    def work():
        gate.wait()
        results.append(client.search_posts("$NVDA", 5))

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 8
    assert len(transport.logins()) == 2  # the first login plus exactly one re-login


def test_only_posts_that_use_the_cashtag_are_kept():
    # Search for "$META" also finds plain "Meta" posts: those must go.
    plain = {"uri": "at://did:plc:example1/app.bsky.feed.post/a", "indexedAt": "2026-11-29T12:00:00Z",
             "record": {"text": "Meta announced a new headset today"}}
    in_text = {"uri": "at://did:plc:example2/app.bsky.feed.post/b", "indexedAt": "2026-11-29T12:01:00Z",
               "record": {"text": "Buying more $meta on the dip"}}
    in_facet = {"uri": "at://did:plc:example3/app.bsky.feed.post/c", "indexedAt": "2026-11-29T12:02:00Z",
                "record": {"text": "META looks strong",
                           "facets": [{"features": [{"$type": "app.bsky.richtext.facet#tag", "tag": "$META"}]}]}}
    hashtag = {"uri": "at://did:plc:example4/app.bsky.feed.post/d", "indexedAt": "2026-11-29T12:03:00Z",
               "record": {"text": "#meta news",
                          "facets": [{"features": [{"$type": "app.bsky.richtext.facet#tag", "tag": "meta"}]}]}}
    kept = [uri for _, uri in mf.post_items([plain, in_text, in_facet, hashtag], "META")]
    assert kept == [in_text["uri"], in_facet["uri"]]
    # Without a symbol (old callers) nothing changes.
    assert len(mf.post_items([plain, in_text], None)) == 2
