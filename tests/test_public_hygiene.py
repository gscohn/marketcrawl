"""This repo is public: no addresses, real accounts or emails in new files."""

from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent

PATTERNS = [
    "sportscrawl/feedgen*.py", "sportscrawl/market_feedgen.py",
    "tests/test_feedgen*.py", "tests/test_market_feedgen.py", "tests/test_public_hygiene.py",
    "tests/fixtures/atproto/*", "tests/fixtures/bsky/*",
    "lexicons/*", "feedgen.py", "watchlist.py", "run_market_feedgen.py",
    "deploy/market/marketcrawl-feedgen.service", "deploy/market/Caddyfile.feedgen.example",
]

IPV4 = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.])")
PLC = re.compile(r"did:plc:([a-z0-9]*)")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
# Written in pieces so this file does not contain them itself.
LOCAL_PATHS = ("/" + "Users/", "/Vol" + "umes/")
# Any home folder except the generic deploy user's ("/home/marketcrawl").
OTHER_HOME = re.compile("/" + "home/(?!marketcrawl\\b)")
HOSTNAME = re.compile(r"\b[a-z0-9-]+\.(?:com|net|org|io|app|dev|xyz)\b")


def _files():
    found = []
    for pattern in PATTERNS:
        found += [p for p in ROOT.glob(pattern) if p.is_file()]
    assert len(found) > 12
    return found


def test_no_ips_real_dids_or_emails():
    for path in _files():
        text = path.read_text()
        for ip in IPV4.findall(text):
            assert ip in ("127.0.0.1", "0.0.0.0"), (path.name, ip)
        for tail in PLC.findall(text):
            assert tail == "" or tail.startswith("example"), (path.name, tail)
        assert not EMAIL.search(text), path.name
        for prefix in LOCAL_PATHS:
            assert prefix not in text, path.name
        assert not OTHER_HOME.search(text), path.name


def test_deploy_files_name_no_host():
    for name in ("marketcrawl-feedgen.service", "Caddyfile.feedgen.example"):
        text = (ROOT / "deploy" / "market" / name).read_text()
        assert not HOSTNAME.search(text), name
        assert all(ip == "127.0.0.1" for ip in IPV4.findall(text)), name


def test_deploy_scripts_do_not_mention_feedgen():
    for name in ("setup_market_server.sh", "deploy_market.sh"):
        assert "feedgen" not in (ROOT / "deploy" / "market" / name).read_text()
