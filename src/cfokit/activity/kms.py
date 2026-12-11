"""Sealing a feed's credential with Cloud KMS, on GCP (ADR-0062 § 6).

The key never leaves KMS. The REST service may only encrypt with it and the worker may only
decrypt, which IAM enforces rather than this code, so the process that faces the internet cannot
read back any token it sealed.

Two calls of KMS's REST API, ``cryptoKeys.encrypt`` and ``cryptoKeys.decrypt``
(https://cloud.google.com/kms/docs/reference/rest/v1/projects.locations.keyRings.cryptoKeys),
over HTTPS with the standard library, authenticated by the service account's access token from
the metadata server: the process's identity, not configuration (ADR-0061 § 3, ADR-0062 § 6).
No Google SDK is a dependency. The entity and connection are the additional authenticated data,
exactly as `LocalSeal` binds them, so a sealed token moved to another row does not open.

Selected by `FEED_TOKEN_KMS_KEY`, the key's resource name. Without it the deployment uses
`LocalSeal`, which needs no cloud account (ADR-0004).
"""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from cfokit.activity.errors import FeedKeyUnavailable, FeedTokenUnreadable
from cfokit.activity.feed import AccessToken
from cfokit.activity.seal import bound_to

__all__ = ["GoogleTransport", "KmsSeal", "Transport"]

KMS_API = "https://cloudkms.googleapis.com/v1/"
METADATA_SERVER = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)

# What a KMS-sealed token starts with, so bytes another seal wrote are refused before any call.
# `LocalSeal` writes 0x01.
_VERSION = b"\x02"


@dataclass(frozen=True)
class Answer:
    status: int
    body: Mapping[str, Any]


class Transport(Protocol):
    def post(self, url: str, body: Mapping[str, Any]) -> Answer: ...


class KmsSeal:
    """A feed credential sealed by a Cloud KMS symmetric key."""

    def __init__(self, key_name: str, transport: Transport | None = None) -> None:
        if not key_name.startswith("projects/") or "/cryptoKeys/" not in key_name:
            raise ValueError(
                "FEED_TOKEN_KMS_KEY is a key's resource name: "
                "projects/…/locations/…/keyRings/…/cryptoKeys/…"
            )
        self._key = key_name
        self._transport = transport if transport is not None else GoogleTransport()

    def __repr__(self) -> str:
        return f"KmsSeal({self._key})"

    def seal(self, token: AccessToken, *, entity_id: str, connection_id: str) -> bytes:
        answer = self._call(
            "encrypt",
            {
                "plaintext": _b64(token.reveal().encode()),
                "additionalAuthenticatedData": _b64(bound_to(entity_id, connection_id)),
            },
        )
        if answer.status != 200 or not isinstance(answer.body.get("ciphertext"), str):
            raise FeedKeyUnavailable(f"KMS refused to seal, HTTP {answer.status}")
        return _VERSION + base64.b64decode(answer.body["ciphertext"])

    def open(self, sealed: bytes, *, entity_id: str, connection_id: str) -> AccessToken:
        if len(sealed) <= 1 or sealed[:1] != _VERSION:
            raise FeedTokenUnreadable("the sealed feed credential is not one this seal wrote")
        answer = self._call(
            "decrypt",
            {
                "ciphertext": _b64(sealed[1:]),
                "additionalAuthenticatedData": _b64(bound_to(entity_id, connection_id)),
            },
        )
        if answer.status == 400:
            # KMS answers INVALID_ARGUMENT when the ciphertext does not open under this key with
            # this authenticated data: moved bytes, or another key's. No retry changes that.
            raise FeedTokenUnreadable(
                "the sealed feed credential does not open for this connection under this key"
            )
        if answer.status != 200 or not isinstance(answer.body.get("plaintext"), str):
            raise FeedKeyUnavailable(f"KMS refused to open, HTTP {answer.status}")
        return AccessToken(base64.b64decode(answer.body["plaintext"]).decode())

    def _call(self, method: str, body: Mapping[str, Any]) -> Answer:
        return self._transport.post(f"{KMS_API}{self._key}:{method}", body)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class GoogleTransport:
    """HTTPS to a Google API as this process's service account.

    The access token comes from the metadata server, which Cloud Run serves to every instance,
    and is reused until a minute before it expires. Nothing is logged: neither token nor body.
    """

    def __init__(self, *, timeout_seconds: int = 10) -> None:
        self._timeout = timeout_seconds
        self._token: str | None = None
        self._expires_at = 0.0  # not-money: a monotonic clock reading, in seconds

    def __repr__(self) -> str:
        return "GoogleTransport()"

    def post(self, url: str, body: Mapping[str, Any]) -> Answer:
        if not url.startswith("https://"):
            raise ValueError("a Google API is reached over HTTPS only")
        request = urllib.request.Request(  # noqa: S310 - https only, checked above
            url,
            data=json.dumps(body).encode(),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._access_token()}",
            },
        )
        return self._send(request)

    def _access_token(self) -> str:
        if self._token is not None and time.monotonic() < self._expires_at:
            return self._token
        request = urllib.request.Request(METADATA_SERVER, headers={"Metadata-Flavor": "Google"})
        answer = self._send(request)
        token = answer.body.get("access_token")
        expires_in = answer.body.get("expires_in")
        if (
            answer.status != 200
            or not isinstance(token, str)
            or not isinstance(expires_in, int)
        ):
            raise FeedKeyUnavailable("this process has no service account token")
        self._token = token
        self._expires_at = time.monotonic() + max(expires_in - 60, 0)
        return token

    def _send(self, request: urllib.request.Request) -> Answer:
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as answered:  # noqa: S310
                return Answer(answered.status, _json(answered.read()))
        except urllib.error.HTTPError as refused:
            return Answer(refused.code, _json(refused.read()))
        except (urllib.error.URLError, TimeoutError, OSError) as unreachable:
            raise FeedKeyUnavailable(
                f"the key service could not be reached: {type(unreachable).__name__}"
            ) from None


def _json(raw: bytes) -> Mapping[str, Any]:
    try:
        decoded = json.loads(raw)
    except ValueError:
        return {}
    return decoded if isinstance(decoded, dict) else {}
