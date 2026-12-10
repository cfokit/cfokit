"""A deployment's bank feed, as its environment names it (ADR-0004, ADR-0062 § 2).

Read through the ledger's own helpers, so a missing variable fails the way every other does and
never shows its value. `FEED_PROVIDER` unset is `none`: no feed work runs, and uploads remain
the way activity gets in (`BKP-03`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from cfokit.activity.feed import Provider, replay_allowed
from cfokit.activity.kms import KmsSeal
from cfokit.activity.plaid import BASE_URLS, HttpsTransport, PlaidProvider
from cfokit.activity.replay import replay_provider
from cfokit.activity.seal import LocalSeal, Seal
from cfokit.ledger.config import optional_env, require_env
from cfokit.ledger.errors import ConfigError

__all__ = ["FeedSettings", "FeedWiring", "load_feed_settings"]

ProviderName = Literal["none", "replay", "plaid"]


@dataclass(frozen=True)
class FeedWiring:
    """What a surface needs to connect a bank: the provider, its name, and the seal."""

    provider_name: str
    provider: Provider
    seal: Seal

    def __repr__(self) -> str:
        return f"FeedWiring(provider_name={self.provider_name!r})"


@dataclass(frozen=True)
class FeedSettings:
    """Which provider, and what it needs. Every secret is held as given and never printed."""

    provider: ProviderName
    token_key: str | None = None
    token_kms_key: str | None = None
    plaid_environment: str | None = None
    plaid_client_id: str | None = None
    plaid_secret: str | None = None

    def __repr__(self) -> str:
        return f"FeedSettings(provider={self.provider!r})"

    @property
    def enabled(self) -> bool:
        return self.provider != "none"

    @property
    def plaid_api_url(self) -> str | None:
        """Plaid's API for this deployment, when it connects banks through Plaid; else None."""
        if self.provider != "plaid" or self.plaid_environment is None:
            return None
        return BASE_URLS[self.plaid_environment]

    def build_provider(self) -> Provider:
        if self.provider == "replay":
            return replay_provider()
        if self.provider == "plaid":
            assert self.plaid_environment and self.plaid_client_id and self.plaid_secret  # noqa: S101 - load_feed_settings requires all three
            return PlaidProvider(
                HttpsTransport(
                    environment=self.plaid_environment,
                    client_id=self.plaid_client_id,
                    secret=self.plaid_secret,
                )
            )
        raise ConfigError("this deployment has no bank feed provider")

    def wiring(self) -> FeedWiring | None:
        """The provider and seal built once for a long-lived surface, or None with no feed."""
        if not self.enabled:
            return None
        return FeedWiring(
            provider_name=self.provider, provider=self.build_provider(), seal=self.build_seal()
        )

    def build_seal(self) -> Seal:
        """Cloud KMS where the deployment names a key there, else the local key (ADR-0062)."""
        try:
            if self.token_kms_key is not None:
                return KmsSeal(self.token_kms_key)
            if self.token_key is None:
                raise ConfigError("FEED_TOKEN_KEY or FEED_TOKEN_KMS_KEY is not set")
            return LocalSeal.from_base64(self.token_key)
        except ValueError as exc:
            raise ConfigError(str(exc)) from None


def load_feed_settings(public_base_url: str) -> FeedSettings:
    """Load the feed's configuration, refusing what must not run.

    **The replay provider refuses to start anywhere but a loopback address** (ADR-0062 § 2): it
    invents a bank, and a rule posts what it invents into whatever books it is connected to.
    The address is `PUBLIC_BASE_URL`, which is authoritative for what a service says about
    itself, and every entrypoint reads it, so none of them starts.
    """
    provider = optional_env("FEED_PROVIDER", "none")
    if provider == "none":
        return FeedSettings(provider="none")
    if provider not in ("replay", "plaid"):
        raise ConfigError("FEED_PROVIDER is none, replay or plaid")
    if provider == "replay":
        if not replay_allowed(public_base_url):
            raise ConfigError(
                "FEED_PROVIDER=replay runs only where PUBLIC_BASE_URL is a loopback address"
            )
        settings = FeedSettings(provider="replay", **_sealing())
    else:
        environment = require_env("PLAID_ENV")
        if environment not in BASE_URLS:
            raise ConfigError("PLAID_ENV is sandbox or production")
        settings = FeedSettings(
            provider="plaid",
            **_sealing(),
            plaid_environment=environment,
            plaid_client_id=require_env("PLAID_CLIENT_ID"),
            plaid_secret=require_env("PLAID_SECRET"),
        )
    # A key that cannot seal is found at start, not at the first connection.
    settings.build_seal()
    return settings


def _sealing() -> dict[str, str | None]:
    """Exactly one key seals the credential: a Cloud KMS key's name, or a local key."""
    kms_key = optional_env("FEED_TOKEN_KMS_KEY", "") or None
    local_key = optional_env("FEED_TOKEN_KEY", "") or None
    if kms_key is not None and local_key is not None:
        raise ConfigError("set FEED_TOKEN_KMS_KEY or FEED_TOKEN_KEY, not both")
    if kms_key is None and local_key is None:
        raise ConfigError("FEED_TOKEN_KEY or FEED_TOKEN_KMS_KEY is not set")
    return {"token_key": local_key, "token_kms_key": kms_key}
