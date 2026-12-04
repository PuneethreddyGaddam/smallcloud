"""Temporary browser deploy page at /new.

This page is TEMPORARY (until the real dashboard) and has no login yet, so it
is intended for local and trusted testers only.

TODO(T2.4): Require authentication and replace the Origin check with real CSRF
protection once login exists.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from starlette.formparsers import MultiPartException

import app.deploy
from app.api.apps import build_app_url
from app.code_store import MAX_REQUIREMENTS_BYTES
from app.config import get_settings
from app.db import get_session
from app.deploy import DeployError

logger = logging.getLogger(__name__)

router = APIRouter(tags=["pages"])

templates = Jinja2Templates(
    directory=str(Path(__file__).resolve().parents[1] / "templates")
)
templates.env.autoescape = True
if not templates.env.autoescape:  # pragma: no cover - defensive verification
    raise RuntimeError("Jinja autoescape must be enabled.")

MAX_PASTED_CODE_BYTES: int = 1 * 1024 * 1024
"""Maximum UTF-8 byte size for pasted code on /new (1 MiB)."""

# Use "same-origin" instead of "no-referrer": no-referrer makes browsers send
# Origin: null on same-origin form POSTs.
PAGE_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}
"""Strict security headers applied to every response from /new."""

_ALLOWED_KINDS: frozenset[str] = frozenset({"auto", "html", "python"})
_MAX_FORM_PART_BYTES: int = 2 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class _NewPageForm:
    """Parsed form fields for POST /new."""

    name: str = ""
    kind: str = ""
    code: str = ""
    requirements: str = ""
    origin_blocked: bool = False
    oversized: bool = False


def is_same_origin_request(
    sec_fetch_site: str | None,
    origin: str | None,
    host: str | None,
) -> bool:
    """Return True if request headers indicate a same-origin (or non-browser) POST.

    Evaluated in strict order without ever raising:
    1. If ``sec_fetch_site`` is provided, it must strip/lowercase to ``"same-origin"``.
    2. Else if ``origin`` is None, allow (non-browser clients such as curl).
    3. Else ``origin`` must not be ``"null"``, must use http/https, and its
       ``netloc`` must match ``host`` case-insensitively.
    """
    if (
        (sec_fetch_site is not None and not isinstance(sec_fetch_site, str))
        or (origin is not None and not isinstance(origin, str))
        or (host is not None and not isinstance(host, str))
    ):
        return False

    if sec_fetch_site is not None:
        return sec_fetch_site.strip().lower() == "same-origin"

    if origin is None:
        return True

    if not host or origin.strip().lower() == "null":
        return False

    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False

    return (
        parsed.scheme.lower() in ("http", "https")
        and parsed.netloc.lower() == host.lower()
    )


async def _read_form_fields(request: Request) -> _NewPageForm:
    """Parse /new form fields with a 2 MiB ceiling so 1 MiB+1 returns 413."""
    # TODO(T2.4): Replace with real CSRF protection when login exists.
    if not is_same_origin_request(
        request.headers.get("sec-fetch-site"),
        request.headers.get("origin"),
        request.headers.get("host"),
    ):
        return _NewPageForm(origin_blocked=True)

    try:
        async with request.form(max_part_size=_MAX_FORM_PART_BYTES) as form:
            return _NewPageForm(
                name=val if isinstance(val := form.get("name"), str) else "",
                kind=val if isinstance(val := form.get("kind"), str) else "",
                code=val if isinstance(val := form.get("code"), str) else "",
                requirements=(
                    val if isinstance(val := form.get("requirements"), str) else ""
                ),
            )
    except (MultiPartException, HTTPException):
        return _NewPageForm(oversized=True)


def guess_filename(code: str, kind: str) -> str:
    """Choose a canonical entrypoint filename from pasted code and kind.

    ``kind`` may be ``"auto"``, ``"html"``, or ``"python"``; any other value
    is treated as ``"auto"``. Pure and never raises for string inputs.
    """
    if kind == "html":
        return "index.html"
    if kind == "python":
        return "main.py"
    return "index.html" if code.lstrip().startswith("<") else "main.py"


def _render_form(
    request: Request,
    *,
    status_code: int = 200,
    name: str = "My app",
    kind: str = "auto",
    code: str = "",
    requirements: str = "",
    error_message: str | None = None,
    error_suggestion: str | None = None,
) -> HTMLResponse:
    """Render the temporary deploy form with strict headers and escaping."""
    selected_kind = kind if kind in _ALLOWED_KINDS else "auto"
    return templates.TemplateResponse(
        request=request,
        name="new.html",
        context={
            "name": name,
            "kind": selected_kind,
            "code": code,
            "requirements": requirements,
            "error_message": error_message,
            "error_suggestion": error_suggestion,
        },
        status_code=status_code,
        headers=PAGE_HEADERS,
    )


@router.get("/new", response_class=HTMLResponse)
def get_new_page(request: Request) -> HTMLResponse:
    """Render the temporary paste-to-deploy form."""
    return _render_form(request)


@router.post("/new", response_class=HTMLResponse)
def post_new_page(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    form: Annotated[_NewPageForm, Depends(_read_form_fields)],
) -> HTMLResponse:
    """Validate pasted code from /new, deploy it, and render the result page."""
    # 1. Same-origin check first.
    if form.origin_blocked:
        return _render_form(
            request,
            status_code=403,
            error_message="This form can only be sent from this site.",
        )

    if form.oversized:
        return _render_form(
            request,
            status_code=413,
            error_message=(
                "Pasted code can be up to 1 MB. For bigger files use the upload API."
            ),
        )

    name = form.name
    kind = form.kind
    code = form.code
    requirements = form.requirements

    # 2. Normalise line endings and validate sizes before touching deploy.
    normalized_code = code.replace("\r\n", "\n").replace("\r", "\n")
    normalized_reqs = requirements.replace("\r\n", "\n").replace("\r", "\n")

    if not normalized_code.strip():
        return _render_form(
            request,
            status_code=422,
            name=name,
            kind=kind,
            code=code,
            requirements=requirements,
            error_message="Please paste some code first.",
        )

    code_bytes = normalized_code.encode("utf-8")
    if len(code_bytes) > MAX_PASTED_CODE_BYTES:
        return _render_form(
            request,
            status_code=413,
            name=name,
            kind=kind,
            code=code,
            requirements=requirements,
            error_message=(
                "Pasted code can be up to 1 MB. For bigger files use the upload API."
            ),
        )

    reqs_bytes_raw = normalized_reqs.encode("utf-8")
    if len(reqs_bytes_raw) > MAX_REQUIREMENTS_BYTES:
        return _render_form(
            request,
            status_code=413,
            name=name,
            kind=kind,
            code=code,
            requirements=requirements,
            error_message=(
                "Extra packages text can be up to 100 KB. "
                "For bigger files use the upload API."
            ),
        )

    # 3. Determine filename and optional requirements.txt payload.
    filename = guess_filename(normalized_code, kind)
    req_filename: str | None = None
    req_content: bytes | None = None
    if filename == "main.py" and normalized_reqs.strip():
        req_filename = "requirements.txt"
        req_content = reqs_bytes_raw

    # 4. Run deployment orchestration (placeholder owner is enforced server-side).
    settings = get_settings()
    runtime = getattr(request.app.state, "runtime", None)
    port = request.url.port or 8000

    try:
        result = app.deploy.deploy_new_app(
            session=session,
            runtime=runtime,
            filename=filename,
            content=code_bytes,
            name=name,
            requirements_filename=req_filename,
            requirements_content=req_content,
            scheme=request.url.scheme,
            apps_domain=settings.apps_domain,
            port=port,
        )
    except DeployError as exc:
        return _render_form(
            request,
            status_code=exc.status_code,
            name=name,
            kind=kind,
            code=code,
            requirements=requirements,
            error_message=exc.message,
            error_suggestion=exc.suggestion,
        )
    except Exception:
        logger.exception("Unexpected error during temporary /new deploy")
        return _render_form(
            request,
            status_code=500,
            name=name,
            kind=kind,
            code=code,
            requirements=requirements,
            error_message="Something went wrong on our side. Please try again.",
        )

    # 5. Render the success page with the deployed app link.
    app_url = build_app_url(request, result.slug)
    return templates.TemplateResponse(
        request=request,
        name="new_done.html",
        context={
            "app_name": result.name,
            "app_kind": result.kind,
            "app_status": result.status,
            "app_url": app_url,
            "warnings": result.warnings,
            "is_static": result.kind == "static",
        },
        status_code=200,
        headers=PAGE_HEADERS,
    )
