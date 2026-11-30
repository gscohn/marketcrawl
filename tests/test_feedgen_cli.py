"""Tests for the operator tools and the runner. No network, nothing written."""

from __future__ import annotations

import json
import pathlib

import feedgen
import run_market_feedgen
import watchlist
from sportscrawl import market_feedgen as mf

BOT = "did:plc:exampleexampleexampleexa"
YOU = "did:plc:exampleyouexampleyouexa"


class Spy:
    """A stand-in for RecordClient: remembers what it was asked to do."""

    instances = []

    def __init__(self, identifier, password):
        self.identifier = identifier
        self.did = YOU
        self.calls = []
        Spy.instances.append(self)

    def login(self):
        self.calls.append(("login",))
        return self.did

    def put_record(self, collection, rkey, record):
        self.calls.append(("put", collection, rkey, record))

    def delete_record(self, collection, rkey):
        self.calls.append(("delete", collection, rkey))

    def get_record(self, repo, collection, rkey):
        self.calls.append(("get", repo, collection, rkey))
        return {"$type": mf.WATCHLIST_COLLECTION, "symbols": ["NVDA"]}


def _boom(*args):
    raise AssertionError("no client should be created")


def test_publish_dry_run(capsys):
    env = {"FEEDGEN_HOSTNAME": "feed.example.com"}
    assert feedgen.main(["publish"], env=env, client_factory=_boom) == 0
    out = capsys.readouterr().out
    record = json.loads(out[: out.rindex("}") + 1])
    assert record["did"] == "did:web:feed.example.com"
    assert record["displayName"] == "My tickers"
    assert record["$type"] == "app.bsky.feed.generator"
    assert "would put app.bsky.feed.generator/my-tickers" in out


def test_publish_needs_hostname():
    assert feedgen.main(["publish"], env={}, client_factory=_boom) == 2


def test_publish_apply_with_fake_client():
    Spy.instances.clear()
    env = {"FEEDGEN_HOSTNAME": "feed.example.com", "BSKY_IDENTIFIER": BOT,
           "BSKY_APP_PASSWORD": "pw", "FEEDGEN_PUBLISHER_DID": YOU}
    assert feedgen.main(["publish", "--apply"], env=env, client_factory=Spy) == 0
    call = Spy.instances[0].calls[1]
    assert call[:3] == ("put", "app.bsky.feed.generator", "my-tickers")


def test_check_prints_source_symbols_and_uris(capsys):
    class FakeFeed:
        def interests_with_source(self, did):
            return "dm", ["NVDA"]

        def posts_for(self, interests, cursor, limit):
            return {"feed": [{"post": "at://x/app.bsky.feed.post/1"}], "cursor": None}

    env = {"FEEDGEN_HOSTNAME": "feed.example.com"}
    code = feedgen.main(["check", YOU], env=env, client_factory=_boom,
                        feed_factory=lambda config, e: FakeFeed())
    out = capsys.readouterr().out
    assert code == 0 and "source: dm" in out and "NVDA" in out and "at://x/app.bsky.feed.post/1" in out


def _watch_env(**extra):
    env = {"WATCHLIST_IDENTIFIER": YOU, "WATCHLIST_APP_PASSWORD": "pw", "BSKY_IDENTIFIER": BOT,
           "BSKY_APP_PASSWORD": "botpw"}
    env.update(extra)
    return env


def test_watchlist_set_dry_run(capsys):
    assert watchlist.main(["set", "nvda", "$aapl"], env=_watch_env(), client_factory=_boom) == 0
    assert '["NVDA", "AAPL"]' in capsys.readouterr().out


def test_watchlist_clear_dry_run(capsys):
    assert watchlist.main(["clear"], env=_watch_env(), client_factory=_boom) == 0
    assert "would delete" in capsys.readouterr().out


def test_watchlist_config_errors():
    for env in ({}, _watch_env(WATCHLIST_IDENTIFIER=""), _watch_env(WATCHLIST_APP_PASSWORD=""),
                _watch_env(WATCHLIST_IDENTIFIER=BOT)):
        assert watchlist.main(["set", "NVDA"], env=env, client_factory=_boom) == 2
    assert watchlist.main(["set", "^GSPC", "BRK-B"], env=_watch_env(), client_factory=_boom) == 2


def test_watchlist_apply_uses_the_readers_credentials_only():
    Spy.instances.clear()
    assert watchlist.main(["set", "nvda", "--apply"], env=_watch_env(), client_factory=Spy) == 0
    spy = Spy.instances[0]
    assert spy.identifier == YOU
    kind, collection, rkey, record = spy.calls[1]
    assert (kind, collection, rkey) == ("put", "com.example.marketcrawl.watchlist", "self")
    assert record["symbols"] == ["NVDA"] and record["$type"] == collection
    assert record["updatedAt"].endswith("Z")


def test_watchlist_clear_and_show():
    Spy.instances.clear()
    assert watchlist.main(["clear", "--apply"], env=_watch_env(), client_factory=Spy) == 0
    assert Spy.instances[0].calls[1] == ("delete", mf.WATCHLIST_COLLECTION, "self")
    assert watchlist.main(["show"], env=_watch_env(), client_factory=Spy) == 0
    assert Spy.instances[1].calls[1][0] == "get"


def test_runner_smoke_check(capsys):
    env = {"FEEDGEN_HOSTNAME": "feed.example.com", "FEEDGEN_PUBLISHER_DID": BOT}
    assert run_market_feedgen.main(["--once-request", "/.well-known/did.json"], env=env) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["id"] == "did:web:feed.example.com"


def test_runner_missing_settings_exit_2():
    assert run_market_feedgen.main(["--once-request", "/"], env={"FEEDGEN_PUBLISHER_DID": BOT}) == 2
    assert run_market_feedgen.main(["--once-request", "/"],
                                   env={"FEEDGEN_HOSTNAME": "feed.example.com"}) == 2
    # serving for real needs the bot's login
    env = {"FEEDGEN_HOSTNAME": "feed.example.com", "FEEDGEN_PUBLISHER_DID": BOT}
    assert run_market_feedgen.main([], env=env) == 2


def test_runner_builds_with_login_without_logging_in():
    env = {"FEEDGEN_HOSTNAME": "feed.example.com", "FEEDGEN_PUBLISHER_DID": BOT,
           "BSKY_IDENTIFIER": BOT, "BSKY_APP_PASSWORD": "pw"}
    config = mf.feed_config(env, "x.db")
    app = run_market_feedgen.build_app(config, env, serving=True)
    assert app.feed_uris == [config.feed_uri]


def test_watchlist_refuses_when_login_lands_on_the_bots_account():
    class Wrong(Spy):
        def __init__(self, identifier, password):
            super().__init__(identifier, password)
            self.did = BOT  # the login turned out to be the bot's account

    for env in (_watch_env(FEEDGEN_PUBLISHER_DID=BOT), _watch_env(BSKY_IDENTIFIER=BOT)):
        Spy.instances.clear()
        Wrong.instances = Spy.instances
        assert watchlist.main(["set", "nvda", "--apply"], env=env, client_factory=Wrong) == 2
        assert [c[0] for c in Spy.instances[0].calls] == ["login"]  # nothing written


def test_watchlist_refuses_when_the_session_handle_is_the_bots():
    class SameHandle(Spy):
        def __init__(self, identifier, password):
            super().__init__(identifier, password)
            self.handle = "Bot.example.com"  # different DID text, but the bot's handle

    env = _watch_env(BSKY_IDENTIFIER="@bot.example.com")
    env["WATCHLIST_IDENTIFIER"] = "someone.else.example.com"
    Spy.instances.clear()
    SameHandle.instances = Spy.instances
    assert watchlist.main(["set", "nvda", "--apply"], env=env, client_factory=SameHandle) == 2
    assert [c[0] for c in Spy.instances[0].calls] == ["login"]  # nothing written


def test_record_client_remembers_the_session_handle():
    def transport(method, url, headers, payload, params=None):
        return {"accessJwt": "a.b.c", "did": YOU, "handle": "me.example.com"}

    client = mf.RecordClient("me", "pw", transport=transport, pds="https://pds.example.com")
    assert client.login() == YOU
    assert client.handle == "me.example.com"
