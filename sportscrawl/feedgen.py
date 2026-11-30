"""A tiny Bluesky "custom feed" server core.

A custom feed is a web service that Bluesky apps call to ask "which posts
should I show in this feed?". The service answers with a plain list of post
addresses (a "skeleton"); Bluesky fills in the actual posts itself.

This file is the part that does not care what the feed is about:
- the small documents Bluesky asks for (DID document, describe, the feed record),
- paging helpers (a cursor is just "the time and address of the last post seen"),
- FeedApp, which turns "GET /path" into (status, JSON) without any sockets,
  so it is easy to test,
- make_http_handler, a thin wrapper that lets Python's built-in web server
  use a FeedApp.

What the feed contains comes from an "adapter" (see FeedAdapter). The adapter
is the only place that knows the subject matter.
"""

from __future__ import annotations

import json
import logging
import re
import time
from http.server import BaseHTTPRequestHandler
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlsplit

try:  # typing.Protocol exists from Python 3.8
    from typing import Protocol
except ImportError:  # pragma: no cover
    Protocol = object  # type: ignore

DEFAULT_LIMIT = 30
CONNECTION_TIMEOUT = 15  # seconds a connection may sit idle before we hang up
MAX_LIMIT = 100
SKELETON_NSID = "app.bsky.feed.getFeedSkeleton"
DESCRIBE_NSID = "app.bsky.feed.describeFeedGenerator"
SKELETON_LXM = SKELETON_NSID

log = logging.getLogger(__name__)

Item = Tuple[int, str]  # (epoch milliseconds, at:// post address)


class FeedAdapter(Protocol):
    """What a feed must provide. (A duck type: any object with these works.)"""

    def interests(self, viewer_did: Optional[str]) -> List[str]:
        """What this reader cares about. None means an anonymous reader."""

    def posts_for(
        self, interests: List[str], cursor: Optional[str], limit: int
    ) -> Dict[str, Any]:
        """Return {"feed": [{"post": "at://..."}], "cursor": str | None}."""


# ------------------------------------------------------------- documents


def did_document(hostname: str) -> Dict[str, Any]:
    """The /.well-known/did.json that says "this host serves a feed"."""
    return {
        "@context": ["https://www.w3.org/ns/did/v1"],
        "id": "did:web:" + hostname,
        "service": [
            {
                "id": "#bsky_fg",
                "type": "BskyFeedGenerator",
                "serviceEndpoint": "https://" + hostname,
            }
        ],
    }


def describe(service_did: str, feed_uris: Sequence[str]) -> Dict[str, Any]:
    """Answer for describeFeedGenerator: which feeds live here."""
    return {"did": service_did, "feeds": [{"uri": uri} for uri in feed_uris]}


def generator_record(
    service_did: str, display_name: str, description: str, now: Any
) -> Dict[str, Any]:
    """The record the feed owner publishes so apps can find the feed.

    `now` is a datetime (naive values are treated as UTC).
    """
    stamp = now.replace(tzinfo=None).isoformat(timespec="milliseconds") + "Z"
    return {
        "$type": "app.bsky.feed.generator",
        "did": service_did,
        "displayName": display_name,
        "description": description,
        "createdAt": stamp,
    }


# --------------------------------------------------------------- paging


def make_cursor(epoch_ms: int, uri: str) -> str:
    return "%d::%s" % (epoch_ms, uri)


def parse_cursor(text: str) -> Tuple[int, str]:
    """Inverse of make_cursor. Raises ValueError for anything else."""
    head, sep, rest = text.partition("::")
    if not sep or not re.fullmatch(r"[0-9]+", head) or not rest.startswith("at://"):
        raise ValueError("malformed cursor")
    return int(head), rest


def merge_newest_first(
    items: Iterable[Item], cursor: Optional[str], limit: int
) -> Tuple[List[Item], Optional[str]]:
    """Combine lists of (epoch_ms, uri): newest first, no repeats, one page.

    Items at or after the cursor were already shown, so they are skipped.
    Returns (page, next_cursor); next_cursor is None when nothing is left.
    """
    unique = {}  # type: Dict[str, int]
    for ms, uri in items:
        if uri not in unique or ms > unique[uri]:
            unique[uri] = ms
    ordered = sorted(((ms, uri) for uri, ms in unique.items()), reverse=True)
    if cursor is not None:
        bound = parse_cursor(cursor)
        ordered = [item for item in ordered if item < bound]
    page = ordered[:limit]
    more = len(ordered) > len(page)
    next_cursor = make_cursor(*page[-1]) if (page and more) else None
    return page, next_cursor


# ------------------------------------------------------------------ app

Response = Tuple[int, Dict[str, Any]]


def _error(status: int, error: str, message: Optional[str] = None) -> Response:
    body = {"error": error}  # type: Dict[str, Any]
    if message is not None:
        body["message"] = message
    return status, body


class FeedApp:
    """Routes requests to answers. No sockets: handle() is a pure-ish function.

    verifier(authorization_header_value) -> viewer DID or None. It must not
    raise, but if it does we treat the reader as anonymous.
    """

    def __init__(
        self,
        service_did: str,
        feed_uris: Sequence[str],
        adapter: FeedAdapter,
        verifier: Callable[[Optional[str]], Optional[str]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.service_did = service_did
        self.feed_uris = list(feed_uris)
        self.adapter = adapter
        self.verifier = verifier
        self.clock = clock
        self.hostname = service_did[len("did:web:"):]

    def handle(self, method: str, path: str, headers: Dict[str, str]) -> Response:
        if method not in ("GET", "HEAD"):
            return _error(405, "MethodNotAllowed")
        parts = urlsplit(path)
        if parts.path == "/.well-known/did.json":
            return 200, did_document(self.hostname)
        if parts.path == "/xrpc/" + DESCRIBE_NSID:
            return 200, describe(self.service_did, self.feed_uris)
        if parts.path == "/xrpc/" + SKELETON_NSID:
            return self._skeleton(parse_qs(parts.query), headers)
        if parts.path.startswith("/xrpc/"):
            return _error(501, "MethodNotImplemented")
        return _error(404, "NotFound")

    def _skeleton(self, query: Dict[str, List[str]], headers: Dict[str, str]) -> Response:
        def first(name: str) -> Optional[str]:
            values = query.get(name)
            return values[0] if values else None

        feed = first("feed")
        if not feed:
            return _error(400, "InvalidRequest", "feed is required")
        if feed not in self.feed_uris:
            return _error(400, "UnsupportedAlgorithm", "Unsupported algorithm")
        limit = DEFAULT_LIMIT
        raw_limit = first("limit")
        if raw_limit is not None:
            try:
                limit = max(1, min(MAX_LIMIT, int(raw_limit)))
            except ValueError:
                return _error(400, "InvalidRequest", "limit must be an integer")
        cursor = first("cursor")
        if cursor:
            try:
                parse_cursor(cursor)
            except ValueError:
                return _error(400, "InvalidRequest", "malformed cursor")
        else:
            cursor = None

        started = self.clock()
        # A bad or missing token is not an error: the reader is just anonymous.
        viewer = None  # type: Optional[str]
        auth = None
        for key, value in headers.items():
            if key.lower() == "authorization":
                auth = value
                break
        if auth:
            try:
                viewer = self.verifier(auth)
            except Exception:
                viewer = None
        try:
            interests = self.adapter.interests(viewer)
            result = self.adapter.posts_for(interests, cursor, limit)
        except Exception as exc:
            # Class name only: the message could contain a reader's list.
            log.warning("feed request failed: %s", type(exc).__name__)
            return _error(500, "InternalServerError", "internal error")
        body = {"feed": list(result.get("feed", []))}  # type: Dict[str, Any]
        if result.get("cursor") is not None:
            body["cursor"] = result["cursor"]
        # One privacy-safe line: no symbols, no DIDs.
        log.info(
            "feed %s (token %s) interests=%d posts=%d ms=%d",
            "verified" if viewer else "anonymous",
            "sent" if auth else "absent",
            len(interests),
            len(body["feed"]),
            int((self.clock() - started) * 1000),
        )
        return 200, body


# --------------------------------------------------------- http wrapper


def make_http_handler(app: FeedApp):
    """Build a request-handler class that serves `app` as JSON."""

    class Handler(BaseHTTPRequestHandler):
        # Drop a connection that goes quiet, so it can't hold a thread forever.
        timeout = CONNECTION_TIMEOUT

        def _serve(self) -> None:
            status, body = app.handle(self.command, self.path, dict(self.headers))
            payload = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = _serve

        def log_message(self, format: str, *args: Any) -> None:
            # The default prints the full URL; ours could carry a cursor.
            pass

    return Handler
