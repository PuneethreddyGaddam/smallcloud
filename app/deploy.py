"""Deployment orchestration for Small Cloud applications.

Coordinates validation, app-type detection, immutable code storage, database
record creation, and runtime startup/readiness checks.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.code_store import (
    CodeStoreError,
    DeploymentExistsError,
    FileTooLargeError,
    InvalidContentError,
    InvalidFilenameError,
    UnsupportedFileTypeError,
    remove_deployment,
    save_deployment,
    validate_upload_name,
)
from app.detect import Detection, detect_app
from app.friendly_errors import FriendlyError
from app.models import App, AppStatus, Deployment, User
from app.route_lookup import set_status
from app.runtime.base import Runtime, RuntimeFailure
from app.slugs import new_unique_slug

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+$")


class DeployError(Exception):
    """Plain-language error raised when a deployment cannot be accepted or started.

    Attributes:
        status_code: HTTP status code appropriate for the failure.
        detail:      Plain-language sentence for the user.
        error:       Optional structured FriendlyError for runtime failures.
    """

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        error: FriendlyError | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.error = error


@dataclass(frozen=True, slots=True)
class DeployResult:
    """Summary returned after a deployment succeeds."""

    id: int
    slug: str
    name: str
    kind: str
    status: str
    url: str
    has_requirements: bool
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize deployment result as a JSON-friendly dictionary."""
        return {
            "id": self.id,
            "slug": self.slug,
            "name": self.name,
            "kind": self.kind,
            "status": self.status,
            "url": self.url,
            "has_requirements": self.has_requirements,
            "warnings": list(self.warnings),
        }


def _map_code_store_status(exc: CodeStoreError) -> int:
    """Map CodeStoreError subclasses to HTTP status codes."""
    if isinstance(exc, FileTooLargeError):
        return 413
    if isinstance(exc, UnsupportedFileTypeError):
        return 415
    if isinstance(exc, DeploymentExistsError):
        return 409
    if isinstance(exc, (InvalidContentError, InvalidFilenameError)):
        return 422
    return 500


def deploy_new_app(
    *,
    session: Session,
    runtime: Runtime | None,
    owner_email: str,
    filename: str,
    content: bytes,
    name: str | None = None,
    requirements_filename: str | None = None,
    requirements_content: bytes | None = None,
    scheme: str = "http",
    apps_domain: str = "localhost",
    port: int = 8000,
    code_root: Path | None = None,
) -> DeployResult:
    """Validate, detect, store, and optionally start a new single-file application.

    Args:
        session:              Active SQLAlchemy session.
        runtime:              Optional Runtime implementation (or None if disabled).
        owner_email:          Owner email address (stripped and lower-cased).
        filename:             Uploaded code filename.
        content:              Raw bytes of the uploaded code file.
        name:                 Optional display name; defaults to the filename stem.
        requirements_filename: Optional uploaded requirements filename.
        requirements_content: Optional raw bytes of requirements.txt.
        scheme:               URL scheme for the generated app link.
        apps_domain:          Base domain for app subdomains.
        port:                 Port for the generated app link.
        code_root:            Optional custom root directory for code storage.

    Returns:
        DeployResult containing the created app metadata, status, and URL.

    Raises:
        DeployError: With a plain-language message if validation, storage, or
                     runtime startup fails.
    """
    email = owner_email.strip().lower()
    if not email or len(email) > 320 or not _EMAIL_RE.fullmatch(email):
        raise DeployError(422, "Enter a valid owner email address.")

    try:
        ext = validate_upload_name(filename)
    except CodeStoreError as exc:
        raise DeployError(_map_code_store_status(exc), exc.message) from exc

    app_name = (name if name is not None else Path(filename).stem).strip()
    if not app_name or len(app_name) > 100:
        raise DeployError(422, "The app name must be between 1 and 100 characters.")

    if requirements_content is not None or requirements_filename:
        if ext != ".py":
            raise DeployError(
                422,
                "A requirements.txt file can only be uploaded with a Python app.",
            )
        if (
            requirements_filename
            and Path(requirements_filename).name.lower() != "requirements.txt"
        ):
            raise DeployError(
                422,
                "The optional dependency file must be named requirements.txt.",
            )

    try:
        detection: Detection = detect_app(filename, content)
    except ValueError as exc:
        raise DeployError(
            415, "Only .py and .html files are supported for now."
        ) from exc

    if detection.problems:
        raise DeployError(422, detection.problems[0])

    app_record: App | None = None
    stored_path: Path | None = None
    stored = None

    for attempt in range(3):
        user = session.scalar(select(User).where(User.email == email))
        if user is None:
            user = User(email=email)
            session.add(user)
            try:
                session.flush()
            except IntegrityError:
                session.rollback()
                user = session.scalar(select(User).where(User.email == email))
                if user is None:
                    if attempt == 2:
                        raise DeployError(
                            500,
                            "Could not create your app right now. Please try again.",
                        ) from None
                    continue

        app_record = App(
            owner_id=user.id,
            slug=new_unique_slug(session),
            name=app_name,
            kind=detection.kind,
            status=AppStatus.stopped.value,
        )
        session.add(app_record)
        try:
            session.flush()
        except IntegrityError:
            session.rollback()
            if attempt == 2:
                raise DeployError(
                    500, "Could not create your app right now. Please try again."
                ) from None
            continue

        try:
            stored = save_deployment(
                app_record.id,
                1,
                filename=filename,
                content=content,
                requirements=requirements_content,
                root=code_root,
            )
            stored_path = stored.path
            session.add(
                Deployment(
                    app_id=app_record.id,
                    version=1,
                    code_path=str(stored.path),
                    has_requirements=stored.has_requirements,
                )
            )
            session.commit()
            break
        except CodeStoreError as exc:
            session.rollback()
            raise DeployError(_map_code_store_status(exc), exc.message) from exc
        except OSError as exc:
            session.rollback()
            if stored_path is not None:
                remove_deployment(app_record.id, 1, root=code_root)
            raise DeployError(
                500, "Could not save your app files right now. Please try again."
            ) from exc
        except Exception:
            session.rollback()
            if stored_path is not None:
                remove_deployment(app_record.id, 1, root=code_root)
            raise

    assert app_record is not None and stored is not None

    if runtime is not None:
        try:
            start_result = runtime.start(app_record.slug, stored.path, detection.kind)
            runtime.wait_until_ready(app_record.slug)
        except RuntimeFailure as exc:
            try:
                runtime.delete(app_record.slug)
            except Exception:
                pass
            set_status(session, app_record.slug, AppStatus.crashed.value)
            session.commit()
            friendly = exc.classify(kind=detection.kind)
            raise DeployError(422, friendly.text, error=friendly) from exc

        if start_result.host_port is not None:
            set_status(
                session,
                app_record.slug,
                AppStatus.running.value,
                host_port=start_result.host_port,
            )
        else:
            # Static apps have no container port; route_lookup.set_status requires
            # a port for "running", so update the row directly for portless static apps.
            app_record.status = AppStatus.running.value
        session.commit()
        session.refresh(app_record)

    clean_domain = (apps_domain or "localhost").strip(".")
    url = f"{scheme}://{app_record.slug}.{clean_domain}:{port}"
    return DeployResult(
        id=app_record.id,
        slug=app_record.slug,
        name=app_record.name,
        kind=app_record.kind,
        status=app_record.status,
        url=url,
        has_requirements=stored.has_requirements,
        warnings=detection.warnings,
    )
