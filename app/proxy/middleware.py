"""Host-based routing middleware and static app serving for Small Cloud."""

from __future__ import annotations

import asyncio
import logging

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from app.proxy.host import parse_app_host
from app.proxy.static_site import SECURITY_HEADERS, read_static_file
from app.route_lookup import lookup_route

logger = logging.getLogger(__name__)

_ERROR_COPY: dict[int, tuple[str, str]] = {
    404: (
        "App not found",
        "We could not find an app at this address. Check the link and try again.",
    ),
    405: (
        "Not allowed",
        "This page can only be opened normally in a web browser.",
    ),
    410: (
        "This app is no longer available",
        "The owner archived or removed this app, so it can no longer be opened.",
    ),
    503: (
        "This app can't be opened right now",
        "This app is not ready to open at the moment. Please try again shortly.",
    ),
    500: (
        "Something went wrong on our side",
        "We ran into an unexpected problem loading this page. Please try again shortly.",
    ),
}

_ERROR_PAGES: dict[int, bytes] = {
    status: (
        "<!doctype html>"
        '<html lang="en"><head><meta charset="utf-8">'
        f"<title>{title}</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:34rem;margin:4rem auto;padding:0 1.25rem;color:#1d2939;line-height:1.5}"
        "h1{font-size:1.5rem;margin-bottom:.5rem}p{color:#475467}</style></head>"
        f"<body><h1>{title}</h1><p>{body}</p></body></html>"
    ).encode()
    for status, (title, body) in _ERROR_COPY.items()
}


def error_page(
    status: int,
    *,
    extra_headers: dict[str, str] | None = None,
) -> Response:
    """Return a static, calm, plain-language HTML error page with security headers."""
    resolved_status = status if status in _ERROR_PAGES else 500
    headers = dict(SECURITY_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    return Response(
        content=_ERROR_PAGES[resolved_status],
        status_code=resolved_status,
        media_type="text/html; charset=utf-8",
        headers=headers,
    )


class AppHostMiddleware(BaseHTTPMiddleware):
    """Route platform hosts to FastAPI routes and app subdomains to static serving."""

    async def dispatch(
        self,
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        """Inspect Host header and isolate app origins from platform routes."""
        from app.config import get_settings

        apps_domain = get_settings().apps_domain
        match = parse_app_host(request.headers.get("host"), apps_domain)

        if match.kind == "platform":
            return await call_next(request)

        if match.kind == "invalid_app" or match.slug is None:
            return error_page(404)

        method = request.method.upper()
        if method not in ("GET", "HEAD"):
            return error_page(405, extra_headers={"Allow": "GET, HEAD"})

        path = request.url.path
        if (
            path == "/_platform"
            or path.startswith("/_platform/")
            or path == "/_auth"
            or path.startswith("/_auth/")
            or path not in ("/", "/index.html")
        ):
            return error_page(404)

        try:
            route = await asyncio.to_thread(lookup_route, match.slug)
            if route is None:
                return error_page(404)
            if route.status == "archived":
                return error_page(410)
            if route.kind != "static":
                return error_page(503)

            data = await asyncio.to_thread(read_static_file, route.app_id)
            if data is None:
                return error_page(503)

            if method == "HEAD":
                headers = {**SECURITY_HEADERS, "Content-Length": str(len(data))}
                return Response(
                    content=b"",
                    status_code=200,
                    media_type="text/html; charset=utf-8",
                    headers=headers,
                )

            return Response(
                content=data,
                status_code=200,
                media_type="text/html; charset=utf-8",
                headers=SECURITY_HEADERS,
            )
        except Exception:
            logger.exception("Unexpected error serving static app host")
            return error_page(500)
