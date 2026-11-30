"""Publish the "My tickers" feed, or check what it shows one person.

ELI5: a Bluesky feed needs a small public record in the bot's account that
says "this feed exists and this web address serves it". `publish` writes that
record. `check` shows what the feed would show one account, from this
computer's own database, so you can see it work before anyone else does.

    python feedgen.py publish             show the record (dry run)
    python feedgen.py publish --apply     really write it to the bot's account
    python feedgen.py check <did-or-handle>   print that account's list and posts

Both are a DRY RUN or read-only unless --apply is given. `check` prints a
person's stock list to YOUR terminal only: it treats them as verified because
you already own the database.

Settings (real environment or .env): FEEDGEN_HOSTNAME (required),
FEEDGEN_PUBLISHER_DID (the bot's DID, for the warning), BSKY_IDENTIFIER and
BSKY_APP_PASSWORD (only for --apply, and for `check`).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone

from run_market import DEFAULT_DATABASE
from sportscrawl import feedgen as core
from sportscrawl import market_feedgen as mf


def _bot_client(env, client_factory):
    """Log in as the bot. Returns None (after printing why) if not configured."""
    if not env.get("BSKY_IDENTIFIER") or not env.get("BSKY_APP_PASSWORD"):
        print("BSKY_IDENTIFIER and BSKY_APP_PASSWORD are not set", file=sys.stderr)
        return None
    return client_factory(env["BSKY_IDENTIFIER"], env["BSKY_APP_PASSWORD"])


def publish(args, env, client_factory, now) -> int:
    try:
        config = mf.feed_config(env, DEFAULT_DATABASE, need_publisher=False)
    except mf.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    record = core.generator_record(config.service_did, mf.FEED_NAME,
                                   mf.FEED_DESCRIPTION, now)
    print(json.dumps(record, indent=2))
    target = "%s/%s" % (mf.FEED_COLLECTION, mf.FEED_RKEY)
    if not args.apply:
        print("would put %s (dry run: add --apply to write it)" % target)
        return 0
    client = _bot_client(env, client_factory)
    if client is None:
        return 2
    try:
        did = client.login()
        if env.get("FEEDGEN_PUBLISHER_DID") and did != env["FEEDGEN_PUBLISHER_DID"]:
            print("warning: logged in as a different account than FEEDGEN_PUBLISHER_DID",
                  file=sys.stderr)
        client.put_record(mf.FEED_COLLECTION, mf.FEED_RKEY, record)
    except Exception as exc:
        print("publish failed: %s" % type(exc).__name__, file=sys.stderr)
        return 1
    print("put %s" % target)
    return 0


def check(args, env, client_factory, feed_factory) -> int:
    try:
        config = mf.feed_config(env, DEFAULT_DATABASE, need_publisher=False)
    except mf.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    who = args.account
    try:
        if not who.startswith("did:"):
            client = _bot_client(env, client_factory)
            if client is None:
                return 2
            who = client.resolve_handle(who.lstrip("@"))
        feed = feed_factory(config, env)
        source, symbols = feed.interests_with_source(who)
        page = feed.posts_for(symbols, None, core.DEFAULT_LIMIT)
    except mf.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        print("check failed: %s" % type(exc).__name__, file=sys.stderr)
        return 1
    print("source: %s" % source)
    print("symbols: %s" % (" ".join(symbols) or "(none: default list)"))
    for entry in page["feed"]:
        print(entry["post"])
    return 0


def _real_feed(config, env):
    """The same feed the server builds, with its own bot session for searching."""
    if not env.get("BSKY_IDENTIFIER") or not env.get("BSKY_APP_PASSWORD"):
        raise mf.ConfigError("BSKY_IDENTIFIER and BSKY_APP_PASSWORD are not set")
    search = mf.SearchClient(env["BSKY_IDENTIFIER"], env["BSKY_APP_PASSWORD"])
    feed, _ = mf.build_market_feed(config, search.search_posts)
    return feed


def main(argv=None, env=None, client_factory=None, feed_factory=None, now=None) -> int:
    parser = argparse.ArgumentParser(description="Marketcrawl My tickers feed")
    sub = parser.add_subparsers(dest="action", required=True)
    pub = sub.add_parser("publish", help="write the feed record to the bot's account")
    pub.add_argument("--apply", action="store_true", help="really write (default: dry run)")
    chk = sub.add_parser("check", help="show what the feed shows one account")
    chk.add_argument("account", help="a DID or a handle")
    args = parser.parse_args(argv)

    env = mf.real_env() if env is None else env
    client_factory = client_factory or mf.RecordClient
    if args.action == "publish":
        return publish(args, env, client_factory, now or datetime.now(timezone.utc))
    return check(args, env, client_factory, feed_factory or _real_feed)


if __name__ == "__main__":
    raise SystemExit(main())
