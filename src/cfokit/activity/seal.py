"""Sealing a feed's credential at rest (ADR-0062 § 6).

A provider's access token reads a business's bank history for as long as it lives, so it is
never stored as written. It is sealed before it reaches the database and opened only inside the
work that synchronizes.

**Bound to where it belongs.** The entity's id and the connection's id are the authenticated
data of the seal, so sealed bytes copied onto another connection, or into another company's
row, do not open — a database write that moves them cannot also move what they unlock.

Two seals meet one protocol. On GCP, `cfokit.activity.kms.KmsSeal`: a Cloud KMS key the
service can only encrypt with and the work can only decrypt with, named by `FEED_TOKEN_KMS_KEY`.
Here, and everywhere without a cloud account, `LocalSeal`: AES-256-GCM from `cryptography`,
which is already a dependency (ADR-0057), under a key from `FEED_TOKEN_KEY`.
"""

from __future__ import annotations

import base64
import binascii
import os
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from cfokit.activity.errors import FeedTokenUnreadable
from cfokit.activity.feed import AccessToken

__all__ = ["LocalSeal", "Seal", "bound_to"]

_NONCE_BYTES = 12
_VERSION = b"\x01"


class Seal(Protocol):
    def seal(self, token: AccessToken, *, entity_id: str, connection_id: str) -> bytes: ...

    def open(self, sealed: bytes, *, entity_id: str, connection_id: str) -> AccessToken: ...


def bound_to(entity_id: str, connection_id: str) -> bytes:
    """The authenticated data: which company's which connection the token belongs to."""
    if not entity_id or not connection_id:
        raise ValueError("a sealed token is bound to an entity and a connection")
    return f"cfokit-feed-token:{entity_id}:{connection_id}".encode()


class LocalSeal:
    """AES-256-GCM under a key held in the environment.

    The sealed form is a version byte, a random 96-bit nonce, then the ciphertext with its tag:
    a fresh nonce for every seal, as GCM requires, so sealing one token twice gives two
    different results. The key is never printed.
    """

    def __init__(self, key: bytes) -> None:
        if len(key) != 32:
            raise ValueError("FEED_TOKEN_KEY must be 32 bytes, base64-encoded")
        self._aead = AESGCM(key)

    @classmethod
    def from_base64(cls, encoded: str) -> LocalSeal:
        try:
            key = base64.b64decode(encoded, validate=True)
        except binascii.Error, ValueError:
            raise ValueError("FEED_TOKEN_KEY is not base64") from None
        return cls(key)

    def __repr__(self) -> str:
        return "LocalSeal(<key>)"

    def seal(self, token: AccessToken, *, entity_id: str, connection_id: str) -> bytes:
        nonce = os.urandom(_NONCE_BYTES)
        sealed = self._aead.encrypt(
            nonce, token.reveal().encode(), bound_to(entity_id, connection_id)
        )
        return _VERSION + nonce + sealed

    def open(self, sealed: bytes, *, entity_id: str, connection_id: str) -> AccessToken:
        if len(sealed) <= 1 + _NONCE_BYTES or sealed[:1] != _VERSION:
            raise FeedTokenUnreadable("the sealed feed credential is not one this seal wrote")
        nonce = sealed[1 : 1 + _NONCE_BYTES]
        try:
            opened = self._aead.decrypt(
                nonce, sealed[1 + _NONCE_BYTES :], bound_to(entity_id, connection_id)
            )
        except InvalidTag:
            raise FeedTokenUnreadable(
                "the sealed feed credential does not open for this connection under this key"
            ) from None
        return AccessToken(opened.decode())
