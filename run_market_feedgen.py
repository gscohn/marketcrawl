"""Run the "My tickers" feed server.

ELI5: this is a small web server. Bluesky apps ask it "what should this
person's My tickers feed show?" and it answers with a list of post addresses.
Put it behind a web server that adds https (see deploy/market/).

    python run_market_feedgen.py                   serve until stopped
    python run_market_feedgen.py --once-request /.well-known/did.json
                                                   answer one request, print it, exit

Settings (real environment or .env). A missing or wrong one prints a message
and exits with code 2:
  FEEDGEN_HOSTNAME       the public host name the feed is served from (required)
  FEEDGEN_PUBLISHER_DID  the bot's DID; makes up the feed's address (required)
  FEEDGEN_BIND_HOST      address to listen on (default 127.0.0.1)
  FEEDGEN_PORT           port to listen on (default 8090)
  FEED_HOWTO_URI         at:// address of a post shown first to people with no list
  DATABASE_PATH          the bot's database (default: the market one)
  BSKY_IDENTIFIER / BSKY_APP_PASSWORD   the bot's login, used to search posts
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from http.server import ThreadingHTTPServer

from run_market import DEFAULT_DATABASE
from sportscrawl import market_feedgen as mf
from sportscrawl.db import open_database
from sportscrawl.feedgen import SKELETON_LXM, FeedApp, make_http_handler
from sportscrawl.feedgen_auth import verify_service_jwt
from sportscrawl.logs import configure


def _no_search(q, limit):
    raise RuntimeError("search is not configured")


def build_app(config, env, serving: bool) -> FeedApp:
    """Put the pieces together. `serving` False = smoke check (no login needed)."""
    if env.get("BSKY_IDENTIFIER") and env.get("BSKY_APP_PASSWORD"):
        # One session for the whole server: it logs in once, then reuses it.
        search = mf.SearchClient(env["BSKY_IDENTIFIER"], env["BSKY_APP_PASSWORD"]).search_posts
    elif serving:
        raise mf.ConfigError("BSKY_IDENTIFIER and BSKY_APP_PASSWORD are not set")
    else:
        search = _no_search
    feed, resolver = mf.build_market_feed(config, search)

    def verifier(header):
        return verify_service_jwt(header, audience=config.service_did, lxm=SKELETON_LXM,
                                  resolver=resolver, now=int(time.time()))

    return FeedApp(config.service_did, [config.feed_uri], feed, verifier, time.time)


def main(argv=None, env=None) -> int:
    parser = argparse.ArgumentParser(description="Marketcrawl My tickers feed server")
    parser.add_argument("--once-request", metavar="PATH",
                        help="answer one GET for PATH, print it, and exit")
    args = parser.parse_args(argv)
    env = mf.real_env() if env is None else env
    try:
        config = mf.feed_config(env, DEFAULT_DATABASE)
        app = build_app(config, env, serving=not args.once_request)
    except mf.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.once_request:
        status, body = app.handle("GET", args.once_request, {})
        print(json.dumps(body, indent=2))
        return 0 if status == 200 else 1

    configure()
    open_database(config.database).close()  # makes sure the tables exist
    server = ThreadingHTTPServer((config.bind_host, config.port), make_http_handler(app))
    print("serving the My tickers feed on %s:%d" % (config.bind_host, config.port), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
