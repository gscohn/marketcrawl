"""Who is asking? Checking a Bluesky "service auth" token.

When someone opens our custom feed, their Bluesky app can attach a small signed
token (a JWT) that says "this request comes from account X". This file checks
that token, so the feed can show X their own list. It is the only place we
trust anything the caller says about themselves.

The pieces, in plain words:
- decode_multikey / encode_multikey: turn the text form of a public key (as it
  appears in an account's DID document) into a key object, and back.
- safe_host / safe_fetch_json: fetch a JSON document from the internet, but
  refuse addresses that point back inside our own machine or network (so a
  stranger can't trick us into poking at private things).
- DidResolver: looks up an account's DID document (which holds its public
  signing key), remembers answers for a while, and limits how often we go out
  to the network.
- verify_service_jwt: the checker itself. It never raises: any problem at all
  just means "not verified", and the caller serves the reader as anonymous.

This file is domain-neutral: it knows nothing about what the feed contains.
"""

from __future__ import annotations

import base64
import binascii
import collections
import http.client
import ipaddress
import json
import re
import socket
import ssl
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import (
    encode_dss_signature,
)

from sportscrawl.http import USER_AGENT, FetchError

# ---------------------------------------------------------------- constants

MAX_AUTH_HEADER = 8192  # bytes; a real token is far smaller
CLOCK_SKEW_SECONDS = 30  # how far off the two clocks may be
EXPECTED_LXM = "app.bsky.feed.getFeedSkeleton"
BAD_TYPS = frozenset({"at+jwt", "refresh+jwt", "dpop+jwt"})  # other kinds of token

DID_CACHE_TTL = 3600  # remember a good DID document for an hour
DID_NEGATIVE_TTL = 60  # remember a failed lookup for a minute
DID_CACHE_MAX = 5000
MAX_RESOLVES_PER_MINUTE = 60  # total outbound DID fetches, across everyone
MAX_DOC_BYTES = 65536
FETCH_TIMEOUT = (3, 5)  # (connect, read) seconds
# Each timeout above is per step, so a server could drip one byte at a time
# forever. This is the cap on the WHOLE download.
FETCH_DEADLINE_SECONDS = 8
# A forced re-fetch (key rotation check) only happens if the saved copy is at
# least this old, so a stranger can't use it to make us hammer the directory.
FORCE_REFETCH_MIN_AGE = 60  # seconds

PLC_DIRECTORY = "https://plc.directory"

# The two curves Bluesky accounts use, and the alg name each goes with.
_ALG_CURVE = {"ES256K": "secp256k1", "ES256": "secp256r1"}
_CURVES = {"secp256k1": ec.SECP256K1, "secp256r1": ec.SECP256R1}
# Group orders (n). A "low-S" signature has s <= n/2.
_ORDERS = {
    "secp256k1": int(
        "FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141", 16
    ),
    "secp256r1": int(
        "FFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551", 16
    ),
}
# Multicodec prefixes (as varint bytes) for compressed public keys.
_CODEC_PREFIX = {
    "secp256k1": b"\xe7\x01",
    "secp256r1": b"\x80\x24",
}

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B64URL = re.compile(r"^[A-Za-z0-9_-]*$")
_PLC_ID = re.compile(r"^[a-z2-7]{24}$")
_LABEL = re.compile(r"^[a-z0-9-]{1,63}$")


# --------------------------------------------------------------- multikey


def _b58decode(text: str) -> bytes:
    """Base58 (bitcoin alphabet) to bytes. Written here to avoid a dependency."""
    number = 0
    for char in text:
        index = _B58.find(char)
        if index < 0:
            raise ValueError("bad base58 character")
        number = number * 58 + index
    body = number.to_bytes((number.bit_length() + 7) // 8, "big")
    # Each leading '1' stands for one leading zero byte.
    zeros = len(text) - len(text.lstrip("1"))
    return b"\x00" * zeros + body


def _b58encode(data: bytes) -> str:
    number = int.from_bytes(data, "big")
    out = ""
    while number:
        number, rest = divmod(number, 58)
        out = _B58[rest] + out
    zeros = len(data) - len(data.lstrip(b"\x00"))
    return "1" * zeros + out


def decode_multikey(text: str) -> Tuple[str, ec.EllipticCurvePublicKey]:
    """Read a "publicKeyMultibase" string. Returns (curve_name, public_key).

    Layout: 'z' (base58btc), then a 2-byte codec tag, then a 33-byte
    compressed point. Anything unexpected raises ValueError.
    """
    if not isinstance(text, str) or not text.startswith("z"):
        raise ValueError("multikey must start with z")
    raw = _b58decode(text[1:])
    for curve_name, prefix in _CODEC_PREFIX.items():
        if raw.startswith(prefix):
            point = raw[len(prefix):]
            if len(point) != 33:
                raise ValueError("wrong key length")
            try:
                key = ec.EllipticCurvePublicKey.from_encoded_point(
                    _CURVES[curve_name](), point
                )
            except Exception:
                raise ValueError("not a valid curve point")
            return curve_name, key
    raise ValueError("unknown key codec")


def encode_multikey(curve_name: str, public_key: ec.EllipticCurvePublicKey) -> str:
    """The reverse of decode_multikey (used by tests and diagnostics)."""
    if curve_name not in _CODEC_PREFIX:
        raise ValueError("unknown curve")
    point = public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.CompressedPoint
    )
    return "z" + _b58encode(_CODEC_PREFIX[curve_name] + point)


# ------------------------------------------------------------ safe fetching


def safe_host(host: str) -> bool:
    """Is this a plain public-looking DNS name we are willing to contact?

    Rejects anything that could point inside our own network: IP literals,
    localhost, ports, paths, user@host tricks, and a few private-only suffixes.
    """
    if not isinstance(host, str) or not host or len(host) > 253:
        return False
    if host != host.lower():
        return False
    if any(c in host for c in "%:/@[]\\ ?#"):
        return False
    labels = host.split(".")
    if len(labels) < 2:
        return False
    for label in labels:
        if not _LABEL.match(label) or label.startswith("-") or label.endswith("-"):
            return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    if labels[-1].isdigit():  # looks like a number, e.g. a weird IPv4 form
        return False
    if labels[-1] in ("localhost", "local", "internal", "arpa"):
        return False
    return True


def _address_ok(address: str) -> bool:
    """Only truly public addresses pass. is_global is False for private,
    loopback, link-local, reserved and "shared" (carrier-grade NAT, also used by
    some VPNs) ranges; multicast is refused too."""
    ip = ipaddress.ip_address(address.split("%")[0])
    return ip.is_global and not ip.is_multicast


# We only ever try this many of the addresses a name resolves to, so a name
# with dozens of dead addresses can't keep us busy.
MAX_CONNECT_ADDRESSES = 2


def _clamp(step_timeout: float, time_left: Optional[Callable[[], float]]) -> float:
    """A step may take its own timeout, but never longer than what is left of
    the whole deadline. If nothing is left we give up right here."""
    if time_left is None:
        return step_timeout
    left = time_left()
    if left <= 0:
        raise FetchError("too slow")
    return min(step_timeout, left)


def _open_tls(
    host: str,
    port: int = 443,
    register: Optional[Callable[[socket.socket], None]] = None,
    time_left: Optional[Callable[[], float]] = None,
) -> socket.socket:
    """Open a checked, encrypted connection to `host` (the production way).

    Plain words: we look the name up ourselves, refuse the whole answer if ANY
    address in it is not a truly public one, and then connect to the very IP
    we just checked. Because we never ask DNS a second time, a hostile DNS
    server can't show us a safe address for the check and a private one for
    the connection ("DNS rebinding"). The certificate and the host name are
    still verified by the default TLS settings.

    `register` is told about each socket BEFORE it connects, so the watchdog
    can shut it down even while the connect or TLS handshake is stuck.
    `time_left` says how many seconds of the overall deadline remain; every
    step's timeout is clamped to it.
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise FetchError("dns failure")
    if not infos or not all(_address_ok(info[4][0]) for info in infos):
        raise FetchError("refused address")
    last_error = None  # type: Optional[Exception]
    for family, kind, proto, _name, address in infos[:MAX_CONNECT_ADDRESSES]:
        raw = socket.socket(family, kind, proto)
        try:
            if register is not None:
                register(raw)
            raw.settimeout(_clamp(FETCH_TIMEOUT[0], time_left))
            raw.connect(address)  # the IP we validated, not the name
            raw.settimeout(_clamp(FETCH_TIMEOUT[1], time_left))
            context = ssl.create_default_context()  # keeps certificate checks
            # Wrap first, shake hands second: that way we can register the
            # wrapped socket (which now owns the connection) before the
            # handshake can get stuck.
            wrapped = context.wrap_socket(
                raw, server_hostname=host, do_handshake_on_connect=False
            )
            raw = wrapped
            if register is not None:
                register(wrapped)
            wrapped.settimeout(_clamp(FETCH_TIMEOUT[1], time_left))
            wrapped.do_handshake()
            return wrapped
        except Exception as exc:
            last_error = exc
            try:
                raw.close()
            except Exception:
                pass
            if isinstance(exc, FetchError):
                raise
    raise FetchError("connect failed: %s" % type(last_error).__name__)


# At most this many downloads may be in flight at once; extra callers fail fast
# instead of piling up threads behind slow servers.
MAX_CONCURRENT_FETCHES = 8
_fetch_slots = threading.BoundedSemaphore(MAX_CONCURRENT_FETCHES)
_READ_PIECE = 4096


class _OwnSocketConnection(http.client.HTTPSConnection):
    """An https connection that never closes the socket we handed it.

    ELI5: when a server says "Connection: close", Python's http library shuts
    the socket as soon as the reply's headers arrive. We still need that
    socket afterwards, to cap each read with a timeout and so the watchdog can
    cut a slow download off. So this version just lets go of the socket, and
    safe_fetch_json closes it itself at the very end.
    """

    def close(self) -> None:
        self.sock = None
        response = self._HTTPConnection__response
        if response is not None:
            self._HTTPConnection__response = None
            response.close()


def safe_fetch_json(
    url: str,
    opener: Callable[..., socket.socket] = _open_tls,
    deadline: Optional[float] = None,
) -> Dict[str, Any]:
    """GET a small JSON object over HTTPS, refusing anything inward-facing.

    HTTPS only, no redirects (a 3xx counts as a failure), only status 200, and
    the body is read in small pieces and cut off at MAX_DOC_BYTES. Raises
    FetchError for any problem.

    The whole thing (lookup, connect, headers, body) must finish within
    `deadline` seconds (default FETCH_DEADLINE_SECONDS). A little watchdog
    timer cuts the socket when time is up, which makes any read that is stuck
    waiting for a slow server fail right away.

    `opener(host, port, register, time_left)` makes the connection; tests
    swap it for a plain local one. The
    default checks every address and connects to the checked IP (see _open_tls).
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme != "https" or parts.netloc != host or not safe_host(host):
        raise FetchError("refused url")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    if not _fetch_slots.acquire(blocking=False):
        raise FetchError("too many fetches at once")
    holder = {}  # type: Dict[str, Any]
    timed_out = threading.Event()
    total = float(FETCH_DEADLINE_SECONDS if deadline is None else deadline)
    ends_at = time.monotonic() + total

    def time_left() -> float:
        return ends_at - time.monotonic()

    def register(new_sock: socket.socket) -> None:
        # Remember the socket the moment it exists (before it connects), so
        # the watchdog can reach it. If time already ran out, cut it now.
        holder["sock"] = new_sock
        if timed_out.is_set():
            cut_off()

    def cut_off() -> None:
        timed_out.set()
        sock = holder.get("sock")
        if sock is not None:
            try:
                # Call the plain-socket version directly: it works even while
                # another thread is blocked inside a TLS read.
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except Exception:
                pass

    timer = threading.Timer(total, cut_off)
    timer.daemon = True
    conn = None
    try:
        timer.start()  # inside the try: if it fails, the slot is still freed
        try:
            sock = opener(host, 443, register, time_left)
            holder["sock"] = sock
            if timed_out.is_set():
                cut_off()
                raise FetchError("too slow")
            conn = _OwnSocketConnection(host, 443, timeout=FETCH_TIMEOUT[1])
            conn.sock = sock  # already connected: http.client won't dial again
            sock.settimeout(_clamp(FETCH_TIMEOUT[1], time_left))
            conn.request(
                "GET",
                path,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                    "Connection": "close",
                },
            )
            sock.settimeout(_clamp(FETCH_TIMEOUT[1], time_left))
            response = conn.getresponse()
            if response.status != 200:  # includes every redirect (3xx)
                raise FetchError("bad status")
            body = b""
            while True:
                sock.settimeout(_clamp(FETCH_TIMEOUT[1], time_left))
                chunk = response.read(_READ_PIECE)
                if not chunk:
                    break
                body += chunk
                if len(body) > MAX_DOC_BYTES:
                    raise FetchError("document too large")
        except FetchError:
            if timed_out.is_set():
                raise FetchError("too slow")
            raise
        except (OSError, http.client.HTTPException):
            raise FetchError("too slow" if timed_out.is_set() else "request failed")
        if timed_out.is_set():  # the cut-off made the read end early
            raise FetchError("too slow")
    finally:
        timer.cancel()
        if conn is not None:
            conn.close()
        sock = holder.get("sock")
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        _fetch_slots.release()
    try:
        data = json.loads(body.decode("utf-8"))
    except ValueError:
        raise FetchError("not json")
    if not isinstance(data, dict):
        raise FetchError("not an object")
    return data


# ------------------------------------------------------------ DID resolver


@dataclass(frozen=True)
class DidDoc:
    did: str
    signing_key_multibase: str
    pds_url: Optional[str]


def parse_did_doc(did: str, doc: Any) -> Optional[DidDoc]:
    """Pull the signing key and PDS address out of a DID document (pure)."""
    if not isinstance(doc, dict) or doc.get("id") != did:
        return None
    key = None
    for method in doc.get("verificationMethod") or []:
        if (
            isinstance(method, dict)
            and method.get("id") in (did + "#atproto", "#atproto")
            and method.get("type") == "Multikey"
            and isinstance(method.get("publicKeyMultibase"), str)
        ):
            key = method["publicKeyMultibase"]
            break
    if key is None:
        return None
    pds = None
    for service in doc.get("service") or []:
        if (
            isinstance(service, dict)
            and service.get("id") in (did + "#atproto_pds", "#atproto_pds")
            and service.get("type") == "AtprotoPersonalDataServer"
            and isinstance(service.get("serviceEndpoint"), str)
        ):
            endpoint = service["serviceEndpoint"]
            parts = urlsplit(endpoint)
            if (
                parts.scheme == "https"
                and parts.hostname
                and parts.netloc == parts.hostname
                and safe_host(parts.hostname)
            ):
                pds = "https://" + parts.hostname
            break
    return DidDoc(did, key, pds)


class DidResolver:
    """Look up account DID documents, with caching and a politeness limit."""

    def __init__(
        self,
        fetch_json: Callable[[str], Dict[str, Any]] = safe_fetch_json,
        clock: Callable[[], float] = None,
        ttl: int = DID_CACHE_TTL,
    ) -> None:
        self._fetch = fetch_json
        self._clock = clock or time.time
        self._ttl = ttl
        self._lock = threading.Lock()
        # did -> (expires_at, DidDoc or None, fetched_at); oldest entries first.
        self._cache = collections.OrderedDict()  # type: collections.OrderedDict
        self._fetch_times = collections.deque()  # type: collections.deque

    def _url_for(self, did: str) -> Optional[str]:
        if did.startswith("did:plc:"):
            if _PLC_ID.match(did[len("did:plc:"):]):
                return "%s/%s" % (PLC_DIRECTORY, did)
            return None
        if did.startswith("did:web:"):
            host = did[len("did:web:"):]
            if safe_host(host):
                return "https://%s/.well-known/did.json" % host
        return None

    def _store(self, did: str, doc: Optional[DidDoc], ttl: float, now: float) -> None:
        self._cache.pop(did, None)
        self._cache[did] = (now + ttl, doc, now)
        while len(self._cache) > DID_CACHE_MAX:
            self._cache.popitem(last=False)  # drop the oldest

    def resolve(self, did: str, force: bool = False) -> Optional[DidDoc]:
        """Return the account's DidDoc, or None if unknown/unsafe/rate limited."""
        if not isinstance(did, str):
            return None
        url = self._url_for(did)
        if url is None:
            return None
        now = self._clock()
        with self._lock:
            entry = self._cache.get(did)
            if entry is not None and entry[0] > now:
                # A forced look is only worth it when the saved copy is old
                # enough that the key may really have changed since. A copy
                # fetched moments ago (even in this same request) is final.
                if (
                    not force
                    or entry[1] is None
                    or now - entry[2] < FORCE_REFETCH_MIN_AGE
                ):
                    return entry[1]
            # Politeness limit on real outbound fetches.
            while self._fetch_times and self._fetch_times[0] <= now - 60:
                self._fetch_times.popleft()
            if len(self._fetch_times) >= MAX_RESOLVES_PER_MINUTE:
                return None
            self._fetch_times.append(now)
        # Fetch outside the lock so one slow lookup doesn't block everyone.
        doc = None
        try:
            doc = parse_did_doc(did, self._fetch(url))
        except Exception:
            doc = None
        with self._lock:
            old = self._cache.get(did)
            if doc is None and force and old is not None and old[1] is not None:
                # A failed forced look must not wipe out a good saved copy.
                return None
            self._store(did, doc, self._ttl if doc else DID_NEGATIVE_TTL, now)
        return doc


# -------------------------------------------------------------- the checker


def _b64(part: str) -> bytes:
    if not _B64URL.match(part):
        raise ValueError("bad base64url")
    try:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    except (binascii.Error, ValueError):
        raise ValueError("bad base64url")


def _json_object(part: str) -> Dict[str, Any]:
    value = json.loads(_b64(part).decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("not an object")
    return value


def _signature_ok(
    doc: Optional[DidDoc], alg: str, signing_input: bytes, signature: bytes
) -> bool:
    if doc is None:
        return False
    try:
        curve_name, key = decode_multikey(doc.signing_key_multibase)
        if curve_name != _ALG_CURVE[alg]:
            return False
        r = int.from_bytes(signature[:32], "big")
        s = int.from_bytes(signature[32:], "big")
        if r == 0 or s == 0 or s > _ORDERS[curve_name] // 2:  # low-S only
            return False
        key.verify(
            encode_dss_signature(r, s), signing_input, ec.ECDSA(hashes.SHA256())
        )
        return True
    except (InvalidSignature, ValueError):
        return False
    except Exception:
        return False


def verify_service_jwt(
    token: Optional[str],
    *,
    audience: str,
    lxm: str,
    resolver: DidResolver,
    now: int,
) -> Optional[str]:
    """Return the verified account DID, or None. Never raises.

    `token` is the value of the HTTP Authorization header ("Bearer <jwt>").
    `audience` is our own did:web. `now` is epoch seconds.
    """
    try:
        return _verify(token, audience, lxm, resolver, now)
    except Exception as exc:
        # Class name only: a message could quote part of the token.
        log.info("token not verified: error %s", type(exc).__name__)
        return None


def _reject(reason: str, payload=None) -> None:
    """Log why a token was turned down, then say "not verified" (None).

    ELI5: a silent "no" made a real reader look anonymous with no clue why.
    This writes the reason plus the token's aud and lxm (which service and
    which request it was made for). Never the token, never who it names.
    """
    aud = lxm = None
    if isinstance(payload, dict):
        aud, lxm = payload.get("aud"), payload.get("lxm")
    log.info("token not verified: %s (aud=%s lxm=%s)", reason, aud, lxm)
    return None


def _verify(token, audience, lxm, resolver, now) -> Optional[str]:
    if not isinstance(token, str) or len(token.encode("utf-8", "replace")) > MAX_AUTH_HEADER:
        return _reject('header too long or missing', payload if 'payload' in locals() else None)
    scheme, _, jwt = token.partition(" ")
    if scheme != "Bearer" or not jwt or " " in jwt:
        return _reject('not a Bearer token', payload if 'payload' in locals() else None)
    parts = jwt.split(".")
    if len(parts) != 3:
        return _reject('not three parts', payload if 'payload' in locals() else None)
    try:
        header = _json_object(parts[0])
        payload = _json_object(parts[1])
        signature = _b64(parts[2])
    except ValueError:  # includes bad JSON and bad utf-8
        return _reject('bad encoding', payload if 'payload' in locals() else None)
    alg = header.get("alg")
    if not isinstance(alg, str) or alg not in _ALG_CURVE:
        return _reject('unsupported alg', payload if 'payload' in locals() else None)
    if header.get("typ") in BAD_TYPS:
        return _reject('refused typ', payload if 'payload' in locals() else None)
    if len(signature) != 64:
        return _reject('bad signature length', payload if 'payload' in locals() else None)
    iss = payload.get("iss")
    if (
        not isinstance(iss, str)
        or "#" in iss
        or not (iss.startswith("did:plc:") or iss.startswith("did:web:"))
    ):
        return _reject('bad iss', payload if 'payload' in locals() else None)
    if payload.get("aud") not in (audience, audience + "#bsky_fg"):
        return _reject('wrong aud', payload if 'payload' in locals() else None)
    exp = payload.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, int):
        return _reject('bad exp', payload if 'payload' in locals() else None)
    if now > exp + CLOCK_SKEW_SECONDS:
        return _reject('expired', payload if 'payload' in locals() else None)
    if "iat" in payload:
        iat = payload["iat"]
        if isinstance(iat, bool) or not isinstance(iat, (int, float)):
            return _reject('bad iat', payload if 'payload' in locals() else None)
        if iat > now + CLOCK_SKEW_SECONDS:
            return _reject('iat in future', payload if 'payload' in locals() else None)
    if "lxm" in payload and payload["lxm"] != lxm:
        return _reject('wrong lxm', payload if 'payload' in locals() else None)

    signing_input = (parts[0] + "." + parts[1]).encode("ascii")
    if _signature_ok(resolver.resolve(iss), alg, signing_input, signature):
        return iss
    # Maybe the account rotated its key: look again, once, bypassing the cache.
    if _signature_ok(resolver.resolve(iss, force=True), alg, signing_input, signature):
        return iss
    return _reject('signature did not verify', payload if 'payload' in locals() else None)
