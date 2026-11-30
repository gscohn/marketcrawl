"""Tests for service-token checking, multikeys and DID lookup (no network)."""

from __future__ import annotations

import base64
import copy
import json
import pathlib

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from sportscrawl import feedgen_auth as fa
from sportscrawl.feedgen_auth import (
    DidDoc,
    DidResolver,
    decode_multikey,
    encode_multikey,
    safe_host,
    verify_service_jwt,
)

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "atproto"
ISS = "did:plc:exampleexampleexampleexa"
AUD = "did:web:feed.example.com"
LXM = "app.bsky.feed.getFeedSkeleton"
NOW = 1_800_000_000
CURVES = {"secp256k1": ec.SECP256K1, "secp256r1": ec.SECP256R1}
ALG = {"secp256k1": "ES256K", "secp256r1": "ES256"}


def _load(name):
    return json.loads((FIXTURES / name).read_text())


def _multikey_from_scalar(curve_name, scalar_hex):
    """Build a key from a fixed test-only scalar and encode its public half."""
    key = ec.derive_private_key(int(scalar_hex, 16), CURVES[curve_name]())
    return key, encode_multikey(curve_name, key.public_key())


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _make_token(key, curve_name, *, header=None, payload=None, tamper=False,
                high_s=False, raw_parts=None, scheme="Bearer"):
    head = {"alg": ALG[curve_name], "typ": "JWT"}
    head.update(header or {})
    body = {"iss": ISS, "aud": AUD, "exp": NOW + 60, "lxm": LXM}
    body.update(payload or {})
    h = _b64(json.dumps(head).encode()) if not isinstance(head, (list, str)) else None
    if raw_parts:
        h, p = raw_parts
    else:
        p = _b64(json.dumps(body).encode())
    signing_input = ("%s.%s" % (h, p)).encode()
    der = key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    n = fa._ORDERS[curve_name]
    if s > n // 2:
        s = n - s  # normalise to low-S first
    if high_s:
        s = n - s
    sig = _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    if tamper:
        p = _b64(json.dumps(dict(body, iss="did:plc:exampleaaaaaaaaaaaaaaaaa")).encode())
    return "%s %s.%s.%s" % (scheme, h, p, sig)


class FakeResolver:
    def __init__(self, *docs):
        self.docs = list(docs)
        self.calls = []

    def resolve(self, did, force=False):
        self.calls.append(force)
        if not self.docs:
            return None
        if force and len(self.docs) > 1:
            return self.docs[1]
        return self.docs[0]


def _setup(curve_name="secp256k1"):
    key = ec.generate_private_key(CURVES[curve_name]())
    mk = encode_multikey(curve_name, key.public_key())
    return key, FakeResolver(DidDoc(ISS, mk, None))


def _verify(token, resolver):
    return verify_service_jwt(token, audience=AUD, lxm=LXM, resolver=resolver, now=NOW)


@pytest.mark.parametrize("curve", ["secp256k1", "secp256r1"])
def test_valid_token(curve):
    key, res = _setup(curve)
    assert _verify(_make_token(key, curve), res) == ISS


def test_bad_alg_and_typ():
    key, res = _setup()
    for alg in ("none", "HS256", "RS256", "es256k"):
        assert _verify(_make_token(key, "secp256k1", header={"alg": alg}), res) is None
    tok = _make_token(key, "secp256k1")
    assert _verify(_make_token(key, "secp256k1", header={"typ": "refresh+jwt"}), res) is None
    assert _verify(tok, res) == ISS


def test_missing_alg():
    key, res = _setup()
    head = _b64(b'{"typ":"JWT"}')
    tok = _make_token(key, "secp256k1", raw_parts=(head, _b64(b"{}")))
    assert _verify(tok, res) is None


def test_curve_mismatch():
    key = ec.generate_private_key(ec.SECP256K1())
    other = ec.generate_private_key(ec.SECP256R1())
    res = FakeResolver(DidDoc(ISS, encode_multikey("secp256r1", other.public_key()), None))
    assert _verify(_make_token(key, "secp256k1"), res) is None


def test_tampered_and_high_s():
    key, res = _setup()
    assert _verify(_make_token(key, "secp256k1", tamper=True), res) is None
    assert _verify(_make_token(key, "secp256k1", high_s=True), res) is None


def test_expiry_window():
    key, res = _setup()
    assert _verify(_make_token(key, "secp256k1", payload={"exp": NOW - 29}), res) == ISS
    assert _verify(_make_token(key, "secp256k1", payload={"exp": NOW - 31}), res) is None


def test_missing_exp_and_future_iat():
    key, res = _setup()
    body = {"iss": ISS, "aud": AUD}
    tok = _make_token(key, "secp256k1",
                      raw_parts=(_b64(b'{"alg":"ES256K"}'), _b64(json.dumps(body).encode())))
    assert _verify(tok, res) is None
    assert _verify(_make_token(key, "secp256k1", payload={"iat": NOW + 31}), res) is None


def test_audience():
    key, res = _setup()
    assert _verify(_make_token(key, "secp256k1", payload={"aud": "did:web:other.example.com"}), res) is None
    assert _verify(_make_token(key, "secp256k1", payload={"aud": AUD + "#bsky_fg"}), res) == ISS


def test_lxm():
    key, res = _setup()
    assert _verify(_make_token(key, "secp256k1", payload={"lxm": "app.bsky.other"}), res) is None
    body = {"iss": ISS, "aud": AUD, "exp": NOW + 60}
    tok = _make_token(key, "secp256k1",
                      raw_parts=(_b64(b'{"alg":"ES256K"}'), _b64(json.dumps(body).encode())))
    assert _verify(tok, res) == ISS


def test_iss_rules():
    key, res = _setup()
    assert _verify(_make_token(key, "secp256k1", payload={"iss": ISS + "#frag"}), res) is None
    assert _verify(_make_token(key, "secp256k1", payload={"iss": "did:key:abc"}), res) is None
    assert _verify(_make_token(key, "secp256k1", payload={"iss": 5}), res) is None


def test_scheme_and_size():
    key, res = _setup()
    assert _verify(_make_token(key, "secp256k1", scheme="Basic"), res) is None
    assert _verify(_make_token(key, "secp256k1", scheme="bearer"), res) is None
    assert _verify("Bearer " + "a" * 9000, res) is None
    assert _verify(None, res) is None


@pytest.mark.parametrize("bad", ["[]", '"x"', "7", "null", "{not json"])
def test_non_object_json_parts(bad):
    key, res = _setup()
    good = _b64(b'{"alg":"ES256K"}')
    assert _verify(_make_token(key, "secp256k1", raw_parts=(_b64(bad.encode()), good)), res) is None
    assert _verify(_make_token(key, "secp256k1", raw_parts=(good, _b64(bad.encode()))), res) is None


def test_malformed_structure():
    key, res = _setup()
    assert _verify("Bearer aaa.bbb", res) is None
    tok = _make_token(key, "secp256k1")
    head, rest = tok.split(".", 1)
    assert _verify(head + "*." + rest, res) is None
    assert _verify(head + "+." + rest, res) is None


def test_key_rotation_refetches_once():
    old = ec.generate_private_key(ec.SECP256K1())
    new = ec.generate_private_key(ec.SECP256K1())
    res = FakeResolver(
        DidDoc(ISS, encode_multikey("secp256k1", old.public_key()), None),
        DidDoc(ISS, encode_multikey("secp256k1", new.public_key()), None),
    )
    assert _verify(_make_token(new, "secp256k1"), res) == ISS
    assert res.calls == [False, True]
    # A wrong signature still refetches at most once.
    res2 = FakeResolver(DidDoc(ISS, encode_multikey("secp256k1", old.public_key()), None))
    assert _verify(_make_token(new, "secp256k1"), res2) is None
    assert res2.calls == [False, True]


# ------------------------------------------------------------- multikeys


def test_multikey_fixture():
    entries = _load("multikeys.json")["entries"]
    assert [e["curve"] for e in entries] == ["secp256k1", "secp256r1"]
    for entry, prefix in zip(entries, ("zQ3s", "zDn")):
        key, text = _multikey_from_scalar(entry["curve"], entry["test_only_private_scalar_hex"])
        assert text == entry["multikey"]
        assert text.startswith(prefix)
        curve, pub = decode_multikey(text)
        assert curve == entry["curve"]
        raw = lambda k: k.public_bytes(  # noqa: E731
            fa.serialization.Encoding.X962, fa.serialization.PublicFormat.CompressedPoint)
        assert raw(pub) == raw(key.public_key())
        assert encode_multikey(curve, pub) == text


def test_multikey_rejections():
    good = _load("multikeys.json")["entries"][0]["multikey"]
    with pytest.raises(ValueError):
        decode_multikey("f" + good[1:])
    with pytest.raises(ValueError):
        decode_multikey("z" + fa._b58encode(b"\x01\x02" + b"\x02" * 33))  # unknown codec
    with pytest.raises(ValueError):
        decode_multikey("z" + fa._b58encode(b"\xe7\x01" + b"\x02" * 20))  # wrong length
    with pytest.raises(ValueError):
        decode_multikey("z0OIl")  # not base58


# -------------------------------------------------------------- resolver


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class Fetcher:
    def __init__(self, docs):
        self.docs = docs
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        doc = self.docs.get(url)
        if doc is None:
            raise fa.FetchError("nope")
        return copy.deepcopy(doc)


PLC_URL = "https://plc.directory/" + ISS
WEB_DID = "did:web:reader.example.com"
WEB_URL = "https://reader.example.com/.well-known/did.json"


def _resolver(docs=None, clock=None):
    docs = docs if docs is not None else {
        PLC_URL: _load("did_plc_doc.json"), WEB_URL: _load("did_web_doc.json")}
    fetcher = Fetcher(docs)
    clock = clock or Clock()
    return DidResolver(fetcher, clock), fetcher, clock


def test_extracts_key_and_pds():
    res, _, _ = _resolver()
    doc = res.resolve(ISS)
    assert doc.signing_key_multibase.startswith("zQ3s") and doc.pds_url == "https://pds.example.com"
    web = res.resolve(WEB_DID)
    assert web.signing_key_multibase.startswith("zDn") and web.pds_url == "https://pds.example.com"


def test_bad_docs():
    wrong_id = _load("did_plc_doc.json")
    wrong_id["id"] = "did:plc:examplebbbbbbbbbbbbbbbbb"
    res, _, _ = _resolver({PLC_URL: wrong_id})
    assert res.resolve(ISS) is None
    wrong_type = _load("did_plc_doc.json")
    wrong_type["verificationMethod"][0]["type"] = "EcdsaSecp256k1VerificationKey2019"
    res, _, _ = _resolver({PLC_URL: wrong_type})
    assert res.resolve(ISS) is None


def test_pds_must_be_safe():
    doc = _load("did_plc_doc.json")
    doc["service"][0]["serviceEndpoint"] = "https://127.0.0.1"
    res, _, _ = _resolver({PLC_URL: doc})
    assert res.resolve(ISS).pds_url is None


def test_cache_expiry_and_negative_cache():
    res, fetcher, clock = _resolver()
    res.resolve(ISS)
    res.resolve(ISS)
    assert len(fetcher.urls) == 1
    clock.t += fa.DID_CACHE_TTL - 1
    res.resolve(ISS)
    assert len(fetcher.urls) == 1
    clock.t += 2
    res.resolve(ISS)
    assert len(fetcher.urls) == 2
    # A forced look right after a fetch is ignored (the copy is brand new)...
    res.resolve(ISS, force=True)
    assert len(fetcher.urls) == 2
    # ...but once the copy is old enough, it really goes out again.
    clock.t += fa.FORCE_REFETCH_MIN_AGE + 1
    res.resolve(ISS, force=True)
    assert len(fetcher.urls) == 3
    # Failures: remembered for DID_NEGATIVE_TTL only.
    res, fetcher, clock = _resolver({})
    assert res.resolve(ISS) is None and res.resolve(ISS) is None
    assert len(fetcher.urls) == 1
    clock.t += fa.DID_NEGATIVE_TTL + 1
    res.resolve(ISS)
    assert len(fetcher.urls) == 2


def test_rate_limit():
    res, fetcher, clock = _resolver({})
    dids = ["did:web:h%d.example.com" % i for i in range(61)]
    for did in dids[:60]:
        res.resolve(did)
    assert len(fetcher.urls) == 60
    assert res.resolve(dids[60]) is None
    assert len(fetcher.urls) == 60
    clock.t += 61
    res.resolve(dids[60])
    assert len(fetcher.urls) == 61


def test_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(fa, "DID_CACHE_MAX", 3)
    monkeypatch.setattr(fa, "MAX_RESOLVES_PER_MINUTE", 1000)
    res, _, _ = _resolver({})
    for i in range(10):
        res.resolve("did:web:h%d.example.com" % i)
    assert len(res._cache) == 3


def _ip(*parts):
    """Build an address from numbers, so no address is written out in this
    public file."""
    return ".".join(str(p) for p in parts)


def test_safe_host():
    for bad in ("localhost", "127.0.0.1", "[::1]", "foo.local", "a.internal",
                "host%3A8080", "host:path", "user@host", "", "a.localhost",
                "x.arpa", "Feed.example.com", _ip(10, 0, 0, 1), "a b.example.com"):
        assert not safe_host(bad), bad
    assert safe_host("feed.example.com")


def test_unsafe_did_web_never_fetched():
    res, fetcher, _ = _resolver({})
    assert res.resolve("did:web:localhost") is None
    assert res.resolve("did:web:example.com%3A8080") is None
    assert res.resolve("did:plc:exampleshort") is None
    assert res.resolve("did:key:zabc") is None
    assert fetcher.urls == []


def test_address_check():
    assert not fa._address_ok("127.0.0.1")
    assert not fa._address_ok(_ip(10, 1, 2, 3))
    assert not fa._address_ok(_ip(169, 254, 1, 1))
    assert not fa._address_ok(_ip(100, 64, 0, 1))  # shared / carrier-grade NAT
    assert not fa._address_ok(_ip(100, 127, 255, 254))
    assert not fa._address_ok("::1")
    assert not fa._address_ok("0.0.0.0")
    assert fa._address_ok(_ip(93, 184, 216, 34))


def test_safe_fetch_refuses_bad_urls_without_network():
    for url in ("http://feed.example.com/x", "https://localhost/x", "https://" + _ip(1, 2, 3, 4) + "/x",
                "https://feed.example.com:8443/x"):
        with pytest.raises(fa.FetchError):
            fa.safe_fetch_json(url)


def test_forced_refetch_never_follows_a_fresh_fetch():
    # The first look fetched the document in this very call chain; asking
    # again "just in case" must not go out to the network a second time.
    res, fetcher, clock = _resolver()
    res.resolve(ISS)
    res.resolve(ISS, force=True)
    res.resolve(ISS, force=True)
    assert len(fetcher.urls) == 1


def test_failed_forced_fetch_keeps_the_good_copy():
    docs = {PLC_URL: _load("did_plc_doc.json")}
    res, fetcher, clock = _resolver(docs)
    good = res.resolve(ISS)
    assert good is not None
    clock.t += fa.FORCE_REFETCH_MIN_AGE + 1
    del docs[PLC_URL]  # the directory now fails
    assert res.resolve(ISS, force=True) is None
    assert len(fetcher.urls) == 2
    # The saved copy survived: a normal look is answered without fetching.
    assert res.resolve(ISS) == good
    assert len(fetcher.urls) == 2


def _drip_server(payload, delay=0.2):
    """A tiny local server that sends `payload` one byte at a time."""
    import socket
    import threading
    import time

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)

    def serve():
        try:
            conn, _ = server.accept()
            conn.recv(4096)  # the request
            for i in range(len(payload)):
                conn.sendall(payload[i:i + 1])
                time.sleep(delay)
            conn.close()
        except OSError:
            pass
        finally:
            server.close()

    threading.Thread(target=serve, daemon=True).start()
    return server.getsockname()[1]


def _plain_opener(port):
    import socket

    def opener(host, _port, _register=None, _time_left=None):
        return socket.create_connection(("127.0.0.1", port), timeout=3)

    return opener


def test_safe_fetch_cuts_off_a_dripping_body():
    import time

    head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n"
    port = _drip_server(head + b"{" + b" " * 200 + b"}")
    started = time.monotonic()
    with pytest.raises(fa.FetchError):
        fa.safe_fetch_json("https://feed.example.com/x", opener=_plain_opener(port), deadline=1)
    assert time.monotonic() - started < 2.5


def test_safe_fetch_cuts_off_dripping_headers():
    import time

    port = _drip_server(b"HTTP/1.1 200 OK\r\n" + b"X-Pad: a\r\n" * 60 + b"\r\n{}")
    started = time.monotonic()
    with pytest.raises(fa.FetchError):
        fa.safe_fetch_json("https://feed.example.com/x", opener=_plain_opener(port), deadline=1)
    assert time.monotonic() - started < 2.5


def test_safe_fetch_reads_a_quick_good_answer():
    body = b'{"ok": true}'
    port = _drip_server(
        b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body, delay=0
    )
    got = fa.safe_fetch_json("https://feed.example.com/x", opener=_plain_opener(port))
    assert got == {"ok": True}


def test_safe_fetch_treats_redirects_as_failures():
    port = _drip_server(b"HTTP/1.1 302 Found\r\nLocation: https://elsewhere.example.com/\r\n\r\n", delay=0)
    with pytest.raises(fa.FetchError, match="bad status"):
        fa.safe_fetch_json("https://feed.example.com/x", opener=_plain_opener(port))


def test_safe_fetch_fails_fast_when_all_slots_are_busy():
    taken = 0
    try:
        while fa._fetch_slots.acquire(blocking=False):
            taken += 1
        with pytest.raises(fa.FetchError, match="too many"):
            fa.safe_fetch_json("https://feed.example.com/x")
    finally:
        for _ in range(taken):
            fa._fetch_slots.release()


def test_production_opener_still_refuses_loopback(monkeypatch):
    import socket

    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *a, **k: [(2, 1, 6, "", ("127.0.0.1", 443))])
    with pytest.raises(fa.FetchError, match="refused address"):
        fa.safe_fetch_json("https://feed.example.com/x")
    # ... and one private address hiding among public ones spoils the lot.
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (2, 1, 6, "", (_ip(93, 184, 216, 34), 443)), (2, 1, 6, "", (_ip(10, 0, 0, 5), 443))])
    with pytest.raises(fa.FetchError, match="refused address"):
        fa.safe_fetch_json("https://feed.example.com/x")


def _assert_all_slots_free():
    taken = 0
    try:
        while fa._fetch_slots.acquire(blocking=False):
            taken += 1
        assert taken == fa.MAX_CONCURRENT_FETCHES
    finally:
        for _ in range(taken):
            fa._fetch_slots.release()


def test_hanging_connect_is_cut_off_and_frees_the_slot():
    import socket
    import time

    pair = []

    def opener(host, _port, register, _time_left):
        # Pretend to be a connect that never finishes: block until the
        # watchdog shuts the registered socket down.
        a, b = socket.socketpair()
        pair.extend([a, b])
        register(a)
        a.recv(1)
        raise OSError("connect aborted")

    started = time.monotonic()
    with pytest.raises(fa.FetchError):
        fa.safe_fetch_json("https://feed.example.com/x", opener=opener, deadline=1)
    assert time.monotonic() - started < 2.5
    for s in pair:
        s.close()
    _assert_all_slots_free()


def test_phase_timeouts_are_clamped_to_the_time_left():
    assert fa._clamp(5, lambda: 0.5) == 0.5
    assert fa._clamp(3, lambda: 10) == 3
    with pytest.raises(fa.FetchError):
        fa._clamp(3, lambda: 0)


def test_only_two_addresses_are_tried(monkeypatch):
    import socket

    infos = [(2, 1, 6, "", (_ip(93, 184, 216, n), 443)) for n in (1, 2, 3, 4)]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: infos)
    tried = []

    class FakeSocket:
        def __init__(self, *a):
            pass

        def settimeout(self, _t):
            pass

        def connect(self, address):
            tried.append(address[0])
            raise OSError("down")

        def close(self):
            pass

    monkeypatch.setattr(socket, "socket", FakeSocket)
    with pytest.raises(fa.FetchError):
        fa.safe_fetch_json("https://feed.example.com/x")
    assert tried == [_ip(93, 184, 216, 1), _ip(93, 184, 216, 2)]
    monkeypatch.undo()
    _assert_all_slots_free()


def test_failed_timer_start_releases_the_slot(monkeypatch):
    import threading

    def boom(self):
        raise RuntimeError("cannot start new thread")

    monkeypatch.setattr(threading.Timer, "start", boom)
    with pytest.raises(RuntimeError):
        fa.safe_fetch_json("https://feed.example.com/x")
    monkeypatch.undo()
    _assert_all_slots_free()


def test_own_socket_connection_leaves_our_socket_open():
    # Regression: http.client closes its socket when a server replies
    # "Connection: close", which broke every real DID lookup (the next
    # settimeout hit a closed socket). Our connection must only let go.
    import socket as _socket
    from sportscrawl.feedgen_auth import _OwnSocketConnection

    a, b = _socket.socketpair()
    try:
        conn = _OwnSocketConnection("example.com", 443)
        conn.sock = a
        conn.close()
        assert conn.sock is None
        assert a.fileno() != -1  # still open: safe_fetch_json closes it later
        a.settimeout(1.0)  # what failed before the fix
    finally:
        a.close()
        b.close()
