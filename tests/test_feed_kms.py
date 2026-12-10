"""Sealing a feed's credential with Cloud KMS (ADR-0062 § 6).

ADR-0036 layer 1: no database and no network. Expected values come from outside the code:
the request and response fields are those of Cloud KMS's REST reference for
`cryptoKeys.encrypt` and `cryptoKeys.decrypt`
(https://cloud.google.com/kms/docs/reference/rest/v1/projects.locations.keyRings.cryptoKeys/encrypt
and .../decrypt), and the binding is ADR-0062 § 6's: a token sealed for one connection does not
open for another. The fake below stands in for KMS by honoring that same contract.
"""

from __future__ import annotations

import base64
import os
from collections.abc import Mapping
from typing import Any

import pytest

from cfokit.activity.config import load_feed_settings
from cfokit.activity.errors import FeedKeyUnavailable, FeedTokenUnreadable
from cfokit.activity.feed import AccessToken
from cfokit.activity.kms import KMS_API, Answer, KmsSeal
from cfokit.activity.seal import LocalSeal
from cfokit.ledger.errors import ConfigError

KEY_NAME = "projects/books/locations/us-central1/keyRings/cfokit/cryptoKeys/feed-tokens"
ENTITY = "11111111-1111-1111-1111-111111111111"
CONNECTION = "22222222-2222-2222-2222-222222222222"
TOKEN = "access-sandbox-0123"  # noqa: S105 - a stand-in, not a credential


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class FakeKms:
    """KMS's contract: ciphertext opens only with the authenticated data it was sealed with."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Mapping[str, Any]]] = []
        self._held: dict[bytes, tuple[bytes, bytes]] = {}
        self.refuse_with: int | None = None

    def post(self, url: str, body: Mapping[str, Any]) -> Answer:
        self.calls.append((url, body))
        if self.refuse_with is not None:
            return Answer(self.refuse_with, {"error": {"code": self.refuse_with}})
        aad = base64.b64decode(body["additionalAuthenticatedData"])
        if url.endswith(":encrypt"):
            handle = os.urandom(16)
            self._held[handle] = (base64.b64decode(body["plaintext"]), aad)
            return Answer(200, {"name": KEY_NAME, "ciphertext": _b64(handle)})
        held = self._held.get(base64.b64decode(body["ciphertext"]))
        if held is None or held[1] != aad:
            return Answer(400, {"error": {"code": 400, "status": "INVALID_ARGUMENT"}})
        return Answer(200, {"plaintext": _b64(held[0])})


def test_sealing_calls_encrypt_on_the_named_key_with_the_binding() -> None:
    kms = FakeKms()
    KmsSeal(KEY_NAME, kms).seal(AccessToken(TOKEN), entity_id=ENTITY, connection_id=CONNECTION)
    url, body = kms.calls[0]
    assert url == f"{KMS_API}{KEY_NAME}:encrypt"
    assert base64.b64decode(body["plaintext"]) == TOKEN.encode()
    assert (
        base64.b64decode(body["additionalAuthenticatedData"])
        == f"cfokit-feed-token:{ENTITY}:{CONNECTION}".encode()
    )


def test_a_sealed_token_opens_for_its_own_connection_and_holds_no_plaintext() -> None:
    seal = KmsSeal(KEY_NAME, FakeKms())
    sealed = seal.seal(AccessToken(TOKEN), entity_id=ENTITY, connection_id=CONNECTION)
    assert TOKEN.encode() not in sealed
    assert seal.open(sealed, entity_id=ENTITY, connection_id=CONNECTION) == AccessToken(TOKEN)


@pytest.mark.parametrize(
    ("entity", "connection"),
    [
        (ENTITY, "33333333-3333-3333-3333-333333333333"),
        ("44444444-4444-4444-4444-444444444444", CONNECTION),
    ],
)
def test_a_sealed_token_moved_elsewhere_does_not_open(entity: str, connection: str) -> None:
    seal = KmsSeal(KEY_NAME, FakeKms())
    sealed = seal.seal(AccessToken(TOKEN), entity_id=ENTITY, connection_id=CONNECTION)
    with pytest.raises(FeedTokenUnreadable):
        seal.open(sealed, entity_id=entity, connection_id=connection)


def test_a_locally_sealed_token_is_refused_without_calling_kms() -> None:
    kms = FakeKms()
    sealed = LocalSeal(bytes(32)).seal(
        AccessToken(TOKEN), entity_id=ENTITY, connection_id=CONNECTION
    )
    with pytest.raises(FeedTokenUnreadable):
        KmsSeal(KEY_NAME, kms).open(sealed, entity_id=ENTITY, connection_id=CONNECTION)
    assert kms.calls == []


@pytest.mark.parametrize("status", [403, 429, 500, 503])
def test_kms_refusing_is_a_key_unavailable_not_an_unreadable_token(status: int) -> None:
    kms = FakeKms()
    seal = KmsSeal(KEY_NAME, kms)
    sealed = seal.seal(AccessToken(TOKEN), entity_id=ENTITY, connection_id=CONNECTION)
    kms.refuse_with = status
    with pytest.raises(FeedKeyUnavailable):
        seal.seal(AccessToken(TOKEN), entity_id=ENTITY, connection_id=CONNECTION)
    with pytest.raises(FeedKeyUnavailable):
        seal.open(sealed, entity_id=ENTITY, connection_id=CONNECTION)


def test_the_key_is_named_by_its_resource_name() -> None:
    with pytest.raises(ValueError, match="resource name"):
        KmsSeal("feed-tokens", FakeKms())


def test_the_seal_shows_no_token_in_its_repr() -> None:
    assert repr(KmsSeal(KEY_NAME, FakeKms())) == f"KmsSeal({KEY_NAME})"


# --- Which seal a deployment uses: exactly one key, named by the environment


@pytest.fixture
def plaid(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("FEED_TOKEN_KEY", "FEED_TOKEN_KMS_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FEED_PROVIDER", "plaid")
    monkeypatch.setenv("PLAID_ENV", "sandbox")
    monkeypatch.setenv("PLAID_CLIENT_ID", "client")
    monkeypatch.setenv("PLAID_SECRET", "secret")
    return monkeypatch


def test_a_kms_key_selects_the_kms_seal(plaid: pytest.MonkeyPatch) -> None:
    plaid.setenv("FEED_TOKEN_KMS_KEY", KEY_NAME)
    assert isinstance(load_feed_settings("https://books.example.com").build_seal(), KmsSeal)


def test_both_keys_at_once_are_refused(plaid: pytest.MonkeyPatch) -> None:
    plaid.setenv("FEED_TOKEN_KMS_KEY", KEY_NAME)
    plaid.setenv("FEED_TOKEN_KEY", _b64(bytes(32)))
    with pytest.raises(ConfigError, match="not both"):
        load_feed_settings("https://books.example.com")


def test_a_kms_key_that_is_not_a_resource_name_is_refused_at_start(
    plaid: pytest.MonkeyPatch,
) -> None:
    plaid.setenv("FEED_TOKEN_KMS_KEY", "feed-tokens")
    with pytest.raises(ConfigError, match="resource name"):
        load_feed_settings("https://books.example.com")
