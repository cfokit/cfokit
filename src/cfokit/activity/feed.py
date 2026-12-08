"""A bank feed's shapes, and the provider protocol every feed provider meets (ADR-0062 § 2).

The third producer of account activity, after an uploaded statement and a fetched one. What
makes it different is that nobody transcribed it: the bank's own ledger sends each transaction
with an identifier it keeps, so the line is its own evidence, and the statement's balancing
check (ADR-0046) has nothing to add.

**Five operations, and only these:** begin linking an account, complete the link, synchronize
from a cursor, report the connection's health, and remove it. Plaid is the provider CFOKit
calls (ADR-0062), and the replay provider is the same Plaid code with its HTTPS calls answered
from responses CFOKit wrote, so local development and the suite exercise the production path
rather than a stand-in for it.

**Nothing outside the synchronization creates a line whose source is a feed** (ADR-0062 § 1).
That is why this module has types and no interface: the published candidate shape refuses
`feed` from every caller, and the only producer of a feed line is the work that runs a sync.

What is here is pure: no I/O, no clock, no database.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from urllib.parse import urlsplit

__all__ = [
    "AccessToken",
    "Change",
    "ChangeKind",
    "FeedTransaction",
    "Health",
    "LinkCompleted",
    "LinkStarted",
    "Provider",
    "ProviderAccount",
    "Synchronized",
    "line_reference",
    "replay_allowed",
]


class AccessToken:
    """A provider's long-lived credential for one connection.

    Wrapped so it cannot be printed by accident: its `repr` and `str` say what it is and never
    what it holds, so a log line, an exception or an f-string that reaches one shows nothing.
    `reveal` is the one way out, and it is called only where the token is sent to the provider
    or sealed (ADR-0062 § 6).
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not value:
            raise ValueError("an access token is never empty")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "AccessToken(<sealed>)"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        return isinstance(other, AccessToken) and other._value == self._value

    def __hash__(self) -> int:
        return hash(self._value)


@dataclass(frozen=True)
class ProviderAccount:
    """One account at the institution, as the provider names it. Mapped by a person to one of
    the entity's own ledger accounts when the connection is made (ADR-0062 § 3)."""

    account_id: str
    name: str
    mask: str | None
    type: str
    subtype: str | None
    currency: str | None


@dataclass(frozen=True)
class LinkStarted:
    """What the connect page hands the provider's own linking screen. Short-lived."""

    link_token: str
    expires_at: datetime


@dataclass(frozen=True)
class LinkCompleted:
    """A finished link: the provider's id for the connection, its credential, and the
    accounts it reaches."""

    item_id: str
    access_token: AccessToken
    institution_name: str | None
    accounts: tuple[ProviderAccount, ...]


class ChangeKind(StrEnum):
    ADDED = "added"
    MODIFIED = "modified"
    REMOVED = "removed"


@dataclass(frozen=True)
class FeedTransaction:
    """A transaction as the provider stated it, translated only in sign.

    **Signed the way a posting is signed: positive is a debit** to the account the transaction
    appeared on — the translation `candidate.py` puts on every producer. Money leaving a bank
    account credits it; a purchase on a card credits the card's liability. Either way it is
    money out, which a provider reporting outflows as positive needs negating, and nothing else.
    """

    transaction_id: str
    account_id: str
    on: date
    amount: Decimal
    currency: str
    payee: str
    description: str | None
    pending: bool
    pending_transaction_id: str | None


@dataclass(frozen=True)
class Change:
    """One entry in a synchronization, kept exactly as received (ADR-0062 § 4).

    `received` is the provider's own JSON for the entry, stored beside the translation so a
    later question — "what did the bank say?" — is answered from the bank's words rather than
    from ours. A removal carries no transaction, because the provider sends none.
    """

    kind: ChangeKind
    transaction_id: str
    account_id: str
    transaction: FeedTransaction | None
    received: str

    def bookable(self) -> bool:
        """Whether this change may become a line: an added, posted transaction.

        A pending transaction is stored and never booked (ADR-0062 § 5) — it can still change
        amount or vanish, and the bank posts it again under a new id when it settles. A
        modification or a removal of something already coded is a question for a person, never
        an edit, so neither becomes a line either.
        """
        return (
            self.kind is ChangeKind.ADDED
            and self.transaction is not None
            and not self.transaction.pending
        )


@dataclass(frozen=True)
class Synchronized:
    """Everything one synchronization received, from one cursor to the next.

    Complete or absent: a provider either reads to the end of the changes or raises, so a
    caller never stores half a sync and advances the cursor past the other half (ADR-0062 § 4).
    `cursor_after` is None only while the provider has no history ready to give.
    """

    cursor_before: str | None
    cursor_after: str | None
    changes: tuple[Change, ...]
    accounts: tuple[ProviderAccount, ...]
    update_status: str | None
    pages: int
    restarts: int


@dataclass(frozen=True)
class Health:
    """A connection as the provider reports it. `error_code` is the provider's own, and a
    connection carrying one waits for the person to repair it (ADR-0062 § 7)."""

    item_id: str
    institution_name: str | None
    error_code: str | None
    last_successful_update: datetime | None
    last_failed_update: datetime | None
    consent_expires_at: datetime | None


class Provider(Protocol):
    """A feed provider. Every operation that holds a credential takes it as an `AccessToken`
    and none returns it but `complete_link`, which is where one is born."""

    def begin_link(
        self, *, user_reference: str, webhook: str | None, repairing: AccessToken | None = None
    ) -> LinkStarted: ...

    def complete_link(self, public_token: str) -> LinkCompleted: ...

    def synchronize(self, token: AccessToken, cursor: str | None) -> Synchronized: ...

    def health(self, token: AccessToken) -> Health: ...

    def remove(self, token: AccessToken) -> None: ...


def line_reference(connection_id: str, transaction_id: str) -> str:
    """A feed line's source reference: `feed:{connection}:{provider transaction id}`.

    The provider's id is stable for a posted transaction and unique within a connection, so
    synchronizing the same change twice replays rather than booking it twice (ADR-0062 § 5).
    """
    if not connection_id or not transaction_id:
        raise ValueError("a feed line names its connection and the provider's transaction")
    return f"feed:{connection_id}:{transaction_id}"


def replay_allowed(public_base_url: str) -> bool:
    """Whether a deployment at this address may run the replay provider.

    Only on a loopback address or a `.localhost` name (ADR-0062 § 2). A replay invents a bank;
    on a deployment anyone else can reach, its lines would sit in real books looking like a
    bank's. The address comes from `PUBLIC_BASE_URL`, which is authoritative for what a service
    says about itself — never a request header, which behind a proxy can say anything.
    """
    host = urlsplit(public_base_url).hostname
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
