"""Look at, set or clear YOUR watchlist for the "My tickers" feed.

ELI5: a watchlist is a small public record in your own Bluesky account listing
the stocks you want in your feed. This tool edits that record, using YOUR
account, never the bot's.

    python watchlist.py show                  what is saved now
    python watchlist.py set NVDA AAPL         show what would be saved (dry run)
    python watchlist.py set NVDA AAPL --apply save it
    python watchlist.py clear --apply         delete it

Settings (real environment or .env): WATCHLIST_IDENTIFIER (your account's DID)
and WATCHLIST_APP_PASSWORD (an app password for it). It refuses to run if the
identifier is the bot's. The record is PUBLIC: anyone can read your list.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone

from sportscrawl import market_feedgen as mf


def main(argv=None, env=None, client_factory=None, now=None) -> int:
    parser = argparse.ArgumentParser(description="Your My tickers watchlist")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("show", help="print the saved list")
    setter = sub.add_parser("set", help="save a list")
    setter.add_argument("symbols", nargs="+")
    setter.add_argument("--apply", action="store_true", help="really write (default: dry run)")
    clearer = sub.add_parser("clear", help="delete the saved list")
    clearer.add_argument("--apply", action="store_true", help="really delete (default: dry run)")
    args = parser.parse_args(argv)

    env = mf.real_env() if env is None else env
    identifier = env.get("WATCHLIST_IDENTIFIER")
    password = env.get("WATCHLIST_APP_PASSWORD")
    if not identifier or not password:
        print("WATCHLIST_IDENTIFIER and WATCHLIST_APP_PASSWORD are not set", file=sys.stderr)
        return 2
    bot = (env.get("BSKY_IDENTIFIER") or "").strip().lstrip("@").lower()
    if bot and identifier.strip().lstrip("@").lower() == bot:
        print("WATCHLIST_IDENTIFIER must be your own account, not the bot's", file=sys.stderr)
        return 2

    symbols = []
    if args.action == "set":
        symbols = mf.normalize_symbols(args.symbols)
        if not symbols:
            print("none of those look like stock symbols", file=sys.stderr)
            return 2

    target = "%s/%s" % (mf.WATCHLIST_COLLECTION, mf.WATCHLIST_RKEY)
    if args.action != "show" and not args.apply:
        if args.action == "set":
            print("would put %s: %s (dry run: add --apply)" % (target, json.dumps(symbols)))
        else:
            print("would delete %s (dry run: add --apply)" % target)
        return 0

    client = (client_factory or mf.RecordClient)(identifier, password)
    try:
        did = client.login()
        # Belt and braces: whatever the identifier said, never write into the
        # feed publisher's or the bot's own account.
        forbidden = {env.get("FEEDGEN_PUBLISHER_DID"), (env.get("BSKY_IDENTIFIER") or "").strip()} - {None, ""}
        # The handle the server reports must not be the bot's either.
        handle = (getattr(client, "handle", None) or "").strip().lstrip("@").lower()
        if did in forbidden or (bot and handle == bot):
            print("that login is the bot's account, not yours", file=sys.stderr)
            return 2
        if args.action == "show":
            value = client.get_record(did, mf.WATCHLIST_COLLECTION, mf.WATCHLIST_RKEY)
            listed = mf.parse_watchlist(value)
            print(json.dumps(listed) if listed else "no watchlist saved")
        elif args.action == "set":
            stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            record = {
                "$type": mf.WATCHLIST_COLLECTION,
                "symbols": symbols,
                "updatedAt": stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            }
            client.put_record(mf.WATCHLIST_COLLECTION, mf.WATCHLIST_RKEY, record)
            print("saved %s" % json.dumps(symbols))
        else:
            client.delete_record(mf.WATCHLIST_COLLECTION, mf.WATCHLIST_RKEY)
            print("deleted %s" % target)
    except Exception as exc:
        print("failed: %s" % type(exc).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
