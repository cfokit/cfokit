"""The Plaid provider: the five feed operations over Plaid's API (ADR-0062 § 2).

**HTTPS from the standard library, not Plaid's SDK.** Six endpoints, each one JSON POST, is less
code than a dependency, and the runtime dependencies are few on purpose. Every call goes
through a `Transport`, which is the only thing that touches the network; the replay provider is
this same class over a transport that answers from responses CFOKit wrote, so a test of the
replay is a test of this code.

**Every number is read as a decimal** (`parse_float=Decimal`), because a float that has touched
a bank amount has already rounded it (ADR-0005).

**The credential never leaves.** An `AccessToken` goes into a request body bound for Plaid and
nowhere else: no message, no exception, no stored response carries it. A Plaid error is
reported by its `error_code`, never by its `error_message`, which can carry an institution's
text.

Each endpoint's shape is Plaid's published reference, cited where it is read:
https://plaid.com/docs/api/.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Protocol

from cfokit.activity.errors import FeedProviderFailed, FeedSyncUnsettled
from cfokit.activity.feed import (
    AccessToken,
    Change,
    ChangeKind,
    FeedTransaction,
    Health,
    LinkCompleted,
    LinkStarted,
    ProviderAccount,
    Synchronized,
)

__all__ = [
    "MUTATION_DURING_PAGINATION",
    "HttpsTransport",
    "PlaidProvider",
    "Response",
    "Transport",
    "decode",
]

BASE_URLS = {
    "sandbox": "https://sandbox.plaid.com",
    "production": "https://production.plaid.com",
}
"""Plaid's two hosts (https://plaid.com/docs/api/#api-host). Development was retired."""

MUTATION_DURING_PAGINATION = "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"
"""Plaid's word that the data moved while a client was paging, and the client must restart from
the first cursor of that update (https://plaid.com/docs/errors/transactions/)."""


@dataclass(frozen=True)
class Response:
    status: int
    body: dict[str, Any]


class Transport(Protocol):
    """The one place a request leaves. `path` is Plaid's, like `/transactions/sync`."""

    def post(self, path: str, body: Mapping[str, Any]) -> Response: ...


def decode(raw: bytes | str) -> dict[str, Any]:
    """A Plaid response, every number a `Decimal`. Plaid writes amounts as JSON numbers."""
    found = json.loads(raw, parse_float=Decimal)
    if not isinstance(found, dict):
        raise FeedProviderFailed("the provider answered with something other than an object")
    return found


class HttpsTransport:
    """Plaid over HTTPS. Credentials travel as headers, which Plaid accepts in place of body
    fields (https://plaid.com/docs/api/#api-access), so no request body logged anywhere could
    carry them."""

    def __init__(
        self, *, environment: str, client_id: str, secret: str, timeout_seconds: int = 30
    ) -> None:
        if environment not in BASE_URLS:
            raise ValueError(f"unknown Plaid environment: {environment!r}")
        self._base = BASE_URLS[environment]
        self._client_id = client_id
        self._secret = secret
        self._timeout = timeout_seconds

    def __repr__(self) -> str:
        return f"HttpsTransport({self._base})"

    def post(self, path: str, body: Mapping[str, Any]) -> Response:
        # Always https: the base is one of BASE_URLS, never a caller's.
        request = urllib.request.Request(  # noqa: S310
            self._base + path,
            data=json.dumps(body, default=str).encode(),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "PLAID-CLIENT-ID": self._client_id,
                "PLAID-SECRET": self._secret,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as answered:  # noqa: S310
                return Response(answered.status, decode(answered.read()))
        except urllib.error.HTTPError as refused:
            try:
                return Response(refused.code, decode(refused.read()))
            except ValueError, FeedProviderFailed:
                raise FeedProviderFailed(
                    f"{path} failed with HTTP {refused.code} and no readable error"
                ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as unreachable:
            raise FeedProviderFailed(
                f"{path} could not reach the provider: {type(unreachable).__name__}"
            ) from None


class PlaidProvider:
    """The feed provider protocol over Plaid."""

    def __init__(
        self,
        transport: Transport,
        *,
        client_name: str = "CFOKit",
        country_codes: tuple[str, ...] = ("US",),
        language: str = "en",
        days_requested: int = 730,
        page_size: int = 500,
        max_restarts: int = 3,
    ) -> None:
        # https://plaid.com/docs/api/link/#linktokencreate: client_name at most 30 characters;
        # days_requested 1 to 730. /transactions/sync: count at most 500.
        if not 0 < len(client_name) <= 30:
            raise ValueError("Plaid shows a client name of 1 to 30 characters")
        if not 1 <= days_requested <= 730:
            raise ValueError("Plaid gives 1 to 730 days of history")
        if not 1 <= page_size <= 500:
            raise ValueError("Plaid pages 1 to 500 transactions at a time")
        self._transport = transport
        self._client_name = client_name
        self._country_codes = list(country_codes)
        self._language = language
        self._days = days_requested
        self._page_size = page_size
        self._max_restarts = max_restarts

    def _call(self, path: str, body: Mapping[str, Any]) -> dict[str, Any]:
        answered = self._transport.post(path, body)
        if answered.status == 200 and "error_code" not in answered.body:
            return answered.body
        # https://plaid.com/docs/errors/: every error carries error_type and error_code.
        code = answered.body.get("error_code")
        provider_code = code if isinstance(code, str) and code else None
        raise FeedProviderFailed(
            f"{path} was refused by the provider ({provider_code or answered.status})",
            provider_code=provider_code,
        )

    def begin_link(
        self, *, user_reference: str, webhook: str | None, repairing: AccessToken | None = None
    ) -> LinkStarted:
        # https://plaid.com/docs/api/link/#linktokencreate. `user.client_user_id` must carry no
        # personal information, so it is an id of ours. Repair is Link's update mode: the
        # existing credential, and no products.
        body: dict[str, Any] = {
            "client_name": self._client_name,
            "language": self._language,
            "country_codes": self._country_codes,
            "user": {"client_user_id": user_reference},
        }
        if webhook:
            body["webhook"] = webhook
        if repairing is None:
            body["products"] = ["transactions"]
            body["transactions"] = {"days_requested": self._days}
        else:
            body["access_token"] = repairing.reveal()
        answered = self._call("/link/token/create", body)
        return LinkStarted(
            link_token=_text(answered, "link_token"),
            expires_at=_instant(_text(answered, "expiration")),
        )

    def complete_link(self, public_token: str) -> LinkCompleted:
        # https://plaid.com/docs/api/items/#itempublic_tokenexchange, then the accounts the new
        # item reaches: https://plaid.com/docs/api/accounts/#accountsget.
        exchanged = self._call("/item/public_token/exchange", {"public_token": public_token})
        token = AccessToken(_text(exchanged, "access_token"))
        accounts = self._call("/accounts/get", {"access_token": token.reveal()})
        item = accounts.get("item") or {}
        return LinkCompleted(
            item_id=_text(exchanged, "item_id"),
            access_token=token,
            institution_name=_optional_text(item, "institution_name"),
            accounts=tuple(_account(entry) for entry in accounts.get("accounts", [])),
        )

    def synchronize(self, token: AccessToken, cursor: str | None) -> Synchronized:
        """Read every change since `cursor`, to the end, or raise.

        Restarted from `cursor` itself when Plaid reports that the data moved during paging,
        as Plaid's reference requires (https://plaid.com/docs/api/products/transactions/#
        transactionssync); any other refusal raises at once, and nothing read so far is
        returned, so a caller has nothing partial to store.
        """
        for restarts in range(self._max_restarts + 1):
            try:
                return self._read(token, cursor, restarts)
            except FeedProviderFailed as refused:
                if refused.provider_code != MUTATION_DURING_PAGINATION:
                    raise
        raise FeedSyncUnsettled(
            f"the provider's data kept changing through {self._max_restarts + 1} attempts"
        )

    def _read(self, token: AccessToken, cursor: str | None, restarts: int) -> Synchronized:
        changes: list[Change] = []
        accounts: tuple[ProviderAccount, ...] = ()
        current = cursor
        pages = 0
        while True:
            body: dict[str, Any] = {
                "access_token": token.reveal(),
                "count": self._page_size,
                "options": {"include_original_description": True},
            }
            if current:
                body["cursor"] = current
            else:
                body["options"]["days_requested"] = self._days
            answered = self._call("/transactions/sync", body)
            pages += 1
            for entry in answered.get("added", []):
                changes.append(_changed(ChangeKind.ADDED, entry))
            for entry in answered.get("modified", []):
                changes.append(_changed(ChangeKind.MODIFIED, entry))
            for entry in answered.get("removed", []):
                changes.append(_removed(entry))
            accounts = tuple(_account(entry) for entry in answered.get("accounts", []))
            following = answered.get("next_cursor") or None
            if not answered.get("has_more"):
                return Synchronized(
                    cursor_before=cursor,
                    # An empty cursor means Plaid has nothing ready yet; staying where we were
                    # is the only cursor that loses nothing.
                    cursor_after=following or current,
                    changes=tuple(changes),
                    accounts=accounts,
                    update_status=_optional_text(answered, "transactions_update_status"),
                    pages=pages,
                    restarts=restarts,
                )
            if following is None:
                raise FeedProviderFailed(
                    "/transactions/sync said there was more but gave no cursor"
                )
            current = following

    def health(self, token: AccessToken) -> Health:
        # https://plaid.com/docs/api/items/#itemget
        answered = self._call("/item/get", {"access_token": token.reveal()})
        item = answered.get("item") or {}
        error = item.get("error") or {}
        transactions = (answered.get("status") or {}).get("transactions") or {}
        return Health(
            item_id=_text(item, "item_id"),
            institution_name=_optional_text(item, "institution_name"),
            error_code=_optional_text(error, "error_code"),
            last_successful_update=_optional_instant(transactions, "last_successful_update"),
            last_failed_update=_optional_instant(transactions, "last_failed_update"),
            consent_expires_at=_optional_instant(item, "consent_expiration_time"),
        )

    def remove(self, token: AccessToken) -> None:
        # https://plaid.com/docs/api/items/#itemremove
        self._call("/item/remove", {"access_token": token.reveal()})


def _text(found: Mapping[str, Any], key: str) -> str:
    value = found.get(key)
    if not isinstance(value, str) or not value:
        raise FeedProviderFailed(f"the provider's answer has no {key}")
    return value


def _optional_text(found: Mapping[str, Any], key: str) -> str | None:
    value = found.get(key)
    return value if isinstance(value, str) and value else None


def _instant(raw: str) -> datetime:
    try:
        found = datetime.fromisoformat(raw)
    except ValueError:
        raise FeedProviderFailed("the provider sent a time that is not ISO 8601") from None
    return found if found.tzinfo else found.replace(tzinfo=UTC)


def _optional_instant(found: Mapping[str, Any], key: str) -> datetime | None:
    raw = _optional_text(found, key)
    return _instant(raw) if raw else None


def _decimal(raw: object) -> Decimal:
    # A whole amount arrives as a JSON integer, which parse_float does not see.
    if isinstance(raw, bool) or not isinstance(raw, (int, Decimal)):
        raise FeedProviderFailed("the provider sent an amount that is not a number")
    return Decimal(raw)


def _received(entry: Mapping[str, Any]) -> str:
    """The entry as Plaid sent it, keys sorted so the same entry is the same text. A decimal is
    written as its own digits — the value Plaid sent, at the scale it sent it."""
    return json.dumps(entry, sort_keys=True, default=str, ensure_ascii=False)


def _account(entry: Mapping[str, Any]) -> ProviderAccount:
    # https://plaid.com/docs/api/accounts/#accountsget
    balances = entry.get("balances") or {}
    return ProviderAccount(
        account_id=_text(entry, "account_id"),
        name=_optional_text(entry, "name") or _text(entry, "account_id"),
        mask=_optional_text(entry, "mask"),
        type=_optional_text(entry, "type") or "other",
        subtype=_optional_text(entry, "subtype"),
        currency=_optional_text(balances, "iso_currency_code")
        or _optional_text(balances, "unofficial_currency_code"),
    )


def _changed(kind: ChangeKind, entry: Mapping[str, Any]) -> Change:
    transaction = _transaction(entry)
    return Change(
        kind=kind,
        transaction_id=transaction.transaction_id,
        account_id=transaction.account_id,
        transaction=transaction,
        received=_received(entry),
    )


def _removed(entry: Mapping[str, Any]) -> Change:
    # A removal is only {transaction_id, account_id}.
    return Change(
        kind=ChangeKind.REMOVED,
        transaction_id=_text(entry, "transaction_id"),
        account_id=_text(entry, "account_id"),
        transaction=None,
        received=_received(entry),
    )


def _transaction(entry: Mapping[str, Any]) -> FeedTransaction:
    # https://plaid.com/docs/api/products/transactions/#transactionssync, "amount": "Positive
    # values when money moves out of the account; negative values when money moves in." A
    # posting is the other way round, positive a debit, for a bank account and a card alike.
    currency = _optional_text(entry, "iso_currency_code") or _optional_text(
        entry, "unofficial_currency_code"
    )
    if currency is None:
        raise FeedProviderFailed("the provider sent a transaction with no currency")
    try:
        on = date.fromisoformat(_text(entry, "date"))
    except ValueError:
        raise FeedProviderFailed("the provider sent a date that is not ISO 8601") from None
    payee = (
        _optional_text(entry, "merchant_name")
        or _optional_text(entry, "name")
        or _optional_text(entry, "original_description")
    )
    if payee is None:
        raise FeedProviderFailed("the provider sent a transaction naming no one")
    return FeedTransaction(
        transaction_id=_text(entry, "transaction_id"),
        account_id=_text(entry, "account_id"),
        on=on,
        amount=-_decimal(entry.get("amount")),
        currency=currency,
        payee=payee,
        description=_optional_text(entry, "original_description")
        or _optional_text(entry, "name"),
        pending=entry.get("pending") is True,
        pending_transaction_id=_optional_text(entry, "pending_transaction_id"),
    )
