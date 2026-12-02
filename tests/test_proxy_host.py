"""Pure unit tests for app.proxy.host (no database, no I/O)."""

from __future__ import annotations

import os
import random
import string
import subprocess
import sys
import time

import pytest

from app.proxy.host import HostMatch, parse_app_host
from app.slugs import SLUG_PATTERN, is_valid_slug

# ---------------------------------------------------------------------------
# 1. Valid Platform & App Hosts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "apps_domain", "expected"),
    [
        # apps_domain="localhost"
        (
            "calm-otter-4821.localhost:8000",
            "localhost",
            HostMatch("app", "calm-otter-4821"),
        ),
        ("calm-otter-4821.localhost", "localhost", HostMatch("app", "calm-otter-4821")),
        ("CALM-OTTER-4821.LOCALHOST", "localhost", HostMatch("app", "calm-otter-4821")),
        ("localhost", "localhost", HostMatch("platform", None)),
        ("localhost:8000", "localhost", HostMatch("platform", None)),
        ("localhost.", "localhost", HostMatch("platform", None)),
        ("testserver", "localhost", HostMatch("platform", None)),
        ("127.0.0.1:8000", "localhost", HostMatch("platform", None)),
        ("[::1]:8000", "localhost", HostMatch("platform", None)),
        ("example.com", "localhost", HostMatch("platform", None)),
        ("", "localhost", HostMatch("platform", None)),
        (None, "localhost", HostMatch("platform", None)),
        (123, "localhost", HostMatch("platform", None)),
        # apps_domain="example.test" and Mixed-Case / leading dot normalization
        (
            "calm-otter-4821.example.test:8000",
            "example.test",
            HostMatch("app", "calm-otter-4821"),
        ),
        (
            "calm-otter-4821.example.test",
            "Example.Test",
            HostMatch("app", "calm-otter-4821"),
        ),
        (
            "calm-otter-4821.example.test",
            ".example.test",
            HostMatch("app", "calm-otter-4821"),
        ),
        ("example.test", ".Example.Test", HostMatch("platform", None)),
        # Bad apps_domain -> always platform
        ("calm-otter-4821.localhost", "", HostMatch("platform", None)),
        ("calm-otter-4821.localhost", "   ", HostMatch("platform", None)),
        ("calm-otter-4821.localhost", ".", HostMatch("platform", None)),
        ("calm-otter-4821.localhost", None, HostMatch("platform", None)),
        ("calm-otter-4821.localhost", ".\u00e9xample.com", HostMatch("platform", None)),
    ],
)
def test_parse_app_host_valid_and_platform(
    host: object,
    apps_domain: str,
    expected: HostMatch,
) -> None:
    """1. Valid app subdomains, bare platform hosts, and non-matching domains."""
    assert parse_app_host(host, apps_domain) == expected  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Invalid App Hosts & Look-alike Isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "host",
    [
        "www.localhost",
        "api.localhost",
        "admin.localhost",
        "a.b.localhost",
        "calm-otter-4821.localhost.",
        ".localhost",
        "-a.localhost",
        "a-.localhost",
        "x" * 64 + ".localhost",
        "a..localhost",
        "calm-otter-4821.localhost:",
        "calm-otter-4821.localhost:abc",
        "calm-otter-4821.localhost:99999",
        "calm-otter-4821.localhost:0",
        "calm-otter-4821.localhost:80:90",
        "calm-otter-4821@evil.localhost",
        "a b.localhost",
        "a%2eb.localhost",
        "a/b.localhost",
        "a\\b.localhost",
        "\u00fcn\u00ef.localhost",
        "\u212aalm-otter-4821.localhost",
        "a\x00.localhost",
        "a\n.localhost",
        "a_b.localhost",
    ],
)
def test_invalid_app_hosts(host: str) -> None:
    """2a. Hostile or reserved subdomains inside apps_domain return invalid_app."""
    assert parse_app_host(host, "localhost") == HostMatch("invalid_app", None)


def test_outside_domain_with_hostile_chars_is_platform() -> None:
    """2b. Hosts outside apps_domain never become app or invalid_app."""
    assert parse_app_host("a\x00.example.com", "localhost") == HostMatch(
        "platform", None
    )


# ---------------------------------------------------------------------------
# 3. Length & Performance Limits
# ---------------------------------------------------------------------------


def test_long_hosts_never_raise_and_stay_fast() -> None:
    """3. 300-char and 100,000-char hosts return platform quickly."""
    assert parse_app_host("a" * 300, "localhost") == HostMatch("platform", None)

    huge = ("a" * 100_000) + ".localhost"
    t0 = time.perf_counter()
    res = parse_app_host(huge, "localhost")
    elapsed = time.perf_counter() - t0
    assert res == HostMatch("platform", None)
    assert elapsed < 0.5


# ---------------------------------------------------------------------------
# 4. Fuzz / Property Check
# ---------------------------------------------------------------------------


def test_random_hosts_property() -> None:
    """4. 2,000 random mixed-alphabet hosts never raise; any 'app' result is a valid slug."""
    rng = random.Random(42)
    alphabet = string.ascii_letters + string.digits + "-.:/@\x00\n\t\u212a\u00fc"
    suffixes = ["", ".localhost", ".localhost:8000", ".example.com"]

    for _ in range(2_000):
        body = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 80)))
        candidate = body + rng.choice(suffixes)
        match = parse_app_host(candidate, "localhost")
        assert match.kind in {"platform", "app", "invalid_app"}
        if match.kind == "app":
            assert match.slug is not None
            assert SLUG_PATTERN.fullmatch(match.slug) is not None
            assert is_valid_slug(match.slug)
        else:
            assert match.slug is None


# ---------------------------------------------------------------------------
# 5. Import Safety
# ---------------------------------------------------------------------------


def test_import_safety() -> None:
    """5. Importing app.proxy.host without SECRET_KEY avoids config/db/models."""
    env = os.environ.copy()
    env.pop("SECRET_KEY", None)

    code = (
        "import sys\n"
        "import app.proxy.host\n"
        "assert 'app.config' not in sys.modules\n"
        "assert 'app.db' not in sys.modules\n"
        "assert 'app.models' not in sys.modules\n"
        "print('ok')\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "ok"
