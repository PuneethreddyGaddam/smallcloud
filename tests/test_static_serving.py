"""Tests for static app serving and host-based routing middleware (T1.12, T1.15 part 1)."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

import app.proxy.middleware as middleware
import app.proxy.static_site as static_site
import app.route_lookup as route_lookup
from app.config import get_settings
from app.db import Base, dispose_engine, make_engine, make_session_factory
from app.main import app as fastapi_app
from app.models import App, AppKind, AppStatus, Deployment, User
from app.proxy.static_site import MAX_STATIC_BYTES, SECURITY_HEADERS


def _assert_security_headers(headers: object) -> None:
    """Assert that every SECURITY_HEADERS key/value and text/html content-type are present."""
    for key, expected in SECURITY_HEADERS.items():
        assert headers[key] == expected  # type: ignore[index]
    assert headers["content-type"].startswith("text/html")  # type: ignore[index]


@pytest.fixture()
def static_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, sessionmaker[Session], Path, Path]]:
    """Set up isolated SQLite DB, tmp_path code root, and TestClient."""
    root = tmp_path / "apps"
    root.mkdir()
    db_file = tmp_path / "static_test.db"

    monkeypatch.setenv("APPS_DOMAIN", "localhost")
    monkeypatch.setenv("SECRET_KEY", "test-secret-key")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    get_settings.cache_clear()
    dispose_engine()

    engine = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)

    monkeypatch.setattr(static_site, "get_session_factory", lambda: factory)
    monkeypatch.setattr(route_lookup, "get_session_factory", lambda: factory)
    monkeypatch.setattr(static_site, "default_root", lambda: root)

    with TestClient(fastapi_app) as client:
        yield client, factory, root, tmp_path

    dispose_engine()
    engine.dispose()
    get_settings.cache_clear()


def _seed_app(
    factory: sessionmaker[Session],
    root: Path,
    *,
    slug: str = "calm-otter-4821",
    kind: str = AppKind.static.value,
    status: str = AppStatus.stopped.value,
    host_port: int | None = None,
    versions: dict[int, bytes] | None = None,
    code_path_override: str | None = None,
) -> int:
    """Insert a User, App, and optional Deployment rows + files."""
    with factory() as session:
        user = session.query(User).filter_by(email="owner@example.com").first()
        if user is None:
            user = User(email="owner@example.com")
            session.add(user)
            session.flush()

        app_row = App(
            owner_id=user.id,
            slug=slug,
            name="Test App",
            kind=kind,
            status=status,
            host_port=host_port,
        )
        session.add(app_row)
        session.flush()

        if versions:
            for ver, content in versions.items():
                vdir = root / str(app_row.id) / f"v{ver}"
                vdir.mkdir(parents=True, exist_ok=True)
                (vdir / "index.html").write_bytes(content)
                session.add(
                    Deployment(
                        app_id=app_row.id,
                        version=ver,
                        code_path=code_path_override or str(vdir),
                        has_requirements=False,
                    )
                )

        session.commit()
        return app_row.id


# ---------------------------------------------------------------------------
# 1. Required Result: Static Serving & Security Headers
# ---------------------------------------------------------------------------


def test_required_static_serving_and_headers(
    static_env: tuple[TestClient, sessionmaker[Session], Path, Path],
) -> None:
    """1. GET '/', '/index.html', and '/?x=1' serve exact UTF-8 bytes with SECURITY_HEADERS."""
    client, factory, root, _ = static_env
    html_bytes = "<!doctype html><html><body><h1>Héllo 🌍</h1></body></html>".encode()
    _seed_app(factory, root, versions={1: html_bytes})

    for path in ("/", "/index.html", "/?x=1"):
        res = client.get(path, headers={"host": "calm-otter-4821.localhost:8000"})
        assert res.status_code == 200
        assert res.content == html_bytes
        assert res.headers["content-type"] == "text/html; charset=utf-8"
        _assert_security_headers(res.headers)


# ---------------------------------------------------------------------------
# 2. HTTP Methods (HEAD, POST/PUT/DELETE/PATCH)
# ---------------------------------------------------------------------------


def test_head_and_disallowed_methods(
    static_env: tuple[TestClient, sessionmaker[Session], Path, Path],
) -> None:
    """2. HEAD returns matching Content-Length and empty body; write methods return 405."""
    client, factory, root, _ = static_env
    html_bytes = b"<h1>Hello SmallCloud</h1>"
    _seed_app(factory, root, versions={1: html_bytes})
    headers = {"host": "calm-otter-4821.localhost:8000"}

    head_res = client.head("/", headers=headers)
    assert head_res.status_code == 200
    assert head_res.content == b""
    assert head_res.headers["content-length"] == str(len(html_bytes))
    _assert_security_headers(head_res.headers)

    for method in ("POST", "PUT", "DELETE", "PATCH"):
        res = client.request(method, "/", headers=headers)
        assert res.status_code == 405
        assert res.headers["allow"] == "GET, HEAD"
        _assert_security_headers(res.headers)


# ---------------------------------------------------------------------------
# 3. Latest Version Wins
# ---------------------------------------------------------------------------


def test_latest_version_wins(
    static_env: tuple[TestClient, sessionmaker[Session], Path, Path],
) -> None:
    """3. When v1 and v2 exist, v2 is served."""
    client, factory, root, _ = static_env
    _seed_app(factory, root, versions={1: b"<h1>v1</h1>", 2: b"<h1>v2</h1>"})

    res = client.get("/", headers={"host": "calm-otter-4821.localhost:8000"})
    assert res.status_code == 200
    assert res.content == b"<h1>v2</h1>"


# ---------------------------------------------------------------------------
# 4. Not-Found Cases (Friendly 404, No Leaks)
# ---------------------------------------------------------------------------


def test_not_found_slugs_hostile_hosts_and_paths(
    static_env: tuple[TestClient, sessionmaker[Session], Path, Path],
) -> None:
    """4. Unknown slugs, invalid hosts, reserved paths, and non-root paths all return 404."""
    client, factory, root, _ = static_env
    _seed_app(factory, root, versions={1: b"<h1>Live</h1>"})

    # Unknown valid slug
    r_unknown = client.get("/", headers={"host": "missing-slug-9999.localhost:8000"})
    assert r_unknown.status_code == 404
    assert "missing-slug-9999" not in r_unknown.text
    _assert_security_headers(r_unknown.headers)

    # Hostile / invalid hosts (every ASCII hostile host sendable in HTTP headers)
    invalid_hosts = [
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
        "a\x00.localhost",
        "a\n.localhost",
        "a_b.localhost",
    ]
    for bad_host in invalid_hosts:
        r_bad = client.get("/", headers={"host": bad_host})
        assert r_bad.status_code == 404
        assert "calm-otter-4821" not in r_bad.text
        _assert_security_headers(r_bad.headers)

    # Disallowed / reserved paths on a valid app host
    bad_paths = [
        "/other.html",
        "/index.html/",
        "http://testserver//",
        "/%2e%2e/%2e%2e/etc/passwd",
        "/..%2f..%2fetc/passwd",
        "/_platform/storage/x",
        "/_auth/login",
        "/_platform",
        "/_auth",
    ]
    for bad_path in bad_paths:
        r_path = client.get(
            bad_path, headers={"host": "calm-otter-4821.localhost:8000"}
        )
        assert r_path.status_code == 404, (
            f"Expected 404 for {bad_path}, got {r_path.status_code}"
        )
        assert "calm-otter-4821" not in r_path.text
        assert str(root) not in r_path.text
        _assert_security_headers(r_path.headers)


# ---------------------------------------------------------------------------
# 5. Status & Kind Guards (410, 503)
# ---------------------------------------------------------------------------


def test_status_and_kind_guards(
    static_env: tuple[TestClient, sessionmaker[Session], Path, Path],
) -> None:
    """5. Archived -> 410; non-static -> 503; missing file/deployment -> 503."""
    client, factory, root, _ = static_env

    _seed_app(
        factory,
        root,
        slug="archived-app-1",
        status=AppStatus.archived.value,
        versions={1: b"<h1>Old</h1>"},
    )
    r_arch = client.get("/", headers={"host": "archived-app-1.localhost:8000"})
    assert r_arch.status_code == 410
    _assert_security_headers(r_arch.headers)

    _seed_app(
        factory,
        root,
        slug="flask-app-1",
        kind=AppKind.flask.value,
        status=AppStatus.running.value,
        host_port=18000,
    )
    r_flask = client.get("/", headers={"host": "flask-app-1.localhost:8000"})
    assert r_flask.status_code == 503
    _assert_security_headers(r_flask.headers)

    app_deleted_id = _seed_app(
        factory,
        root,
        slug="missing-file-1",
        versions={1: b"<h1>Temp</h1>"},
    )
    (root / str(app_deleted_id) / "v1" / "index.html").unlink()
    r_missing_file = client.get("/", headers={"host": "missing-file-1.localhost:8000"})
    assert r_missing_file.status_code == 503
    _assert_security_headers(r_missing_file.headers)

    _seed_app(factory, root, slug="no-deploy-1", versions=None)
    r_no_dep = client.get("/", headers={"host": "no-deploy-1.localhost:8000"})
    assert r_no_dep.status_code == 503
    _assert_security_headers(r_no_dep.headers)


# ---------------------------------------------------------------------------
# 6. Platform Isolation
# ---------------------------------------------------------------------------


def test_platform_isolation(
    static_env: tuple[TestClient, sessionmaker[Session], Path, Path],
) -> None:
    """6. App hosts never reach platform routes; bare platform hosts keep working."""
    client, factory, root, _ = static_env
    _seed_app(factory, root, versions={1: b"<h1>App</h1>"})

    platform_paths = (
        "/dashboard",
        "/dashboard/apps",
        "/api/apps",
        "/health",
        "/docs",
        "/openapi.json",
        "/redoc",
    )
    for path in platform_paths:
        res = client.get(path, headers={"host": "calm-otter-4821.localhost:8000"})
        assert res.status_code == 404
        _assert_security_headers(res.headers)

    for platform_host in ("localhost:8000", "testserver", "127.0.0.1:8000"):
        h = client.get("/health", headers={"host": platform_host})
        assert h.status_code == 200
        assert h.json() == {"status": "ok"}

        d = client.get("/dashboard", headers={"host": platform_host})
        assert d.status_code == 200


# ---------------------------------------------------------------------------
# 7. Symlink Safety
# ---------------------------------------------------------------------------


def test_symlink_safety(
    static_env: tuple[TestClient, sessionmaker[Session], Path, Path],
) -> None:
    """7. Symlinked index.html or v1 dir outside root is blocked and never leaked."""
    client, factory, root, tmp_path = static_env
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP SECRET CONTENT", encoding="utf-8")

    app_id = _seed_app(factory, root, slug="sym-app-1", versions={1: b"placeholder"})
    target_html = root / str(app_id) / "v1" / "index.html"
    target_html.unlink()

    try:
        target_html.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"OS refused to create symlink: {exc}")

    res = client.get("/", headers={"host": "sym-app-1.localhost:8000"})
    assert res.status_code in (404, 503)
    assert "TOP SECRET CONTENT" not in res.text
    _assert_security_headers(res.headers)


# ---------------------------------------------------------------------------
# 8. Path Rebuilt From Integers Only
# ---------------------------------------------------------------------------


def test_path_rebuilt_from_integers_ignores_code_path(
    static_env: tuple[TestClient, sessionmaker[Session], Path, Path],
) -> None:
    """8. Bogus Deployment.code_path='/etc' is ignored; file is still served from integers."""
    client, factory, root, _ = static_env
    _seed_app(
        factory,
        root,
        slug="int-path-1",
        versions={1: b"<h1>Safe Int Path</h1>"},
        code_path_override="/etc",
    )
    res = client.get("/", headers={"host": "int-path-1.localhost:8000"})
    assert res.status_code == 200
    assert res.content == b"<h1>Safe Int Path</h1>"


# ---------------------------------------------------------------------------
# 9. Unexpected Failure Handling (500 Friendly Page, No Leaks)
# ---------------------------------------------------------------------------


def test_unexpected_errors_return_friendly_500_without_leaks(
    static_env: tuple[TestClient, sessionmaker[Session], Path, Path],
) -> None:
    """9. Unhandled exceptions in lookup_route or read_static_file yield safe 500 pages."""
    _, factory, root, _ = static_env
    _seed_app(factory, root, slug="boom-app-1", versions={1: b"<h1>Ok</h1>"})

    with TestClient(fastapi_app, raise_server_exceptions=False) as safe_client:
        with patch(
            "app.proxy.middleware.lookup_route",
            side_effect=RuntimeError("boom /secret"),
        ):
            r1 = safe_client.get("/", headers={"host": "boom-app-1.localhost:8000"})
        assert r1.status_code == 500
        assert "boom" not in r1.text
        assert "/secret" not in r1.text
        assert "Traceback" not in r1.text
        _assert_security_headers(r1.headers)

        with patch(
            "app.proxy.middleware.read_static_file",
            side_effect=RuntimeError("boom /secret"),
        ):
            r2 = safe_client.get("/", headers={"host": "boom-app-1.localhost:8000"})
        assert r2.status_code == 500
        assert "boom" not in r2.text
        assert "/secret" not in r2.text
        assert "Traceback" not in r2.text
        _assert_security_headers(r2.headers)


# ---------------------------------------------------------------------------
# 10 & 11. Threadpool Dispatch Verification
# ---------------------------------------------------------------------------


def test_lookup_and_read_run_through_to_thread(
    static_env: tuple[TestClient, sessionmaker[Session], Path, Path],
) -> None:
    """11. Middleware dispatches lookup_route and read_static_file via asyncio.to_thread."""
    client, factory, root, _ = static_env
    _seed_app(factory, root, slug="thread-app-1", versions={1: b"<h1>Threaded</h1>"})

    real_to_thread = asyncio.to_thread
    dispatched: list[object] = []

    async def spy_to_thread(func: object, /, *args: object, **kwargs: object) -> object:
        dispatched.append(func)
        return await real_to_thread(func, *args, **kwargs)  # type: ignore[arg-type]

    with patch("app.proxy.middleware.asyncio.to_thread", side_effect=spy_to_thread):
        res = client.get("/", headers={"host": "thread-app-1.localhost:8000"})

    assert res.status_code == 200
    assert dispatched == [
        middleware.lookup_route,
        middleware.read_static_file,
    ]


# ---------------------------------------------------------------------------
# 12. Size Limits (5 MiB OK, > 6 MiB -> 503)
# ---------------------------------------------------------------------------


def test_static_file_size_limits(
    static_env: tuple[TestClient, sessionmaker[Session], Path, Path],
) -> None:
    """12. 5 MiB file is served byte-for-byte; > 6 MiB file returns 503."""
    client, factory, root, _ = static_env

    five_mib = b"x" * (5 * 1024 * 1024)
    _seed_app(factory, root, slug="size-5m", versions={1: five_mib})
    r_ok = client.get("/", headers={"host": "size-5m.localhost:8000"})
    assert r_ok.status_code == 200
    assert r_ok.content == five_mib

    over_six_mib = b"y" * (MAX_STATIC_BYTES + 1)
    _seed_app(factory, root, slug="size-over6m", versions={1: over_six_mib})
    r_big = client.get("/", headers={"host": "size-over6m.localhost:8000"})
    assert r_big.status_code == 503
    _assert_security_headers(r_big.headers)


# ---------------------------------------------------------------------------
# 13. Import Safety
# ---------------------------------------------------------------------------


def test_middleware_import_safety() -> None:
    """13. Importing app.proxy.middleware without SECRET_KEY never reads settings or builds an engine."""
    env = os.environ.copy()
    env.pop("SECRET_KEY", None)

    code = (
        "import app.proxy.middleware\n"
        "import app.config\n"
        "import app.db\n"
        "assert app.config.get_settings.cache_info().currsize == 0\n"
        "assert app.db.get_engine.cache_info().currsize == 0\n"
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
