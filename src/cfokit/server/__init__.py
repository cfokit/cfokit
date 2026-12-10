"""The deployable, composed: the ledger plus every module beside it.

ADR-0022 makes modules "siblings of the ledger, same deployable" and forbids the ledger from
depending on any of them. Both hold only if something *above* both puts them together — a
ledger adapter that mounted a module's routes would be the dependency the contract forbids, and
a module running its own server would not be the same deployable.

This is that point, and it is the only place that knows the module list. ADR-0023 keeps one
image with many entrypoints; these are the entrypoints, and `python -m cfokit.server` runs them.

**Not a capability.** No domain lives here — only wiring. A file in this package that decides
something about accounting has been put in the wrong place.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from mcp.server import MCPServer

from cfokit.activity import api as activity_api
from cfokit.activity import mcp as activity_mcp
from cfokit.activity.config import FeedSettings
from cfokit.assignment import api as assignment_api
from cfokit.assignment import mcp as assignment_mcp
from cfokit.conversations import api as conversations_api
from cfokit.imports import api as imports_api
from cfokit.imports import mcp as imports_mcp
from cfokit.ledger.api import create_app
from cfokit.ledger.config import Settings
from cfokit.ledger.mcp import acting, create_server
from cfokit.ledger.repository.unit_of_work import Database
from cfokit.ledger.service.authentication import Authenticator
from cfokit.server.web import mount_web_client

__all__ = ["mcp_server", "rest_app"]


def mcp_server(settings: Settings, authenticator: Authenticator | None = None) -> MCPServer:
    """The MCP surface: the ledger's tools, plus each module's.

    Import contributes a read and nothing else. Books are imported on the getting-started pages,
    which read the export in the person's browser and post it over REST with their own token, so
    no figure passes through a model (ADR-0058); what the agent reads afterwards is what the
    import was reconciled to.
    """
    server = create_server(settings, authenticator=authenticator)
    imports_mcp.register(server, Database(settings.database_url), acting=acting)
    assignment_mcp.register(server, Database(settings.database_url), acting=acting)
    activity_mcp.register(server, Database(settings.database_url), acting=acting)
    return server


def rest_app(
    settings: Settings,
    authenticator: Authenticator | None = None,
    web_root: Path | None = None,
    feed: FeedSettings | None = None,
) -> FastAPI:
    """The REST surface: the ledger's routes, plus each module's.

    Import contributes its own router rather than being mounted by the ledger's adapter, which
    would be the dependency ADR-0022's contract forbids. It is included unconditionally: the
    routes take a body, not a path, so unlike the MCP tools they are not a file-read primitive
    and there is nothing to withhold until a deployment asks for it (ADR-0041).

    `web_root` is the web client's static build, served at `/app/` when given (ADR-0049 § 5).
    The image always carries one; a test or a source checkout without a build passes none.

    `feed` is the deployment's bank feed. Its routes are served either way and refuse without
    one, so the published contract does not depend on configuration (ADR-0062 § 3). With Plaid,
    the client may load Plaid Link from Plaid's own address, and only then (ADR-0086).
    """
    app = create_app(settings, authenticator=authenticator)
    app.state.feed = feed.wiring() if feed is not None else None
    app.include_router(imports_api.router)
    app.include_router(assignment_api.router)
    app.include_router(activity_api.router)
    app.include_router(conversations_api.router)
    if web_root is not None:
        mount_web_client(
            app,
            web_root,
            settings.auth_issuer_url,
            settings.agent_public_base_url,
            plaid_api_url=None if feed is None else feed.plaid_api_url,
        )
    return app
