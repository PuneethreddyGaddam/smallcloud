"""Pure HTTP Host header parsing for Small Cloud app routing.

Standard library + app.slugs only. No settings, database, filesystem, or network I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.slugs import is_valid_slug


@dataclass(frozen=True, slots=True)
class HostMatch:
    """Result of classifying an incoming HTTP Host header.

    Attributes:
        kind: ``"platform"`` (control plane / bare domain / unrelated host),
              ``"app"`` (valid subdomain slug inside apps_domain), or
              ``"invalid_app"`` (inside apps_domain, but invalid or reserved label/port).
        slug: Extracted lower-case app slug when ``kind == "app"``, else None.
    """

    kind: Literal["platform", "app", "invalid_app"]
    slug: str | None


def parse_app_host(host_header: str | None, apps_domain: str) -> HostMatch:
    """Classify an HTTP Host header against ``apps_domain`` without ever raising."""
    # Step 0: normalize apps_domain
    if type(apps_domain) is not str or not apps_domain:
        return HostMatch("platform", None)

    domain = apps_domain.strip().lower()
    if domain.startswith("."):
        domain = domain[1:]
    if not domain or not domain.isascii():
        return HostMatch("platform", None)

    # Step 1: validate host_header type and length
    if type(host_header) is not str or not host_header or len(host_header) > 255:
        return HostMatch("platform", None)

    # Step 2: IPv6 literal
    if host_header.startswith("["):
        return HostMatch("platform", None)

    # Step 3: port parsing (split at FIRST colon)
    if ":" in host_header:
        name, port_str = host_header.split(":", 1)
        port_ok = (
            port_str.isascii()
            and port_str.isdigit()
            and 1 <= len(port_str) <= 5
            and 1 <= int(port_str) <= 65535
        )
    else:
        name = host_header
        port_ok = True

    # Step 4: trailing dot check
    had_trailing_dot = name.endswith(".")
    name = name.rstrip(".")

    # Step 5: domain boundary check
    lowered = name.lower()
    if lowered == domain or not lowered.endswith("." + domain):
        return HostMatch("platform", None)

    # Step 6: inside apps_domain -> only "app" or "invalid_app"
    if not name.isascii():
        return HostMatch("invalid_app", None)

    if had_trailing_dot or not port_ok:
        return HostMatch("invalid_app", None)

    label = lowered[: -len("." + domain)]
    if "." in label or not is_valid_slug(label):
        return HostMatch("invalid_app", None)

    return HostMatch("app", label)
