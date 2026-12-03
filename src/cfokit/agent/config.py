"""The agent's configuration, from environment variables only (ADR-0004).

A component reads the three every component reads (ADR-0032, `infra/README.md`), the issuer the
API already names, and its own. Nothing here reads cloud metadata, and nothing names a provider
SDK at module scope.

No audience: the exchanged token's audience is the one the issuer binds every token in the
realm to, so the agent asks for none (RFC 8693 § 2.1 makes it optional) and the API validates
what comes back as it validates any token.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

__all__ = ["DEFAULT_MODEL", "AgentSettings"]

# The model a deployment uses unless it names another. Pinned here and recorded with every
# response, so a change of model is a change to this value, visible in the history (`SOC1-35`).
DEFAULT_MODEL = "claude-opus-5-5"

# Federation is configured by these three together, read by the Anthropic SDK itself, which also
# reads ANTHROPIC_WORKSPACE_ID where the rule needs it (ADR-0085, `infra/README.md`).
FEDERATION = (
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_IDENTITY_TOKEN_FILE",
)

# Where the image carries the skill (ADR-0075 § 2).
DEFAULT_SKILL = Path("/opt/cfokit/skills/cfokit/bookkeeper/SKILL.md")


class ConfigError(RuntimeError):
    """A required variable is missing. Raised at start, so the agent fails at once rather than
    on its first turn (`infra/README.md`)."""

    code = "config_error"


@dataclass(frozen=True, slots=True)
class AgentSettings:
    api_url: str
    mcp_url: str
    issuer_url: str
    client_id: str
    client_secret: str
    model: str
    skill_path: Path
    # The inference credential: an API key, or a federation rule the Anthropic SDK exchanges a
    # workload's identity token for (ADR-0085). One or the other; with neither, the agent is off
    # and says so, and nothing else changes (ADR-0075 § 2).
    anthropic_api_key: str | None
    anthropic_federation: bool
    # The web client's origin, the one browser origin allowed to call the agent (CORS). The
    # agent has its own address, as the MCP service does, so the chat window's request is
    # cross-origin on a stack with no load balancer in front (ADR-0075 § 1).
    web_origin: str
    port: int
    # HTTPS from these, as the other services serve it; both or neither.
    tls_cert_file: str | None
    tls_key_file: str | None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AgentSettings:
        source = os.environ if env is None else env

        def required(name: str) -> str:
            value = source.get(name, "").strip()
            if not value:
                raise ConfigError(f"{name} is required")
            return value

        tls_cert_file = source.get("TLS_CERT_FILE", "").strip() or None
        tls_key_file = source.get("TLS_KEY_FILE", "").strip() or None
        if (tls_cert_file is None) != (tls_key_file is None):
            raise ConfigError("TLS_CERT_FILE and TLS_KEY_FILE are set together, or not at all")

        anthropic_api_key = source.get("ANTHROPIC_API_KEY", "").strip() or None
        federation = {name: source.get(name, "").strip() for name in FEDERATION}
        if any(federation.values()):
            missing = [name for name, value in federation.items() if not value]
            if missing:
                raise ConfigError(
                    f"{missing[0]} is required with the other federation variables"
                )
            if anthropic_api_key is not None:
                # The SDK would quietly prefer the key; refusing says which one is meant.
                raise ConfigError("ANTHROPIC_API_KEY and federation are set together; set one")

        return cls(
            api_url=required("CFOKIT_API_URL").rstrip("/"),
            mcp_url=required("CFOKIT_MCP_URL"),
            issuer_url=required("AUTH_ISSUER_URL").rstrip("/"),
            client_id=required("AUTH_CLIENT_ID"),
            client_secret=required("AUTH_CLIENT_SECRET"),
            model=source.get("CFOKIT_AGENT_MODEL", "").strip() or DEFAULT_MODEL,
            skill_path=Path(source.get("CFOKIT_AGENT_SKILL", "").strip() or DEFAULT_SKILL),
            anthropic_api_key=anthropic_api_key,
            anthropic_federation=all(federation.values()),
            web_origin=required("WEB_PUBLIC_BASE_URL").rstrip("/"),
            port=int(source.get("PORT", "").strip() or "8082"),
            tls_cert_file=tls_cert_file,
            tls_key_file=tls_key_file,
        )
