"""The "My tickers" feed: the stock-market side of the custom feed server.

ELI5: feedgen.py knows how to serve *a* feed but not what is in it. This file
fills in the stock part. For one reader it works out "which stocks do you
care about?", then finds recent Bluesky posts that mention them.

Where a reader's list comes from, best first:
  1. A public "watchlist" record in their own Bluesky account.
  2. The stocks they follow by DM with the bot. Only used when their request
     carried a verified token proving who they are.
  3. Otherwise a short list of big names (and, on the first page, a how-to
     post, so people learn how to pick their own).

Everything with side effects (the network, the database, the clock) is passed
in, so the tests run with fakes. The pure bits (parse_watchlist, keep_post,
normalize_symbols, parse_indexed_at) have no side effects at all.

Privacy: log lines and error messages hold counts and class names only, never
a ticker or an account name.
"""

from __future__ import annotations

import collections
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode

from . import market_repo
from .config import load_env_file
from .feedgen import merge_newest_first
from .feedgen_auth import DidResolver, safe_fetch_json, safe_host
from .chat import Unauthorized
from .http import FetchError
from .market_commands import MAX_TICKERS, SYMBOL, clean_symbol
from .market_post import CASHTAG, PostClient, cashtag
from .yahoo import symbol_of

log = logging.getLogger(__name__)

# The kind of record a reader publishes to say "these are my stocks".
# PLACEHOLDER name: rename it to a domain the operator really owns before
# anyone but the operator writes records, because a record's type name is
# forever once other people's accounts hold it.
WATCHLIST_COLLECTION = "com.example.marketcrawl.watchlist"
WATCHLIST_RKEY = "self"
WATCHLIST_CACHE_SECONDS = 300
MAX_WATCHLIST_ENTRIES = 100  # never even look at more than this many

FEED_RKEY = "my-tickers"
FEED_COLLECTION = "app.bsky.feed.generator"
FEED_NAME = "My tickers"
FEED_DESCRIPTION = (
    "Recent posts about the stocks you follow. "
    "DM this account \"add NVDA\" to pick yours, or set a watchlist."
)

SEARCH_LIMIT = 25
SEARCH_CACHE_SECONDS = 150
MAX_SEARCHES_PER_MINUTE = 120
SEARCH_CACHE_MAX = 2000

MAX_CASHTAGS = 5  # a post naming more tickers than this is a spam list
SPAM_LABELS = frozenset({"spam", "!hide", "!warn"})
DEFAULT_SYMBOLS = ("NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "META", "TSLA")

_HOWTO = re.compile(r"^at://[^/\s]+/app\.bsky\.feed\.post/[A-Za-z0-9._~:-]+$")
_TIME = re.compile(
    r"^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$"
)

Item = Tuple[int, str]


# ------------------------------------------------------------ pure parts


def searchable(symbol: Any) -> bool:
    """Can a "$SYMBOL" search find this? Not indexes, not BRK-B or SHOP.TO."""
    return (
        isinstance(symbol, str)
        and bool(SYMBOL.match(symbol))
        and not symbol.startswith("^")
        and cashtag(symbol) != symbol
    )


def normalize_symbols(raw: Any) -> List[str]:
    """Tidy a list of typed symbols: cleaned, searchable, no repeats, max 20."""
    if not isinstance(raw, list):
        return []
    seen = []  # type: List[str]
    for entry in raw[:MAX_WATCHLIST_ENTRIES]:
        if not isinstance(entry, str):
            continue
        symbol = clean_symbol(entry)
        if searchable(symbol) and symbol not in seen:
            seen.append(symbol)
    return seen[:MAX_TICKERS]


def parse_watchlist(value: Any) -> Optional[List[str]]:
    """Read a watchlist record. None means "no usable list here"."""
    if not isinstance(value, dict) or value.get("$type") != WATCHLIST_COLLECTION:
        return None
    if not isinstance(value.get("symbols"), list):
        return None
    return normalize_symbols(value["symbols"]) or None


def mentions_cashtag(record: Any, symbol: str) -> bool:
    """Does this post really name $SYMBOL?

    ELI5: Bluesky's search treats "$META" like the plain word "meta", so a
    search for $META also returns posts about Meta the company that never use
    the cashtag. Keep a post only when its text has the cashtag, or the app
    marked one as a tag (the clickable $META kind).
    """
    if not isinstance(record, dict):
        return False
    wanted = "$" + symbol.upper()
    text = record.get("text")
    if isinstance(text, str) and any(
        match.group(2).upper() == wanted for match in CASHTAG.finditer(text)
    ):
        return True
    for facet in record.get("facets") or []:
        for feature in (facet.get("features") or []) if isinstance(facet, dict) else []:
            if isinstance(feature, dict) and str(feature.get("tag", "")).upper() == wanted:
                return True
    return False


def keep_post(post: Any, symbol: Optional[str] = None) -> bool:
    """Should this search result be shown? Drops ticker-spam, labelled spam
    and (when `symbol` is given) posts that don't actually use its cashtag."""
    if not isinstance(post, dict):
        return False
    record = post.get("record")
    if symbol is not None and not mentions_cashtag(record, symbol):
        return False
    text = record.get("text") if isinstance(record, dict) else None
    if isinstance(text, str):
        tags = {match.group(2).upper() for match in CASHTAG.finditer(text)}
        if len(tags) > MAX_CASHTAGS:
            return False
    for label in post.get("labels") or []:
        if isinstance(label, dict) and label.get("val") in SPAM_LABELS:
            return False
    return True


def parse_indexed_at(text: Any) -> Optional[int]:
    """'2026-11-02T14:30:05.123Z' -> epoch milliseconds, or None if unreadable."""
    if not isinstance(text, str):
        return None
    match = _TIME.match(text)
    if not match:
        return None
    year, month, day, hour, minute, second = (int(match.group(i)) for i in range(1, 7))
    fraction = (match.group(7) or "0")[:6].ljust(6, "0")
    zone = match.group(8)
    try:
        moment = datetime(year, month, day, hour, minute, second, int(fraction),
                          tzinfo=timezone.utc)
        if zone != "Z":
            sign = 1 if zone[0] == "+" else -1
            moment -= sign * timedelta(hours=int(zone[1:3]), minutes=int(zone[4:6]))
        return int(moment.timestamp() * 1000)
    except (ValueError, OverflowError):
        return None


def valid_howto(uri: Any) -> bool:
    return isinstance(uri, str) and bool(_HOWTO.match(uri))


def post_items(posts: Any, symbol: Optional[str] = None) -> List[Item]:
    """Search results -> [(epoch_ms, uri)], dropping filtered or unreadable ones."""
    items = []  # type: List[Item]
    for post in posts if isinstance(posts, list) else []:
        if not keep_post(post, symbol):
            continue
        uri = post.get("uri")
        stamp = parse_indexed_at(post.get("indexedAt"))
        if isinstance(uri, str) and uri.startswith("at://") and stamp is not None:
            items.append((stamp, uri))
    return items


# --------------------------------------------------------- the database


def feed_follows(connection, did: str) -> List[str]:
    """The stocks a person follows by DM, for showing posts (read-only).

    Same question as market_repo.tickers_for, but it also checks the
    subscriber row: paused people still count (pausing stops messages, and
    showing posts is not messaging), but anyone in any other state, or with
    no subscriber row at all, does not.
    """
    rows = connection.execute(
        "SELECT s.league FROM subs s JOIN subscribers u ON u.did = s.did"
        " WHERE s.did = ? AND s.kind = ? AND u.state IN ('active', 'paused')"
        " ORDER BY s.league",
        (did, market_repo.TICKER),
    ).fetchall()
    return [symbol_of(row["league"]) for row in rows]


def make_db_follows(database_path: str) -> Callable[[str], List[str]]:
    """db_follows for real use: a short-lived connection per call."""
    from . import db

    def db_follows(did: str) -> List[str]:
        connection = db.connect(database_path)
        try:
            return feed_follows(connection, did)
        finally:
            connection.close()

    return db_follows


# ----------------------------------------------------- bluesky connections


class SearchClient(PostClient):
    """The bot's logged-in session, used to search posts.

    One of these lives for the whole server and logs in once. The server
    answers several requests at once on different threads, so the login and
    the token refresh are behind a lock: one thread does it, the others wait
    and then reuse the result. (An RLock, because login() looks up the PDS
    while it already holds the lock.)
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._lock = threading.RLock()
        # Counts logins. A thread notes the number when it takes the token;
        # if the number has moved on by the time it gets the lock, somebody
        # else already logged in again and it just uses the new token.
        self._logins = 0

    @property
    def pds(self) -> str:
        with self._lock:
            return super().pds

    def login(self) -> str:
        with self._lock:
            did = super().login()
            self._logins += 1
            return did

    def _call(self, method, nsid, payload=None, params=None):
        """Like the original, but a rejected token is replaced under the lock
        and only once, however many threads were rejected together."""
        url = "%s/xrpc/%s" % (self.pds, nsid)
        with self._lock:
            headers = self._headers()  # may log in (which counts as a login)
            seen = self._logins
        try:
            return self._transport(method, url, headers, payload, params)
        except Unauthorized:
            with self._lock:
                if self._logins == seen:  # nobody has fixed it yet: we do
                    self._access = None
                    self.login()
                headers = self._headers()
            # One retry only; a second 401 means the password itself is bad.
            return self._transport(method, url, headers, payload, params)

    def _headers(self) -> dict:
        with self._lock:
            return super()._headers()

    def search_posts(self, q: str, limit: int) -> List[dict]:
        """Newest posts matching `q`. Goes to the bot's own PDS, which passes
        app.bsky.* questions on to Bluesky itself (so no proxy header)."""
        reply = self._call("GET", "app.bsky.feed.searchPosts",
                           params={"q": q, "sort": "latest", "limit": limit})
        posts = reply.get("posts")
        return posts if isinstance(posts, list) else []


class RecordClient(PostClient):
    """Read and write records in the logged-in account (for the CLIs)."""

    handle = None  # the handle the server reports after login ("who am I?")

    def login(self) -> str:
        """Like the original login, but it also keeps the handle that the
        server's createSession answer carries, so a CLI can double-check
        whose account this really is."""
        real = self._transport
        seen = {}

        def spy(method, url, headers, payload, params=None):
            reply = real(method, url, headers, payload, params)
            if url.endswith("com.atproto.server.createSession") and isinstance(reply, dict):
                seen["handle"] = reply.get("handle")
            return reply

        self._transport = spy
        try:
            did = super().login()
        finally:
            self._transport = real
        handle = seen.get("handle")
        self.handle = handle if isinstance(handle, str) else None
        return did


    def put_record(self, collection: str, rkey: str, record: dict) -> dict:
        if self.did is None:
            self.login()
        return self._call("POST", "com.atproto.repo.putRecord", payload={
            "repo": self.did, "collection": collection, "rkey": rkey, "record": record,
        })

    def delete_record(self, collection: str, rkey: str) -> dict:
        if self.did is None:
            self.login()
        return self._call("POST", "com.atproto.repo.deleteRecord", payload={
            "repo": self.did, "collection": collection, "rkey": rkey,
        })

    def get_record(self, repo: str, collection: str, rkey: str) -> Optional[dict]:
        """The record's contents, or None if there isn't one."""
        try:
            reply = self._call("GET", "com.atproto.repo.getRecord", params={
                "repo": repo, "collection": collection, "rkey": rkey,
            })
        except FetchError:
            return None
        value = reply.get("value")
        return value if isinstance(value, dict) else None

    def resolve_handle(self, handle: str) -> str:
        reply = self._call("GET", "com.atproto.identity.resolveHandle",
                           params={"handle": handle})
        return reply["did"]


def public_get_record(pds: str, did: str, collection: str, rkey: str,
                      fetch: Callable[[str], Dict[str, Any]] = safe_fetch_json
                      ) -> Optional[dict]:
    """Read someone's public record with no login, via the careful fetcher
    (https only, no redirects, small size cap). None if there is no record."""
    query = urlencode({"repo": did, "collection": collection, "rkey": rkey})
    try:
        data = fetch("%s/xrpc/com.atproto.repo.getRecord?%s" % (pds, query))
    except FetchError:
        return None
    value = data.get("value")
    return value if isinstance(value, dict) else None


# ------------------------------------------------------------- the adapter


class MarketFeed:
    """The feed's adapter (see feedgen.FeedAdapter): who cares about what, and
    which posts to show."""

    def __init__(
        self,
        get_record: Callable[[str, str, str, str], Optional[dict]],
        search: Callable[[str, int], List[dict]],
        db_follows: Callable[[str], List[str]],
        resolver: DidResolver,
        clock: Callable[[], float] = time.time,
        howto_uri: Optional[str] = None,
    ) -> None:
        self._get_record = get_record
        self._search = search
        self._db_follows = db_follows
        self._resolver = resolver
        self._clock = clock
        self._howto = howto_uri if valid_howto(howto_uri) else None
        self._lock = threading.Lock()
        self._watchlists = collections.OrderedDict()  # did -> (fetched_at, list|None)
        self._searches = collections.OrderedDict()  # symbol -> (fetched_at, items)
        self._search_times = collections.deque()  # when recent searches started

    # -- who cares about what ---------------------------------------------

    def read_watchlist(self, did: str) -> Optional[List[str]]:
        """The reader's published watchlist, or None.

        This one function is the only place that reads watchlists. If the
        list ever moves from a public record to private storage, this is the
        place to change.
        """
        now = self._clock()
        with self._lock:
            entry = self._watchlists.get(did)
            if entry is not None and now - entry[0] < WATCHLIST_CACHE_SECONDS:
                return entry[1]
        symbols = None  # type: Optional[List[str]]
        try:
            doc = self._resolver.resolve(did)
            if doc is not None and doc.pds_url:
                symbols = parse_watchlist(
                    self._get_record(doc.pds_url, did, WATCHLIST_COLLECTION, WATCHLIST_RKEY))
        except Exception as exc:
            log.warning("watchlist lookup failed: %s", type(exc).__name__)
        with self._lock:  # "no record" is remembered too
            self._watchlists.pop(did, None)
            self._watchlists[did] = (now, symbols)
            while len(self._watchlists) > SEARCH_CACHE_MAX:
                self._watchlists.popitem(last=False)
        return symbols

    def interests_with_source(self, did: Optional[str]) -> Tuple[str, List[str]]:
        """('watchlist' | 'dm' | 'none', symbols). `did` must be a verified
        reader, or None for an anonymous one (which touches nothing)."""
        if did is None:
            return "none", []
        symbols = self.read_watchlist(did)
        if symbols:
            return "watchlist", symbols
        follows = []  # type: List[str]
        try:
            follows = self._db_follows(did)
        except Exception as exc:
            log.warning("follows lookup failed: %s", type(exc).__name__)
        symbols = [s for s in follows if searchable(s)][:MAX_TICKERS]
        if symbols:
            return "dm", symbols
        return "none", []

    def interests(self, viewer_did: Optional[str]) -> List[str]:
        source, symbols = self.interests_with_source(viewer_did)
        # Counts only: never the symbols, never the account.
        log.info("feed source=%s symbols=%d", source, len(symbols))
        return symbols

    # -- which posts ---------------------------------------------------------

    def _items_for(self, symbol: str) -> List[Item]:
        now = self._clock()
        with self._lock:
            entry = self._searches.get(symbol)
            if entry is not None and now - entry[0] < SEARCH_CACHE_SECONDS:
                return entry[1]
            while self._search_times and self._search_times[0] <= now - 60:
                self._search_times.popleft()
            allowed = len(self._search_times) < MAX_SEARCHES_PER_MINUTE
            if allowed:
                self._search_times.append(now)
        stale = entry[1] if entry is not None else []
        if not allowed:
            return stale  # over the limit: old results beat none
        try:
            items = post_items(self._search("$" + symbol, SEARCH_LIMIT), symbol)
        except Exception as exc:
            log.warning("search failed: %s", type(exc).__name__)
            return stale
        with self._lock:
            self._searches.pop(symbol, None)
            self._searches[symbol] = (now, items)
            while len(self._searches) > SEARCH_CACHE_MAX:
                self._searches.popitem(last=False)
        return items

    def posts_for(self, interests: List[str], cursor: Optional[str],
                  limit: int) -> Dict[str, Any]:
        symbols = list(interests) or list(DEFAULT_SYMBOLS)
        # Someone with no list of their own gets a how-to post pinned first.
        howto = self._howto if (not interests and cursor is None) else None
        items = []  # type: List[Item]
        for symbol in symbols:
            items.extend(self._items_for(symbol))
        page, next_cursor = merge_newest_first(
            [item for item in items if item[1] != howto], cursor,
            max(0, limit - 1) if howto else limit)
        feed = [{"post": uri} for _, uri in page]
        if howto:
            feed.insert(0, {"post": howto})
        return {"feed": feed, "cursor": next_cursor}


# -------------------------------------------------------------- settings


class ConfigError(Exception):
    """A setting is missing or wrong. The message is safe to print."""


@dataclass(frozen=True)
class FeedConfig:
    hostname: str
    publisher_did: Optional[str]
    bind_host: str
    port: int
    howto_uri: Optional[str]
    database: str

    @property
    def service_did(self) -> str:
        return "did:web:" + self.hostname

    @property
    def feed_uri(self) -> str:
        return "at://%s/%s/%s" % (self.publisher_did, FEED_COLLECTION, FEED_RKEY)


def real_env() -> Dict[str, str]:
    """Settings the way run_market.sec_contact() reads them: the real
    environment first, then the .env file. (config.settings() only passes on
    the keys the original knows, and these are new.)"""
    values = dict(load_env_file())
    values.update(os.environ)
    return values


def feed_config(env: Dict[str, str], default_database: str,
                need_publisher: bool = True) -> FeedConfig:
    """Check the feed's settings. Raises ConfigError with a plain message."""
    hostname = env.get("FEEDGEN_HOSTNAME") or ""
    if not hostname:
        raise ConfigError("FEEDGEN_HOSTNAME is not set")
    if not safe_host(hostname):
        raise ConfigError("FEEDGEN_HOSTNAME is not a plain public host name")
    publisher = env.get("FEEDGEN_PUBLISHER_DID") or None
    if need_publisher:
        if not publisher:
            raise ConfigError("FEEDGEN_PUBLISHER_DID is not set")
        if not re.match(r"^did:(plc|web):[A-Za-z0-9.:%-]+$", publisher):
            raise ConfigError("FEEDGEN_PUBLISHER_DID is not a DID")
    try:
        port = int(env.get("FEEDGEN_PORT") or 8090)
    except ValueError:
        raise ConfigError("FEEDGEN_PORT is not a number")
    if not 1 <= port <= 65535:
        raise ConfigError("FEEDGEN_PORT is out of range")
    howto = env.get("FEED_HOWTO_URI") or None
    if howto is not None and not valid_howto(howto):
        raise ConfigError("FEED_HOWTO_URI is not an at:// post address")
    return FeedConfig(
        hostname=hostname,
        publisher_did=publisher,
        bind_host=env.get("FEEDGEN_BIND_HOST") or "127.0.0.1",
        port=port,
        howto_uri=howto,
        database=env.get("DATABASE_PATH") or default_database,
    )


def build_market_feed(config: FeedConfig, search: Callable[[str, int], List[dict]],
                      clock: Callable[[], float] = time.time
                      ) -> Tuple[MarketFeed, DidResolver]:
    """Wire up the real pieces. Returns the feed and the DID resolver (the
    token checker shares the resolver, so each account is looked up once)."""
    resolver = DidResolver(clock=clock)
    feed = MarketFeed(
        get_record=public_get_record,
        search=search,
        db_follows=make_db_follows(config.database),
        resolver=resolver,
        clock=clock,
        howto_uri=config.howto_uri,
    )
    return feed, resolver
