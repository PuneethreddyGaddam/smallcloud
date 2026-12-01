"""API tests for POST /api/apps, deploy orchestration, and dashboard/health smoke checks (T1.13, A1.3)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.code_store import MAX_FILE_BYTES, MAX_REQUIREMENTS_BYTES
from app.config import get_settings
from app.db import Base, dispose_engine, get_engine, get_session_factory
from app.main import app
from app.models import App, Deployment
from app.runtime.base import RuntimeFailure
from app.runtime.fake import FakeRuntime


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
    """Dashboard routes and GET /health still work cleanly."""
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
    """Old POST /api/deploy endpoint is removed in favor of POST /api/apps."""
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
    """POST /api/apps deploys a Flask app, starts FakeRuntime, and stores folder code_path."""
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

    # Verify DB records & Deployment.code_path points to the VERSION FOLDER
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
    """POST /api/apps stores requirements.txt and detects streamlit."""
    client, fake, _ = client_env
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


def test_deploy_static_html_app(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """POST /api/apps deploys a static HTML file with host_port=None."""
    client, fake, _ = client_env
    html = b"<!doctype html><html><body><h1>Hi</h1></body></html>"

    res = client.post(
        "/api/apps",
        files={"file": ("landing.html", html, "text/html")},
        data={"owner_email": "carol@example.com"},
    )
    assert res.status_code == 201
    body = res.json()
    assert body["kind"] == "static"
    assert body["status"] == "running"
    assert fake.status(body["slug"]) == "running"

    with get_session_factory()() as session:
        app_row = session.scalar(select(App).where(App.slug == body["slug"]))
        assert app_row is not None
        assert app_row.host_port is None


def test_deploy_with_runtime_none_leaves_stopped(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """When app.state.runtime is None, deploy still saves code and leaves status 'stopped'."""
    client, _, _ = client_env
    app.state.runtime = None

    res = client.post(
        "/api/apps",
        files={"file": ("api.py", b"from fastapi import FastAPI\napp = FastAPI()\n")},
        data={"owner_email": "dave@example.com"},
    )
    assert res.status_code == 201
    body = res.json()
    assert body["kind"] == "fastapi"
    assert body["status"] == "stopped"


# ---------------------------------------------------------------------------
# 3. Validation & Error Handling
# ---------------------------------------------------------------------------


def test_reject_unsupported_file_type(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """Unsupported extensions are rejected via code_store with a plain message."""
    client, _, _ = client_env
    res = client.post(
        "/api/apps",
        files={"file": ("malware.exe", b"MZ", "application/octet-stream")},
        data={"owner_email": "owner@example.com"},
    )
    assert res.status_code == 415
    assert ".py and .html" in res.json()["detail"]


def test_reject_path_traversal_filename(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """Path traversal filenames are rejected without writing to disk or DB."""
    client, _, _ = client_env
    res = client.post(
        "/api/apps",
        files={"file": ("../../etc/passwd.py", b"print(1)", "text/x-python")},
        data={"owner_email": "owner@example.com"},
    )
    assert res.status_code == 422


def test_reject_empty_and_oversized_files(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """Empty files return 422 and files exceeding MAX_FILE_BYTES return 413."""
    client, _, _ = client_env

    empty = client.post(
        "/api/apps",
        files={"file": ("empty.py", b"", "text/x-python")},
        data={"owner_email": "owner@example.com"},
    )
    assert empty.status_code == 422

    too_big = client.post(
        "/api/apps",
        files={"file": ("huge.py", b"a" * (MAX_FILE_BYTES + 1), "text/x-python")},
        data={"owner_email": "owner@example.com"},
    )
    assert too_big.status_code == 413


def test_reject_oversized_requirements_and_html_requirements(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """Oversized requirements return 413; requirements on HTML return 422."""
    client, _, _ = client_env

    html_req = client.post(
        "/api/apps",
        files={
            "file": ("page.html", b"<h1>Hi</h1>", "text/html"),
            "requirements": ("requirements.txt", b"flask\n", "text/plain"),
        },
        data={"owner_email": "owner@example.com"},
    )
    assert html_req.status_code == 422

    big_req = client.post(
        "/api/apps",
        files={
            "file": ("app.py", b"print(1)", "text/x-python"),
            "requirements": (
                "requirements.txt",
                b"x" * (MAX_REQUIREMENTS_BYTES + 1),
                "text/plain",
            ),
        },
        data={"owner_email": "owner@example.com"},
    )
    assert big_req.status_code == 413


def test_reject_syntax_error_at_detect_stage(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """Python syntax errors are caught by app.detect before starting runtime."""
    client, fake, _ = client_env
    res = client.post(
        "/api/apps",
        files={"file": ("broken.py", b"def (:\n", "text/x-python")},
        data={"owner_email": "owner@example.com"},
    )
    assert res.status_code == 422
    assert "mistake near line 1" in res.json()["detail"].lower()
    assert fake.calls == []


def test_reject_invalid_email(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """Invalid owner_email returns 422."""
    client, _, _ = client_env
    res = client.post(
        "/api/apps",
        files={"file": ("app.py", b"print(1)", "text/x-python")},
        data={"owner_email": "not-an-email"},
    )
    assert res.status_code == 422


# ---------------------------------------------------------------------------
# 4. Runtime Failures -> Plain-Language Error + Cleanup
# ---------------------------------------------------------------------------


def test_runtime_start_failure_classifies_and_cleans_up(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """A RuntimeFailure during start returns FriendlyError, marks app crashed, and deletes instance."""
    client, fake, _ = client_env
    fake.fail_next_start(
        RuntimeFailure(
            log_tail="ModuleNotFoundError: No module named 'pandas'",
            exit_code=1,
        )
    )

    res = client.post(
        "/api/apps",
        files={
            "file": (
                "dash.py",
                b"import streamlit as st\nimport pandas as pd\nst.write(1)\n",
            )
        },
        data={"owner_email": "owner@example.com"},
    )
    assert res.status_code == 422
    body = res.json()
    assert body["error"]["code"] == "missing_package"
    assert body["error"]["package"] == "pandas"
    assert "requirements.txt" in body["detail"]

    with get_session_factory()() as session:
        app_row = session.scalar(select(App))
        assert app_row is not None
        assert app_row.status == "crashed"
        assert fake.status(app_row.slug) == "missing"


def test_runtime_wait_failure_classifies_timeout(
    client_env: tuple[TestClient, FakeRuntime, Path],
) -> None:
    """A RuntimeFailure during wait_until_ready returns port_not_listening and cleans up."""
    client, fake, _ = client_env
    fake.fail_next_wait(RuntimeFailure(timed_out_waiting_for_port=True))

    res = client.post(
        "/api/apps",
        files={"file": ("app.py", b"import streamlit as st\nst.write(1)\n")},
        data={"owner_email": "owner@example.com"},
    )
    assert res.status_code == 422
    body = res.json()
    assert body["error"]["code"] == "port_not_listening"

    with get_session_factory()() as session:
        app_row = session.scalar(select(App))
        assert app_row is not None
        assert app_row.status == "crashed"
        assert fake.status(app_row.slug) == "missing"
