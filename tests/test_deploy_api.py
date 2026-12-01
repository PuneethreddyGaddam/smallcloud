"""API tests for POST /api/apps, deploy orchestration, and dashboard/health smoke checks (T1.13, A1.3)."""

from __future__ import annotations

import asyncio
import inspect
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import app.deploy
from app.code_store import MAX_FILE_BYTES, MAX_REQUIREMENTS_BYTES
from app.config import get_settings
from app.db import Base, dispose_engine, get_engine, get_session_factory
from app.deploy import PLACEHOLDER_OWNER_EMAIL, deploy_new_app
from app.main import app
from app.models import App, Deployment, User
from app.runtime.base import RuntimeFailure
from app.runtime.fake import FakeRuntime


def _assert_error_shape(body: object) -> dict[str, str]:
    """Assert that a DeployError JSON body has strictly {"error": {code, message, suggestion}}."""
    assert isinstance(body, dict)
    assert set(body.keys()) == {"error"}, f"Expected only 'error' key, got: {body}"
    err = body["error"]
    assert isinstance(err, dict)
    assert set(err.keys()) == {"code", "message", "suggestion"}, (
        f"Expected exact keys code/message/suggestion, got: {err}"
    )
    for key in ("code", "message", "suggestion"):
        assert isinstance(err[key], str) and err[key].strip(), (
            f"error.{key} must be a non-empty string, got: {err[key]!r}"
        )
    return err


def _assert_no_leaks(body_text: str) -> None:
    """Assert that an HTTP error body never leaks tracebacks, SQL, or host paths."""
    lower = body_text.lower()
    for forbidden in (
        "traceback",
        'file "',
        "oserror",
        "integrityerror",
        "sqlalchemy",
        "select ",
        "insert ",
        "c:\\",
        "/tmp/",
        "/secret/",
        "app/deploy.py",
    ):
        assert forbidden not in lower, (
            f"Leaked {forbidden!r} in error body: {body_text}"
        )


@pytest.fixture()
def client_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, FakeRuntime, Path]]:
    """Configure an isolated SQLite DB, DATA_DIR, and FakeRuntime per test."""
    data_dir = tmp_path / "data"
    db_file = tmp_path / "deploy_test.db"

    monkeypatch.setenv("SECRET_KEY", "test-secret-key")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")

    get_settings.cache_clear()
    dispose_engine()

    engine = get_engine()
    Base.metadata.create_all(engine)

    fake = FakeRuntime()
    app.state.runtime = fake

    with TestClient(app) as client:
        yield client, fake, data_dir

    app.state.runtime = None
    dispose_engine()
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 1. Smoke Checks (Health & Dashboard Unchanged)
# ---------------------------------------------------------------------------


def test_health_and_dashboard_smoke(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """1. Dashboard routes and GET /health still work cleanly."""
    client, _, _ = client_env

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}

    dash = client.get("/dashboard")
    assert dash.status_code == 200
    assert "Your apps" in dash.text

    frag = client.get("/dashboard/apps")
    assert frag.status_code == 200


def test_legacy_deploy_route_removed(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """2. Old POST /api/deploy endpoint is removed in favor of POST /api/apps."""
    client, _, _ = client_env
    res = client.post(
        "/api/deploy",
        files={"file": ("app.py", b"print(1)", "text/x-python")},
        data={"owner_email": "owner@example.com"},
    )
    assert res.status_code == 404


# ---------------------------------------------------------------------------
# 2. Deploy Happy Paths with FakeRuntime
# ---------------------------------------------------------------------------


def test_deploy_flask_app_success(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """3. POST /api/apps deploys a Flask app, starts FakeRuntime, and stores folder code_path."""
    client, fake, data_dir = client_env
    code = b"from flask import Flask\napp = Flask(__name__)\n"

    res = client.post(
        "/api/apps",
        files={"file": ("my_flask.py", code, "text/x-python")},
        data={"owner_email": "Alice@Example.com", "name": "My Flask App"},
    )
    assert res.status_code == 201
    body = res.json()
    assert body["name"] == "My Flask App"
    assert body["kind"] == "flask"
    assert body["status"] == "running"
    assert body["has_requirements"] is False
    assert body["slug"] in body["url"]

    slug = body["slug"]
    assert fake.status(slug) == "running"
    assert ("start", slug) in fake.calls
    assert ("wait_until_ready", slug) in fake.calls

    with get_session_factory()() as session:
        app_row = session.scalar(select(App).where(App.slug == slug))
        assert app_row is not None
        assert app_row.status == "running"
        assert app_row.host_port == 18000

        dep = session.scalar(select(Deployment).where(Deployment.app_id == app_row.id))
        assert dep is not None
        expected_folder = (data_dir / "apps" / str(app_row.id) / "v1").resolve()
        assert Path(dep.code_path).resolve() == expected_folder
        assert (expected_folder / "main.py").is_file()


def test_deploy_streamlit_with_requirements(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """4. POST /api/apps saves requirements.txt on disk and detects streamlit."""
    client, fake, data_dir = client_env
    code = b"import streamlit as st\nst.write('hello')\n"
    reqs = b"pandas==2.2.0\n"

    res = client.post(
        "/api/apps",
        files={
            "file": ("app.py", code, "text/x-python"),
            "requirements": ("requirements.txt", reqs, "text/plain"),
        },
        data={"owner_email": "bob@example.com"},
    )
    assert res.status_code == 201
    body = res.json()
    assert body["kind"] == "streamlit"
    assert body["status"] == "running"
    assert body["has_requirements"] is True
    assert fake.status(body["slug"]) == "running"

    req_file = data_dir / "apps" / str(body["id"]) / "v1" / "requirements.txt"
    assert req_file.read_bytes() == reqs


def test_deploy_static_html_app(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """5. POST /api/apps deploys a static HTML file with host_port=None and never touches runtime."""
    client, fake, data_dir = client_env
    html = b"<!doctype html><html><body><h1>Hi</h1></body></html>"

    res = client.post(
        "/api/apps",
        files={"file": ("landing.html", html, "text/html")},
    )
    assert res.status_code == 201
    body = res.json()
    assert body["kind"] == "static"
    assert body["status"] == "stopped"
    assert fake.calls == []

    with get_session_factory()() as session:
        app_row = session.scalar(select(App).where(App.slug == body["slug"]))
        assert app_row is not None
        assert app_row.status == "stopped"
        assert app_row.host_port is None
        saved_html = data_dir / "apps" / str(app_row.id) / "v1" / "index.html"
        assert saved_html.read_bytes() == html


def test_deploy_static_html_with_runtime_none_succeeds(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """5b. Static HTML deploy with app.state.runtime=None returns 201, stopped, files stored."""
    client, _, data_dir = client_env
    app.state.runtime = None
    html = b"<!doctype html><html><body><h1>Static Only</h1></body></html>"

    res = client.post(
        "/api/apps",
        files={"file": ("hello.html", html, "text/html")},
    )
    assert res.status_code == 201
    body = res.json()
    assert body["kind"] == "static"
    assert body["status"] == "stopped"
    saved_html = data_dir / "apps" / str(body["id"]) / "v1" / "index.html"
    assert saved_html.read_bytes() == html


def test_deploy_flask_with_runtime_none_returns_503(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """6. Non-static (Flask/FastAPI) deploy with runtime=None returns 503 and creates nothing."""
    client, _, data_dir = client_env
    app.state.runtime = None

    res = client.post(
        "/api/apps",
        files={"file": ("app.py", b"from flask import Flask\napp = Flask(__name__)\n")},
    )
    assert res.status_code == 503
    err = _assert_error_shape(res.json())
    assert err["code"] == "runtime_unavailable"

    with get_session_factory()() as session:
        assert session.scalars(select(App)).all() == []
        assert session.scalars(select(Deployment)).all() == []
    assert not (data_dir / "apps").exists()


def test_two_deployments_same_owner_distinct_slugs_and_ports(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """7. Two apps for the placeholder owner share one User row and get distinct slugs and ports."""
    client, _, _ = client_env
    code = b"from flask import Flask\napp = Flask(__name__)\n"

    r1 = client.post(
        "/api/apps",
        files={"file": ("one.py", code, "text/x-python")},
        data={"name": "App One"},
    )
    r2 = client.post(
        "/api/apps",
        files={"file": ("two.py", code, "text/x-python")},
        data={"name": "App Two"},
    )
    assert r1.status_code == 201 and r2.status_code == 201
    b1, b2 = r1.json(), r2.json()
    assert b1["slug"] != b2["slug"]

    with get_session_factory()() as session:
        users = session.scalars(select(User)).all()
        assert len(users) == 1
        assert users[0].email == PLACEHOLDER_OWNER_EMAIL

        apps = session.scalars(select(App).order_by(App.id)).all()
        assert len(apps) == 2
        assert apps[0].host_port == 18000
        assert apps[1].host_port == 18001


def test_client_supplied_owner_email_is_ignored(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """7b. Any owner_email sent in the upload form is ignored; placeholder owner is always used."""
    client, _, _ = client_env
    res = client.post(
        "/api/apps",
        files={"file": ("app.py", b"print(1)", "text/x-python")},
        data={"owner_email": "attacker@evil.com", "name": "Ignored Email App"},
    )
    assert res.status_code == 201

    with get_session_factory()() as session:
        attacker = session.scalar(select(User).where(User.email == "attacker@evil.com"))
        assert attacker is None
        app_row = session.scalar(select(App).where(App.slug == res.json()["slug"]))
        assert app_row is not None
        assert app_row.owner.email == PLACEHOLDER_OWNER_EMAIL


# ---------------------------------------------------------------------------
# 3. Validation & Error Handling (with No-Leaks Checks)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "content", "name", "expected_status"),
    [
        ("malware.exe", b"MZ", "App", 415),
        ("../../etc/passwd.py", b"print(1)", "App", 422),
        ("CON.py", b"print(1)", "App", 422),
        ("empty.py", b"", "App", 422),
        ("huge.py", b"a" * (MAX_FILE_BYTES + 1), "App", 413),
        ("app.py", b"print(1)", "   ", 422),
        ("app.py", b"print(1)", "x" * 101, 422),
        ("app.py", b"print(1)", "my\napp", 422),
        ("app.py", b"print(1)\x00", "App", 422),
        ("app.py", b"\xff\xfe\xfd", "App", 422),
    ],
    ids=[
        "unsupported_ext",
        "path_traversal",
        "windows_reserved",
        "empty_file",
        "oversized_file",
        "blank_name",
        "name_too_long",
        "name_with_newline",
        "file_with_nul_byte",
        "file_invalid_utf8",
    ],
)
def test_reject_invalid_uploads_no_leaks(
    client_env: tuple[TestClient, FakeRuntime, Path],
    filename: str,
    content: bytes,
    name: str,
    expected_status: int,
) -> None:
    """8. Invalid uploads return expected 4xx with plain-language detail and zero leaks."""
    client, fake, _ = client_env
    res = client.post(
        "/api/apps",
        files={"file": (filename, content, "application/octet-stream")},
        data={"name": name},
    )
    assert res.status_code == expected_status
    _assert_error_shape(res.json())
    _assert_no_leaks(res.text)
    assert fake.calls == []


def test_reject_invalid_requirements_no_leaks(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """9. Invalid requirements.txt uploads are rejected cleanly with zero leaks."""
    client, _, _ = client_env

    cases = [
        (
            "page.html",
            b"<h1>Hi</h1>",
            "requirements.txt",
            b"flask\n",
            422,
        ),
        (
            "app.py",
            b"print(1)",
            "reqs.txt",
            b"flask\n",
            422,
        ),
        (
            "app.py",
            b"print(1)",
            "requirements.txt",
            b"\xff\xfe",
            422,
        ),
        (
            "app.py",
            b"print(1)",
            "requirements.txt",
            b"x" * (MAX_REQUIREMENTS_BYTES + 1),
            413,
        ),
    ]
    for fname, content, req_name, req_bytes, status in cases:
        res = client.post(
            "/api/apps",
            files={
                "file": (fname, content, "text/plain"),
                "requirements": (req_name, req_bytes, "text/plain"),
            },
            data={"owner_email": "owner@example.com"},
        )
        assert res.status_code == status
        _assert_error_shape(res.json())
        _assert_no_leaks(res.text)


def test_reject_syntax_error_at_detect_stage(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """10. Python syntax errors are caught by app.detect before starting runtime."""
    client, fake, _ = client_env
    res = client.post(
        "/api/apps",
        files={"file": ("broken.py", b"def (:\n", "text/x-python")},
        data={"owner_email": "owner@example.com"},
    )
    assert res.status_code == 422
    err = _assert_error_shape(res.json())
    assert err["code"] == "code_problem"
    assert "mistake near line 1" in err["message"].lower()
    assert err["suggestion"] == "Fix the problem and upload again."
    _assert_no_leaks(res.text)
    assert fake.calls == []


# ---------------------------------------------------------------------------
# 4. Runtime Failures -> Plain-Language Error + Cleanup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "expected_code", "expected_fragment"),
    [
        (
            RuntimeFailure(
                log_tail="ModuleNotFoundError: No module named 'pandas'",
                exit_code=1,
            ),
            "missing_package",
            "requirements.txt",
        ),
        (
            RuntimeFailure(timed_out_waiting_for_port=True),
            "port_not_listening",
            "not ready",
        ),
        (
            RuntimeFailure(oom_killed=True, log_tail="/secret/oom/trace"),
            "out_of_memory",
            "memory",
        ),
    ],
)
def test_runtime_failures_classified_and_cleaned_up(
    client_env: tuple[TestClient, FakeRuntime, Path],
    failure: RuntimeFailure,
    expected_code: str,
    expected_fragment: str,
) -> None:
    """11. RuntimeFailure on start or wait returns FriendlyError, cleans up, and never leaks."""
    client, fake, _ = client_env
    if failure.timed_out_waiting_for_port:
        fake.fail_next_wait(failure)
    else:
        fake.fail_next_start(failure)

    res = client.post(
        "/api/apps",
        files={
            "file": (
                "dash.py",
                b"import streamlit as st\nst.write(1)\n",
            )
        },
        data={"owner_email": "owner@example.com"},
    )
    assert res.status_code == 422
    err = _assert_error_shape(res.json())
    assert err["code"] == expected_code
    assert expected_fragment in f"{err['message']} {err['suggestion']}".lower()
    _assert_no_leaks(res.text)

    with get_session_factory()() as session:
        app_row = session.scalar(select(App))
        assert app_row is not None
        assert app_row.status == "crashed"
        assert fake.status(app_row.slug) == "missing"


# ---------------------------------------------------------------------------
# 5. Slug Race & Atomicity on OSError
# ---------------------------------------------------------------------------


def test_slug_race_retries_and_recovers(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """12. If new_unique_slug collides once due to a race, deploy retries and succeeds."""
    client, _, _ = client_env

    first = client.post(
        "/api/apps",
        files={"file": ("first.py", b"print(1)", "text/x-python")},
        data={"owner_email": "owner@example.com"},
    )
    assert first.status_code == 201
    taken_slug = first.json()["slug"]

    calls = 0

    def flaky_slug(session: object) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return taken_slug
        return "fresh-otter-9999"

    with patch("app.deploy.new_unique_slug", side_effect=flaky_slug):
        second = client.post(
            "/api/apps",
            files={"file": ("second.py", b"print(2)", "text/x-python")},
            data={"owner_email": "owner@example.com"},
        )
    assert second.status_code == 201
    assert second.json()["slug"] == "fresh-otter-9999"
    assert calls == 2


def test_save_deployment_oserror_atomicity_and_no_leak(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """13. OSError during save_deployment rolls back DB and never leaks host error text."""
    client, fake, _ = client_env

    with patch(
        "app.deploy.save_deployment",
        side_effect=OSError("/secret/internal/disk full"),
    ):
        res = client.post(
            "/api/apps",
            files={"file": ("app.py", b"print(1)", "text/x-python")},
            data={"owner_email": "owner@example.com"},
        )

    assert res.status_code == 500
    _assert_error_shape(res.json())
    _assert_no_leaks(res.text)
    assert "disk full" not in res.text
    assert fake.calls == []

    with get_session_factory()() as session:
        assert session.scalars(select(App)).all() == []
        assert session.scalars(select(Deployment)).all() == []


def test_all_deploy_error_responses_use_canonical_shape(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """14. Every DeployError case uses {"error": {"code", "message", "suggestion"}}; FastAPI 422 keeps default shape."""
    client, fake, _ = client_env

    # FastAPI missing-field validation keeps default {"detail": [...]} shape
    missing_field = client.post("/api/apps", data={"owner_email": "owner@example.com"})
    assert missing_field.status_code == 422
    assert "detail" in missing_field.json()

    # All DeployError cases return strictly {"error": {"code", "message", "suggestion"}}
    error_requests = [
        client.post(
            "/api/apps",
            files={"file": ("malware.exe", b"MZ")},
            data={"owner_email": "owner@example.com"},
        ),
        client.post(
            "/api/apps",
            files={"file": ("../../etc/passwd.py", b"print(1)")},
            data={"owner_email": "owner@example.com"},
        ),
        client.post(
            "/api/apps",
            files={"file": ("empty.py", b"")},
            data={"owner_email": "owner@example.com"},
        ),
        client.post(
            "/api/apps",
            files={"file": ("huge.py", b"a" * (MAX_FILE_BYTES + 1))},
            data={"owner_email": "owner@example.com"},
        ),
        client.post(
            "/api/apps",
            files={"file": ("app.py", b"print(1)")},
            data={"name": "x" * 101},
        ),
        client.post(
            "/api/apps",
            files={"file": ("app.py", b"print(1)")},
            data={"owner_email": "owner@example.com", "name": "   "},
        ),
        client.post(
            "/api/apps",
            files={
                "file": ("page.html", b"<h1>Hi</h1>"),
                "requirements": ("requirements.txt", b"flask\n"),
            },
            data={"owner_email": "owner@example.com"},
        ),
        client.post(
            "/api/apps",
            files={"file": ("broken.py", b"def (:\n")},
            data={"owner_email": "owner@example.com"},
        ),
    ]

    for res in error_requests:
        _assert_error_shape(res.json())
        _assert_no_leaks(res.text)

    # RuntimeFailure and OSError cases
    fake.fail_next_start(RuntimeFailure(oom_killed=True))
    oom_res = client.post(
        "/api/apps",
        files={"file": ("app.py", b"import streamlit as st\nst.write(1)\n")},
        data={"owner_email": "owner@example.com"},
    )
    oom_err = _assert_error_shape(oom_res.json())
    assert oom_err["code"] == "out_of_memory"

    with patch("app.deploy.save_deployment", side_effect=OSError("disk full")):
        os_res = client.post(
            "/api/apps",
            files={"file": ("app.py", b"print(1)")},
            data={"owner_email": "owner@example.com"},
        )
    os_err = _assert_error_shape(os_res.json())
    assert os_err["code"] == "storage_error"


# ---------------------------------------------------------------------------
# 6. Threadpool Dispatch & Import Safety
# ---------------------------------------------------------------------------


def test_deploy_new_app_is_sync_and_dispatched_via_to_thread(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """14. deploy_new_app is synchronous and POST /api/apps runs only it via asyncio.to_thread."""
    assert not inspect.iscoroutinefunction(deploy_new_app)

    client, _, _ = client_env
    real_to_thread = asyncio.to_thread
    called_funcs: list[object] = []

    async def spy_to_thread(func: object, /, *args: object, **kwargs: object) -> object:
        called_funcs.append(func)
        return await real_to_thread(func, *args, **kwargs)  # type: ignore[arg-type]

    with patch("app.api.apps.asyncio.to_thread", side_effect=spy_to_thread):
        res = client.post(
            "/api/apps",
            files={"file": ("app.py", b"print(1)", "text/x-python")},
            data={"owner_email": "owner@example.com"},
        )

    assert res.status_code == 201
    assert called_funcs == [deploy_new_app]


def test_import_safety() -> None:
    """15. Subprocess import without SECRET_KEY succeeds and leaves engine uninitialized."""
    env = os.environ.copy()
    env.pop("SECRET_KEY", None)

    code = (
        "import app.deploy\n"
        "import app.api.apps\n"
        "import app.db\n"
        "assert app.db.get_engine.cache_info().currsize == 0\n"
        "print('ok')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"Subprocess failed:\nstdout: {result.stdout}\nstderr: {result.stderr}"
    )
    assert result.stdout.strip() == "ok"
