"""A deployment's bank feed configuration, and the work it registers (ADR-0062 § 2).

ADR-0036 layer 1: no database. Expected values are ADR-0062's stated confirmations: the server
refuses to start with `FEED_PROVIDER=replay` and a `PUBLIC_BASE_URL` that is not a loopback
address, and a deployment with no provider runs no feed work.
"""

from __future__ import annotations

import base64

import pytest

from cfokit.activity.config import load_feed_settings
from cfokit.activity.feed_service import FEED_SYNC
from cfokit.ledger.config import Settings
from cfokit.ledger.errors import ConfigError
from cfokit.server.__main__ import main
from cfokit.server.work import kinds

KEY = base64.b64encode(b"\x01" * 32).decode()
SETTINGS = Settings(
    database_url="postgresql://unused",
    public_base_url="https://localhost:8443",
    auth_issuer_url="https://issuer.example",
    auth_audience="cfokit",
)


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "FEED_PROVIDER",
        "FEED_TOKEN_KEY",
        "FEED_TOKEN_KMS_KEY",
        "PLAID_ENV",
        "PLAID_CLIENT_ID",
        "PLAID_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)


def test_no_provider_is_the_default_and_registers_no_feed_work() -> None:
    feed = load_feed_settings("https://books.example.com")
    assert feed.provider == "none"
    assert FEED_SYNC not in kinds(SETTINGS, feed)


@pytest.mark.parametrize(
    "address",
    ["https://books.example.com", "http://10.0.0.5:8080", "https://localhost.example"],
)
def test_the_replay_refuses_to_start_on_a_reachable_address(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    monkeypatch.setenv("FEED_PROVIDER", "replay")
    monkeypatch.setenv("FEED_TOKEN_KEY", KEY)
    with pytest.raises(ConfigError, match="loopback"):
        load_feed_settings(address)


def test_every_entrypoint_refuses_the_replay_on_a_reachable_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before anything is served, the worker or not."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://books.example.com")
    monkeypatch.setenv("AUTH_ISSUER_URL", "https://issuer.example")
    monkeypatch.setenv("AUTH_AUDIENCE", "cfokit")
    monkeypatch.setenv("FEED_PROVIDER", "replay")
    monkeypatch.setenv("FEED_TOKEN_KEY", KEY)
    for entrypoint in (["rest"], ["mcp"], ["work", "--once"]):
        with pytest.raises(ConfigError, match="loopback"):
            main(entrypoint)


def test_the_replay_on_loopback_registers_a_daily_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FEED_PROVIDER", "replay")
    monkeypatch.setenv("FEED_TOKEN_KEY", KEY)
    registered = kinds(SETTINGS, load_feed_settings("https://localhost:8443"))
    interval = registered[FEED_SYNC].interval
    assert interval is not None
    assert interval.total_seconds() == 24 * 60 * 60


@pytest.mark.parametrize(
    "missing", ["FEED_TOKEN_KEY", "PLAID_ENV", "PLAID_CLIENT_ID", "PLAID_SECRET"]
)
def test_plaid_needs_its_key_and_credentials(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    values = {
        "FEED_PROVIDER": "plaid",
        "FEED_TOKEN_KEY": KEY,
        "PLAID_ENV": "sandbox",
        "PLAID_CLIENT_ID": "client",
        "PLAID_SECRET": "secret",
    }
    for name, value in values.items():
        if name != missing:
            monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError, match=missing):
        load_feed_settings("https://books.example.com")


def test_a_key_that_is_not_32_bytes_is_refused_at_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FEED_PROVIDER", "replay")
    monkeypatch.setenv("FEED_TOKEN_KEY", base64.b64encode(b"short").decode())
    with pytest.raises(ConfigError, match="32 bytes"):
        load_feed_settings("https://localhost:8443")


def test_an_unknown_provider_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FEED_PROVIDER", "yodlee")
    with pytest.raises(ConfigError, match="none, replay or plaid"):
        load_feed_settings("https://books.example.com")


def test_the_settings_never_print_a_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FEED_PROVIDER", "plaid")
    monkeypatch.setenv("FEED_TOKEN_KEY", KEY)
    monkeypatch.setenv("PLAID_ENV", "sandbox")
    monkeypatch.setenv("PLAID_CLIENT_ID", "client-id-value")
    monkeypatch.setenv("PLAID_SECRET", "secret-value")
    shown = repr(load_feed_settings("https://books.example.com"))
    assert "secret-value" not in shown
    assert KEY not in shown
