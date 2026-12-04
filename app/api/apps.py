"""Endpoints for creating and deploying applications."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.code_store import MAX_FILE_BYTES, MAX_REQUIREMENTS_BYTES
from app.config import get_settings
from app.db import get_session
from app.deploy import DeployError, deploy_new_app

router = APIRouter(prefix="/api", tags=["apps"])


def build_app_url(request: Request, slug: str) -> str:
    """Build the public URL for an application from the incoming request."""
    settings = get_settings()
    clean_domain = (settings.apps_domain or "localhost").strip(".")
    port = request.url.port or 8000
    return f"{request.url.scheme}://{slug}.{clean_domain}:{port}"


async def _read_limited(upload: UploadFile, *, limit: int) -> bytes:
    """Read an upload while enforcing its configured size limit."""
    content = await upload.read(limit + 1)
    if len(content) > limit:
        raise DeployError(
            413,
            "file_too_large",
            "The uploaded file is larger than the allowed limit.",
            "Upload a smaller file and try again.",
        )
    return content


@router.post("/apps", status_code=201)
async def create_app(
    request: Request,
    file: Annotated[UploadFile, File()],
    session: Annotated[Session, Depends(get_session)],
    name: Annotated[str | None, Form()] = None,
    requirements: Annotated[UploadFile | None, File()] = None,
) -> dict[str, Any]:
    """Deploy a new Python or HTML application from an uploaded file."""
    # TODO(T2.4): Replace server-side placeholder owner with current_user dependency.
    settings = get_settings()
    runtime = getattr(request.app.state, "runtime", None)
    port = request.url.port or 8000

    try:
        source = await _read_limited(file, limit=MAX_FILE_BYTES)

        requirements_filename: str | None = None
        requirements_bytes: bytes | None = None
        if requirements is not None and requirements.filename:
            requirements_filename = requirements.filename
            requirements_bytes = await _read_limited(
                requirements, limit=MAX_REQUIREMENTS_BYTES
            )

        result = await asyncio.to_thread(
            deploy_new_app,
            session=session,
            runtime=runtime,
            filename=file.filename or "",
            content=source,
            name=name,
            requirements_filename=requirements_filename,
            requirements_content=requirements_bytes,
            scheme=request.url.scheme,
            apps_domain=settings.apps_domain,
            port=port,
        )
    except DeployError as exc:
        return JSONResponse(  # type: ignore[return-value]
            status_code=exc.status_code,
            content=exc.to_error_dict(),
        )

    payload = result.to_dict()
    payload["url"] = build_app_url(request, result.slug)
    return payload
