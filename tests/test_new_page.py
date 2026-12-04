"""Tests for the temporary paste-to-deploy page at /new (T1.17)."""

from __future__ import annotations

import html
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import app.deploy
from app.api.new_page import (
    MAX_PASTED_CODE_BYTES,
    PAGE_HEADERS,
    guess_filename,
    is_same_origin_request,
)
from app.code_store import MAX_REQUIREMENTS_BYTES
from app.config import get_settings
from app.db import Base, dispose_engine, get_engine, get_session_factory
from app.deploy import PLACEHOLDER_OWNER_EMAIL
from app.main import app as fastapi_app
from app.models import App, Deployment, User
from app.runtime.fake import FakeRuntime


def _assert_page_headers(headers: object) -> None:
    """Assert that every PAGE_HEADERS entry and text/html content-type are present."""
    for key, expected in PAGE_HEADERS.items():
        assert headers[key] == expected  # type: ignore[index]
    assert headers["content-type"].startswith("text/html")  # type: ignore[index]


def _assert_no_leaks(body_text: str, tmp_path: Path) -> None:
    """Assert that an HTML response never leaks paths, tracebacks, or SQL."""
    lower = body_text.lower()
    assert str(tmp_path).lower() not in lower
    for forbidden in (
        "c:\\",
        "\\users\\",
        "traceback",
        'file "',
        "select ",
        "insert ",
        "sqlite",
    ):
        assert forbidden not in lower, f"Leaked {forbidden!r} in response"


def _assert_nothing_created(data_dir: Path) -> None:
    """Assert that no App/Deployment rows or app files were created."""
    with get_session_factory()() as session:
        assert session.scalars(select(App)).all() == []
        assert session.scalars(select(Deployment)).all() == []
    apps_dir = data_dir / "apps"
    assert not apps_dir.exists() or list(apps_dir.iterdir()) == []


@pytest.fixture()
def page_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, FakeRuntime, Path, Path]]:
    """Configure an isolated SQLite DB, DATA_DIR, APPS_DOMAIN, and FakeRuntime."""
    data_dir = tmp_path / "data"
    db_file = tmp_path / "new_page_test.db"

    monkeypatch.setenv("SECRET_KEY", "test-secret-key")
    monkeypatch.setenv("APPS_DOMAIN", "localhost")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")

    get_settings.cache_clear()
    dispose_engine()

    engine = get_engine()
    Base.metadata.create_all(engine)

    fake = FakeRuntime()
    fastapi_app.state.runtime = fake

    with TestClient(fastapi_app) as client:
        yield client, fake, data_dir, tmp_path

    fastapi_app.state.runtime = None
    dispose_engine()
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 1 & 2. Required Result & End-to-End Static Serving
# ---------------------------------------------------------------------------


def test_get_and_post_new_page_static_and_end_to_end(
    page_env: tuple[TestClient, FakeRuntime, Path, Path],
) -> None:
    """1 & 2. GET /new renders form; POST deploys HTML, commits, and serves via Host."""
    client, fake, data_dir, _ = page_env

    get_res = client.get("/new")
    assert get_res.status_code == 200
    _assert_page_headers(get_res.headers)
    assert get_res.headers["referrer-policy"] == "same-origin"
    assert 'method="post"' in get_res.text
    assert 'action="/new"' in get_res.text
    assert 'name="name"' in get_res.text
    assert 'name="kind"' in get_res.text
    assert 'name="code"' in get_res.text
    assert 'name="requirements"' in get_res.text
    assert "Deploy" in get_res.text

    pasted_html = "<h1>Hello</h1>"
    post_res = client.post(
        "/new",
        data={"name": "Demo", "kind": "auto", "code": pasted_html},
    )
    assert post_res.status_code == 200
    _assert_page_headers(post_res.headers)
    assert "Demo" in post_res.text
    assert "This is a web page, so it is live right now." in post_res.text
    assert fake.calls == []

    # Verify in a brand-new session that deploy_new_app committed App + Deployment
    with get_session_factory()() as fresh_session:
        app_row = fresh_session.scalar(select(App))
        assert app_row is not None
        assert app_row.name == "Demo"
        assert app_row.kind == "static"
        assert app_row.status == "stopped"

        dep_row = fresh_session.scalar(
            select(Deployment).where(Deployment.app_id == app_row.id)
        )
        assert dep_row is not None
        assert dep_row.version == 1

        stored_file = data_dir / "apps" / str(app_row.id) / "v1" / "index.html"
        assert stored_file.read_bytes() == pasted_html.encode("utf-8")
        slug = app_row.slug
        expected_link = f"http://{slug}.localhost:8000"
        assert expected_link in post_res.text

    # 2. End-to-end: request the deployed app via its subdomain Host header
    served = client.get("/", headers={"host": f"{slug}.localhost"})
    assert served.status_code == 200
    assert served.content == pasted_html.encode("utf-8")


# ---------------------------------------------------------------------------
# 3. Python Deploy & Requirements Handling
# ---------------------------------------------------------------------------


def test_post_python_with_requirements_and_ignore_for_html(
    page_env: tuple[TestClient, FakeRuntime, Path, Path],
) -> None:
    """3. Python code runs FakeRuntime and stores requirements; HTML ignores requirements."""
    client, fake, data_dir, _ = page_env
    flask_code = "from flask import Flask\napp = Flask(__name__)\n"
    reqs_text = "flask==3.0.0\n"

    res_py = client.post(
        "/new",
        data={
            "name": "Flask Demo",
            "kind": "auto",
            "code": flask_code,
            "requirements": reqs_text,
        },
    )
    assert res_py.status_code == 200
    _assert_page_headers(res_py.headers)
    assert "Your app is running." in res_py.text

    with get_session_factory()() as session:
        py_app = session.scalar(select(App).where(App.name == "Flask Demo"))
        assert py_app is not None
        assert py_app.kind == "flask"
        assert py_app.status == "running"
        assert (data_dir / "apps" / str(py_app.id) / "v1" / "main.py").read_bytes() == (
            flask_code.encode("utf-8")
        )
        assert (
            data_dir / "apps" / str(py_app.id) / "v1" / "requirements.txt"
        ).read_bytes() == reqs_text.encode("utf-8")
        assert ("start", py_app.slug) in fake.calls
        assert ("wait_until_ready", py_app.slug) in fake.calls

    # Requirements are ignored silently for HTML deploys
    res_html = client.post(
        "/new",
        data={
            "name": "Static With Reqs",
            "kind": "html",
            "code": "<h1>Pure HTML</h1>",
            "requirements": "flask==3.0.0\n",
        },
    )
    assert res_html.status_code == 200
    with get_session_factory()() as session:
        html_app = session.scalar(select(App).where(App.name == "Static With Reqs"))
        assert html_app is not None
        assert html_app.kind == "static"
        dep = session.scalar(select(Deployment).where(Deployment.app_id == html_app.id))
        assert dep is not None
        assert dep.has_requirements is False
        assert not (
            data_dir / "apps" / str(html_app.id) / "v1" / "requirements.txt"
        ).exists()


# ---------------------------------------------------------------------------
# 4. guess_filename Pure Unit Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "kind", "expected"),
    [
        ("<!doctype html>", "auto", "index.html"),
        ("  \n<h1>x</h1>", "auto", "index.html"),
        ("<svg/>", "auto", "index.html"),
        ("print(1)", "auto", "main.py"),
        ("# <b>", "auto", "main.py"),
        ("", "auto", "main.py"),
        ("x = '<'", "auto", "main.py"),
        ("print(1)", "html", "index.html"),
        ("<!doctype html><h1>hi</h1>", "python", "main.py"),
        ("<h1>unknown kind</h1>", "weird-kind", "index.html"),
        ("print(1)", "", "main.py"),
    ],
)
def test_guess_filename_cases(code: str, kind: str, expected: str) -> None:
    """4. guess_filename classifies auto/html/python and unknown kinds safely."""
    assert guess_filename(code, kind) == expected


# ---------------------------------------------------------------------------
# 5. CRLF Normalization & Non-ASCII Round-Trip
# ---------------------------------------------------------------------------


def test_crlf_normalized_and_non_ascii_roundtrip(
    page_env: tuple[TestClient, FakeRuntime, Path, Path],
) -> None:
    """5. CRLF line endings normalize to LF and non-ASCII bytes round-trip cleanly."""
    client, _, data_dir, _ = page_env
    raw_code = "<!doctype html>\r\n<html>\r<body>Héllo 🌍</body>\r\n</html>"
    expected_bytes = "<!doctype html>\n<html>\n<body>Héllo 🌍</body>\n</html>".encode()

    res = client.post(
        "/new",
        data={"name": "Unicode App", "kind": "auto", "code": raw_code},
    )
    assert res.status_code == 200

    with get_session_factory()() as session:
        app_row = session.scalar(select(App))
        assert app_row is not None
        slug = app_row.slug
        saved = (data_dir / "apps" / str(app_row.id) / "v1" / "index.html").read_bytes()
        assert saved == expected_bytes

    served = client.get("/", headers={"host": f"{slug}.localhost"})
    assert served.status_code == 200
    assert served.content == expected_bytes


# ---------------------------------------------------------------------------
# 6 & 13. Form Validation Errors & No-Leaks Checks
# ---------------------------------------------------------------------------


def test_form_errors_preserve_input_and_create_nothing(
    page_env: tuple[TestClient, FakeRuntime, Path, Path],
) -> None:
    """6 & 13. Validation, size, syntax, and runtime errors re-render form cleanly."""
    client, _, data_dir, tmp_path = page_env

    cases: list[tuple[dict[str, str], int, str]] = [
        ({"name": "My app", "kind": "auto", "code": ""}, 422, "paste some code"),
        (
            {"name": "My app", "kind": "auto", "code": "   \r\n\t  "},
            422,
            "paste some code",
        ),
        (
            {
                "name": "Big App",
                "kind": "python",
                "code": "a" * (MAX_PASTED_CODE_BYTES + 1),
            },
            413,
            "1 mb",
        ),
        (
            {
                "name": "Big Reqs",
                "kind": "python",
                "code": "print(1)",
                "requirements": "x" * (MAX_REQUIREMENTS_BYTES + 1),
            },
            413,
            "100 kb",
        ),
        ({"name": "   ", "kind": "auto", "code": "<h1>Hi</h1>"}, 422, "app name"),
        (
            {"name": "x" * 101, "kind": "auto", "code": "<h1>Hi</h1>"},
            422,
            "1 to 100 characters",
        ),
        (
            {
                "name": "Broken Py",
                "kind": "python",
                "code": "def (:\n",
                "requirements": "flask==3.0.0\n",
            },
            422,
            "mistake near line 1",
        ),
    ]

    for form_data, expected_status, expected_msg_fragment in cases:
        res = client.post("/new", data=form_data)
        assert res.status_code == expected_status
        _assert_page_headers(res.headers)
        _assert_no_leaks(res.text, tmp_path)
        assert expected_msg_fragment in res.text.lower()
        if form_data["name"].strip():
            assert form_data["name"][:20] in res.text
        if form_data.get("requirements") and len(form_data["requirements"]) < 1000:
            assert form_data["requirements"] in res.text
        if form_data["code"].strip() and len(form_data["code"]) < 1000:
            assert html.escape(form_data["code"]) in res.text
        _assert_nothing_created(data_dir)

    # Runtime None blocks Python deploy (503) while HTML deploy still succeeds (200)
    fastapi_app.state.runtime = None
    py_503 = client.post(
        "/new",
        data={"name": "Need Runner", "kind": "python", "code": "print(1)"},
    )
    assert py_503.status_code == 503
    _assert_page_headers(py_503.headers)
    _assert_no_leaks(py_503.text, tmp_path)
    assert "not ready" in py_503.text.lower()
    assert "Need Runner" in py_503.text
    _assert_nothing_created(data_dir)

    html_ok = client.post(
        "/new",
        data={"name": "Static Works", "kind": "html", "code": "<h1>Works</h1>"},
    )
    assert html_ok.status_code == 200
    _assert_page_headers(html_ok.headers)


# ---------------------------------------------------------------------------
# 7. XSS Escaping on Form Errors and Success Page
# ---------------------------------------------------------------------------


def test_xss_input_is_always_escaped(
    page_env: tuple[TestClient, FakeRuntime, Path, Path],
) -> None:
    """7. Script tags in name and code are escaped on both form errors and new_done."""
    client, _, _, _ = page_env
    xss_name = "<script>alert(1)</script>"
    xss_code = "def (:\n</textarea><script>alert(2)</script>"

    err_res = client.post(
        "/new",
        data={"name": xss_name, "kind": "python", "code": xss_code},
    )
    assert err_res.status_code == 422
    assert "<script>alert" not in err_res.text
    assert "</textarea><script>" not in err_res.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in err_res.text
    assert "&lt;/textarea&gt;&lt;script&gt;alert(2)&lt;/script&gt;" in err_res.text

    ok_res = client.post(
        "/new",
        data={"name": xss_name, "kind": "html", "code": "<h1>Safe page</h1>"},
    )
    assert ok_res.status_code == 200
    assert "<script>alert" not in ok_res.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in ok_res.text


# ---------------------------------------------------------------------------
# 8. Same-Origin Check (Unit Table & HTTP Integration)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sec_fetch_site", "origin", "host", "expected"),
    [
        # Sec-Fetch-Site present takes precedence
        ("same-origin", "null", "localhost:8000", True),
        ("SAME-ORIGIN", "null", "localhost:8000", True),
        (" same-origin ", "http://evil.example", "localhost:8000", True),
        ("cross-site", "http://localhost:8000", "localhost:8000", False),
        ("same-site", "http://localhost:8000", "localhost:8000", False),
        ("none", "http://localhost:8000", "localhost:8000", False),
        ("", "http://localhost:8000", "localhost:8000", False),
        # No Sec-Fetch-Site, no Origin (curl / CLI) -> allowed
        (None, None, "localhost:8000", True),
        (None, None, None, True),
        # No Sec-Fetch-Site, Origin present -> strict http(s) + netloc == host
        (None, "http://localhost:8000", "localhost:8000", True),
        (None, "https://LOCALHOST:8000", "localhost:8000", True),
        (None, "null", "localhost:8000", False),
        (None, "NULL", "localhost:8000", False),
        (None, "http://evil.example", "localhost:8000", False),
        (None, "http://localhost:8000.evil.com", "localhost:8000", False),
        (None, "javascript:alert(1)", "localhost:8000", False),
        (None, "ftp://localhost:8000", "localhost:8000", False),
        (None, "http://localhost:8000", None, False),
        (None, "http://[invalid", "localhost:8000", False),
        # Non-str inputs never raise and return False
        (123, None, "localhost:8000", False),
        (None, 123, "localhost:8000", False),
        (None, "http://localhost:8000", 123, False),
        (b"same-origin", None, "localhost:8000", False),
    ],
)
def test_is_same_origin_request_table(
    sec_fetch_site: object,
    origin: object,
    host: object,
    expected: bool,
) -> None:
    """8a. Pure unit table for is_same_origin_request."""
    assert (
        is_same_origin_request(sec_fetch_site, origin, host)  # type: ignore[arg-type]
        is expected
    )


def test_same_origin_check(
    page_env: tuple[TestClient, FakeRuntime, Path, Path],
) -> None:
    """8b. Browser Sec-Fetch-Site and Origin rules on POST /new."""
    client, _, data_dir, tmp_path = page_env

    # Blocked Sec-Fetch-Site values even when Origin matches Host
    for blocked_sfs in ("cross-site", "same-site", "none"):
        blocked = client.post(
            "/new",
            headers={
                "sec-fetch-site": blocked_sfs,
                "origin": "http://localhost:8000",
                "host": "localhost:8000",
            },
            data={"name": "Blocked", "kind": "html", "code": "<h1>No</h1>"},
        )
        assert blocked.status_code == 403
        _assert_page_headers(blocked.headers)
        _assert_no_leaks(blocked.text, tmp_path)
        assert "This form can only be sent from this site." in blocked.text
        _assert_nothing_created(data_dir)

    # No Sec-Fetch-Site: Origin null or cross-origin -> 403 and nothing created
    for bad_origin in ("http://evil.example", "null"):
        evil = client.post(
            "/new",
            headers={"origin": bad_origin},
            data={"name": "Evil", "kind": "html", "code": "<h1>No</h1>"},
        )
        assert evil.status_code == 403
        _assert_page_headers(evil.headers)
        _assert_no_leaks(evil.text, tmp_path)
        assert "This form can only be sent from this site." in evil.text
        _assert_nothing_created(data_dir)

    # Browser behavior: Chrome sends Origin: null with Sec-Fetch-Site: same-origin
    browser_ok = client.post(
        "/new",
        headers={
            "origin": "null",
            "sec-fetch-site": "same-origin",
            "host": "localhost:8000",
        },
        data={"name": "Browser App", "kind": "html", "code": "<h1>Chrome</h1>"},
    )
    assert browser_ok.status_code == 200
    _assert_page_headers(browser_ok.headers)
    with get_session_factory()() as session:
        created = session.scalar(select(App).where(App.name == "Browser App"))
        assert created is not None

    # No Sec-Fetch-Site: matching Origin -> 200; no Origin -> 200
    same_origin = client.post(
        "/new",
        headers={"origin": "http://testserver"},
        data={"name": "Same Origin", "kind": "html", "code": "<h1>Yes</h1>"},
    )
    assert same_origin.status_code == 200

    no_origin = client.post(
        "/new",
        data={"name": "No Origin", "kind": "html", "code": "<h1>Yes</h1>"},
    )
    assert no_origin.status_code == 200


# ---------------------------------------------------------------------------
# 9. Server-Side Placeholder Owner Cannot Be Overridden
# ---------------------------------------------------------------------------


def test_owner_email_form_field_is_ignored(
    page_env: tuple[TestClient, FakeRuntime, Path, Path],
) -> None:
    """9. Any owner_email sent in POST /new is ignored in favor of placeholder owner."""
    client, _, _, _ = page_env

    res = client.post(
        "/new",
        data={
            "name": "Owned App",
            "kind": "html",
            "code": "<h1>Hi</h1>",
            "owner_email": "someone@else.com",
        },
    )
    assert res.status_code == 200

    with get_session_factory()() as session:
        spoofed = session.scalar(select(User).where(User.email == "someone@else.com"))
        assert spoofed is None
        app_row = session.scalar(select(App))
        assert app_row is not None
        assert app_row.owner.email == PLACEHOLDER_OWNER_EMAIL


# ---------------------------------------------------------------------------
# 10 & 11. Host Isolation & Disallowed Methods
# ---------------------------------------------------------------------------


def test_host_isolation_and_disallowed_methods(
    page_env: tuple[TestClient, FakeRuntime, Path, Path],
) -> None:
    """10 & 11. App hosts return middleware 404 on /new; platform hosts serve form; PUT/DELETE/PATCH -> 405."""
    client, _, _, _ = page_env

    app_host_res = client.get("/new", headers={"host": "calm-otter-4821.localhost"})
    assert app_host_res.status_code == 404
    assert "App not found" in app_host_res.text
    assert 'action="/new"' not in app_host_res.text

    for platform_host in ("localhost:8000", "testserver", "127.0.0.1:8000"):
        res = client.get("/new", headers={"host": platform_host})
        assert res.status_code == 200
        assert 'action="/new"' in res.text

    for method in ("PUT", "DELETE", "PATCH"):
        method_res = client.request(method, "/new")
        assert method_res.status_code == 405


# ---------------------------------------------------------------------------
# 12. Link Shape Parity with POST /api/apps
# ---------------------------------------------------------------------------


def test_success_link_matches_api_apps_url_shape(
    page_env: tuple[TestClient, FakeRuntime, Path, Path],
) -> None:
    """12. The success link on /new has the exact same URL shape as POST /api/apps."""
    client, _, _, _ = page_env
    html = b"<h1>Parity</h1>"

    api_res = client.post(
        "/api/apps",
        files={"file": ("index.html", html, "text/html")},
        data={"name": "API App"},
    )
    assert api_res.status_code == 201
    api_body = api_res.json()

    page_res = client.post(
        "/new",
        data={"name": "Page App", "kind": "html", "code": html.decode("utf-8")},
    )
    assert page_res.status_code == 200

    with get_session_factory()() as session:
        page_app = session.scalar(select(App).where(App.name == "Page App"))
        assert page_app is not None
        page_slug = page_app.slug

    api_url_normalized = api_body["url"].replace(api_body["slug"], "<slug>")
    match = re.search(
        rf"http://{re.escape(page_slug)}\.localhost(?::\d+)?",
        page_res.text,
    )
    assert match is not None
    assert match.group(0).replace(page_slug, "<slug>") == api_url_normalized


# ---------------------------------------------------------------------------
# 13. Unexpected Exception -> Friendly 500 Without Leaks
# ---------------------------------------------------------------------------


def test_unexpected_exception_returns_friendly_500_without_leaks(
    page_env: tuple[TestClient, FakeRuntime, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """13. Unhandled errors inside deploy_new_app render friendly 500 form with no leaks."""
    client, _, _, tmp_path = page_env

    def boom(**kwargs: object) -> object:  # noqa: ARG001
        raise RuntimeError("boom /secret")

    monkeypatch.setattr(app.deploy, "deploy_new_app", boom)

    res = client.post(
        "/new",
        data={"name": "Crash Test", "kind": "html", "code": "<h1>Hi</h1>"},
    )
    assert res.status_code == 500
    _assert_page_headers(res.headers)
    _assert_no_leaks(res.text, tmp_path)
    assert "Something went wrong on our side. Please try again." in res.text
    assert "boom" not in res.text
    assert "/secret" not in res.text
    assert "Crash Test" in res.text


# ---------------------------------------------------------------------------
# 14. Template Static Safety Checks
# ---------------------------------------------------------------------------


def test_templates_have_no_script_or_safe_filter() -> None:
    """14. new.html and new_done.html must never contain <script> or |safe."""
    templates_dir = Path(__file__).resolve().parents[1] / "app" / "templates"
    for template_name in ("new.html", "new_done.html"):
        text = (templates_dir / template_name).read_text(encoding="utf-8")
        assert "<script" not in text.lower(), f"<script found in {template_name}"
        assert "|safe" not in text, f"|safe found in {template_name}"


# ---------------------------------------------------------------------------
# 15. Smoke Test of Existing Routes
# ---------------------------------------------------------------------------


def test_existing_routes_smoke(
    page_env: tuple[TestClient, FakeRuntime, Path, Path],
) -> None:
    """15. Existing /health, /dashboard, and POST /api/apps routes keep working."""
    client, _, _, _ = page_env

    assert client.get("/health").status_code == 200
    assert client.get("/dashboard").status_code == 200
    api_res = client.post(
        "/api/apps",
        files={"file": ("hello.html", b"<h1>Smoke</h1>", "text/html")},
    )
    assert api_res.status_code == 201


# ---------------------------------------------------------------------------
# 16. Import Safety
# ---------------------------------------------------------------------------


def test_new_page_import_safety() -> None:
    """16. Importing app.api.new_page without SECRET_KEY leaves settings and engine uninitialized."""
    env = os.environ.copy()
    env.pop("SECRET_KEY", None)

    code = (
        "import app.api.new_page\n"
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
