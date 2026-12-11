"""The web client's static build, served at ``/app/`` on the API's origin (ADR-0049 § 5).

Wiring, not a capability: the files are built from ``web/`` in the image build (ADR-0054) and
this only hands them out. On GCP a CDN serves the same files at the same path and the load
balancer never routes ``/app/`` here (ADR-0055); everywhere else, this is how the client is
reached.

Nothing here is a route of the client's own. Every path under ``/app/`` answers with a file of
the build, or with ``index.html`` so that the client's router can take a deep link, or with 404.
None of it appears in the OpenAPI document, because none of it is API (ADR-0015).
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse, Response

__all__ = ["PLAID_LINK_SCRIPT", "mount_web_client", "security_headers"]

PREFIX = "/app"


# The client's security headers, in one place: the REST service sends these for /app/, and the
# CDN on GCP is configured with the same values (ADR-0049 § 6, ADR-0055 § 2). Everything the
# client loads is bundled, so its own origin is the only source it needs — except that signing
# in fetches the issuer's metadata and exchanges a code at its token endpoint, and the chat
# window streams a turn from CFOKit's agent at its own address (ADR-0075 § 1), so the page may
# connect to those two origins and nowhere else.
#
# A deployment that connects banks through Plaid adds Plaid Link, which Plaid requires be loaded
# from its own address and never bundled: its one script, its frame, and the API it calls for
# the deployment's Plaid environment (ADR-0086). No other deployment names Plaid at all.
PLAID_LINK_SCRIPT = "https://cdn.plaid.com/link/v2/stable/link-initialize.js"
PLAID_LINK_FRAME = "https://cdn.plaid.com"


def security_headers(
    issuer_url: str, agent_url: str | None = None, plaid_api_url: str | None = None
) -> dict[str, str]:
    """The headers for every response under ``/app/``, given the issuer it signs in with, and,
    where the deployment runs them, CFOKit's agent and Plaid's API."""
    origins = [_origin(issuer_url)] + ([] if agent_url is None else [_origin(agent_url)])
    plaid = ""
    if plaid_api_url is not None:
        origins.append(_origin(plaid_api_url))
        plaid = f"script-src 'self' {PLAID_LINK_SCRIPT}; frame-src {PLAID_LINK_FRAME}; "
    return {
        "Content-Security-Policy": (
            f"default-src 'self'; {plaid}connect-src 'self' {' '.join(origins)}; "
            "base-uri 'self'; object-src 'none'; frame-ancestors 'none'; form-action 'self'"
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
    }


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


# Vite names every file under assets/ by its content hash, so a name never changes meaning and
# can be cached for a year. Everything else — index.html, and later the service worker and the
# manifest — is revalidated, so a deploy reaches an open tab at its next navigation.
IMMUTABLE = "public, max-age=31536000, immutable"
REVALIDATE = "no-cache"


def mount_web_client(
    app: FastAPI,
    root: Path,
    issuer_url: str,
    agent_url: str | None = None,
    *,
    plaid_api_url: str | None = None,
) -> None:
    """Serve the build in ``root`` at ``/app/``, and send ``/`` there."""
    root = root.resolve()
    headers = security_headers(issuer_url, agent_url, plaid_api_url)
    index = root / "index.html"

    def respond(path: Path) -> Response:
        cache = IMMUTABLE if path.parent == root / "assets" else REVALIDATE
        return FileResponse(path, headers={**headers, "Cache-Control": cache})

    @app.get("/", include_in_schema=False)
    def to_client() -> RedirectResponse:
        return RedirectResponse(f"{PREFIX}/", status_code=308)

    @app.get(PREFIX, include_in_schema=False)
    def to_client_root() -> RedirectResponse:
        return RedirectResponse(f"{PREFIX}/", status_code=308)

    @app.get(PREFIX + "/{path:path}", include_in_schema=False)
    def client(path: str) -> Response:
        candidate = (root / path).resolve()
        if not candidate.is_relative_to(root):
            raise HTTPException(status_code=404)
        if candidate.is_file():
            return respond(candidate)
        # A path naming a file that is not in the build is a missing file, not a page: answering
        # it with index.html would hand HTML to a script tag. Anything else is the client's own
        # route, which its router resolves.
        if "." in Path(path).name:
            raise HTTPException(status_code=404)
        return respond(index)
