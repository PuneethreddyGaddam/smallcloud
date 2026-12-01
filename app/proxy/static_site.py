"""Safe static HTML lookup and file reading for Small Cloud app hosts.

Importing this module has NO side effects: no settings are read, no database
engine is created, and no filesystem paths are accessed at import time.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import func, select

from app.code_store import default_root
from app.db import get_session_factory
from app.models import Deployment

MAX_STATIC_BYTES: int = 6 * 1024 * 1024
"""Maximum size (6 MiB) of a served static index.html file."""

# Isolation comes from each app having its own origin (<slug>.<apps_domain>) and
# (in M2) HttpOnly host-only cookies. Do NOT add a Content-Security-Policy that
# restricts scripts: user HTML pages must be able to run their own code.
SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow",
}
"""Security headers applied to every response on an app host, including error pages."""


def _is_positive_int(value: object) -> bool:
    """Return True iff ``value`` is an exact int (not bool) >= 1."""
    return type(value) is int and value >= 1


def get_latest_version(app_id: int) -> int | None:
    """Return the highest deployment version number for ``app_id``, or None."""
    if not _is_positive_int(app_id):
        return None

    session = get_session_factory()()
    try:
        version = session.scalar(
            select(func.max(Deployment.version)).where(Deployment.app_id == app_id)
        )
        return int(version) if version is not None else None
    finally:
        session.close()


def static_file_path(
    app_id: int,
    version: int,
    root: Path | None = None,
) -> Path | None:
    """Build and verify ``<root>/<app_id>/v<version>/index.html`` from integers only.

    Never raises and never reads ``Deployment.code_path``. Returns None if IDs are
    invalid, any component below ``root`` is a symlink, the resolved path escapes
    ``root``, or ``index.html`` is not a regular file.
    """
    if not _is_positive_int(app_id) or not _is_positive_int(version):
        return None

    try:
        base = root if root is not None else default_root()
        resolved_root = base.resolve()

        app_dir = base / str(app_id)
        version_dir = app_dir / f"v{version}"
        target = version_dir / "index.html"

        for candidate in (app_dir, version_dir, target):
            if candidate.is_symlink():
                return None

        resolved_target = target.resolve()
        if (
            not resolved_target.is_relative_to(resolved_root)
            or resolved_target == resolved_root
        ):
            return None

        if not resolved_target.is_file():
            return None

        return resolved_target
    except (OSError, ValueError):
        return None


def read_static_file(app_id: int) -> bytes | None:
    """Read the latest ``index.html`` bytes for ``app_id`` (up to 6 MiB), or None."""
    version = get_latest_version(app_id)
    if version is None:
        return None

    path = static_file_path(app_id, version)
    if path is None:
        return None

    try:
        with path.open("rb") as fh:
            data = fh.read(MAX_STATIC_BYTES + 1)
        if len(data) > MAX_STATIC_BYTES:
            return None
        return data
    except OSError:
        return None
