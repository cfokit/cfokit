"""Which inference credential the agent's model is built with (ADR-0085).

ADR-0036 layer 1, with no network: building the client exchanges nothing. The expected values
come from the Claude API's documentation of workload identity federation, under which the SDK's
client built with no arguments takes federation from the rule, the organization and the token
file in the environment, and an API key outranks it."""

from __future__ import annotations

from pathlib import Path

import pytest
from anthropic import AsyncAnthropic, WorkloadIdentityCredentials
from pydantic_ai.models.anthropic import AnthropicModel

from cfokit.agent.__main__ import _model
from cfokit.agent.config import AgentSettings

REQUIRED = {
    "CFOKIT_API_URL": "https://ledger:8080/",
    "CFOKIT_MCP_URL": "https://mcp:8081/mcp",
    "AUTH_ISSUER_URL": "https://issuer.example/realms/cfokit",
    "AUTH_CLIENT_ID": "cfokit-agent",
    "AUTH_CLIENT_SECRET": "out-of-band",
    "WEB_PUBLIC_BASE_URL": "https://books.example/",
}


def test_with_no_credential_the_chat_is_off() -> None:
    assert _model(AgentSettings.from_env(REQUIRED)) is None


def test_federation_builds_a_client_that_exchanges_the_workload_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = tmp_path / "token"
    token.write_text("header.payload.signature", encoding="ascii")
    federation = {
        "ANTHROPIC_FEDERATION_RULE_ID": "fdrl_example",
        "ANTHROPIC_ORGANIZATION_ID": "00000000-0000-0000-0000-000000000000",
        "ANTHROPIC_IDENTITY_TOKEN_FILE": str(token),
    }
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in federation.items():
        monkeypatch.setenv(name, value)

    model = _model(AgentSettings.from_env({**REQUIRED, **federation}))

    assert isinstance(model, AnthropicModel)
    assert isinstance(model.client, AsyncAnthropic)
    assert isinstance(model.client.credentials, WorkloadIdentityCredentials)
    assert model.client.api_key is None
