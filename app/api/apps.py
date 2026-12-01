"""Endpoints for creating and deploying applications."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.code_store import MAX_FILE_BYTES, MAX_REQUIREMENTS_BYTES
from app.config import get_settings
from app.db import get_session
from app.deploy import DeployError, deploy_new_app

router = APIRouter(prefix="/api", tags=["apps"])


async def _read_limited(upload: UploadFile, *, limit: int) -> bytes:
    """Read an upload while enforcing its configured size limit."""
    content = await upload.read(limit + 1)
    if len(content) > limit:
        raise HTTPException(
            status_code=413,
            detail="The uploaded file is larger than the allowed limit.",
        )
    return content


@router.post("/apps", status_code=201)
async def create_app(
    request: Request,
    file: Annotated[UploadFile, File()],
    session: Annotated[Session, Depends(get_session)],
    owner_email: Annotated[str, Form()] = "owner@example.com",
    name: Annotated[str | None, Form()] = None,
    requirements: Annotated[UploadFile | None, File()] = None,
) -> dict[str, Any]:
    """Deploy a new Python or HTML application from an uploaded file."""
    source = await _read_limited(file, limit=MAX_FILE_BYTES)

    requirements_filename: str | None = None
    requirements_bytes: bytes | None = None
    if requirements is not None and requirements.filename:
        requirements_filename = requirements.filename
        requirements_bytes = await _read_limited(
            requirements, limit=MAX_REQUIREMENTS_BYTES
        )

    settings = get_settings()
    runtime = getattr(request.app.state, "runtime", None)
    port = request.url.port or 8000

    try:
        result = await asyncio.to_thread(
            deploy_new_app,
            session=session,
            runtime=runtime,
            owner_email=owner_email,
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
        if exc.error is not None:
            return JSONResponse(  # type: ignore[return-value]
                status_code=exc.status_code,
                content={"detail": exc.detail, "error": exc.error.to_dict()},
            )
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    return result.to_dict()
