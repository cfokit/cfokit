"""This module's refusals, subclassing the ledger's so both adapters render them alike.

Every code is published in `docs/contracts/error-codes.json` the moment the class exists.
"""

from __future__ import annotations

from cfokit.ledger.errors import LedgerError

__all__ = [
    "FeedAccountUnknown",
    "FeedAlreadyConnected",
    "FeedConnectionNotFound",
    "FeedKeyUnavailable",
    "FeedProviderFailed",
    "FeedSyncUnsettled",
    "FeedTokenUnreadable",
    "FeedUnavailable",
    "LineOutsidePeriod",
    "StatementDoesNotBalance",
    "StatementInvalid",
    "StatementNotFound",
    "StatementOverlaps",
]


class StatementInvalid(LedgerError):
    """A statement that cannot be read as one: a period ending before it starts, a line
    moving nothing, a line with no payee."""

    code = "statement_invalid"
    status = 422


class StatementDoesNotBalance(LedgerError):
    """The lines do not account exactly for the movement from opening to closing balance.

    The check that catches a misread figure. Every amount on an uploaded statement was
    transcribed, and the statement's own balances are the only independent evidence of what
    it said (ADR-0046). No tolerance, because `NFR-01` allows none.
    """

    code = "statement_does_not_balance"
    status = 422


class LineOutsidePeriod(LedgerError):
    """A line is dated outside the period the statement says it covers."""

    code = "line_outside_period"
    status = 422


class StatementOverlaps(LedgerError):
    """Another statement for this account already covers part of this period.

    Refused rather than merged. Two statements over one day each claim that day's activity,
    and telling a line that appears on both from two genuinely identical lines is matching
    against what the books already hold — `BKP-13`, which this does not attempt. The same
    statement sent again is not this: it is a replay, and records nothing.
    """

    code = "statement_overlaps"
    status = 409


class StatementNotFound(LedgerError):
    """No statement with this id in this entity."""

    code = "statement_not_found"
    status = 404


class FeedProviderFailed(LedgerError):
    """The bank feed's provider refused a call or could not be reached.

    `provider_code` is the provider's own code — Plaid's `ITEM_LOGIN_REQUIRED`, say — kept
    apart from the message so a connection's repair can branch on it. The message names the
    code and the operation and nothing the provider returned beyond them, because a provider's
    message can carry an account name or an institution's text.
    """

    code = "feed_provider_failed"
    status = 502

    def __init__(self, message: str, *, provider_code: str | None = None) -> None:
        super().__init__(message)
        self.provider_code = provider_code


class FeedSyncUnsettled(LedgerError):
    """A synchronization kept changing underneath itself and was abandoned.

    The provider asks a client to restart from the first cursor when the data moves during
    paging (ADR-0062 § 4). Bounded, so a connection that never settles fails its run and is
    retried later rather than holding a worker.
    """

    code = "feed_sync_unsettled"
    status = 503


class FeedTokenUnreadable(LedgerError):
    """A sealed feed credential could not be opened.

    Either the key is not the one it was sealed with, or the sealed bytes were moved to
    another connection or another entity — which the seal binds them to (ADR-0062 § 6). Never
    carries the bytes.
    """

    code = "feed_token_unreadable"
    status = 500


class FeedKeyUnavailable(LedgerError):
    """The key that seals feed credentials could not be used just now.

    On GCP the key is in Cloud KMS, reached over HTTPS with the process's own identity
    (ADR-0062 § 6); this is that service unreachable, or refusing this process. Nothing was
    sealed or opened, and the request can be tried again. Distinct from a credential that does
    not open, which no retry fixes.
    """

    code = "feed_key_unavailable"
    status = 503


class FeedConnectionNotFound(LedgerError):
    """No bank feed connection with this id in this entity."""

    code = "feed_connection_not_found"
    status = 404


class FeedAlreadyConnected(LedgerError):
    """The entity already holds this link to the institution (ADR-0062 § 3).

    A second connection to the same link would sync every transaction twice. The person
    repairs the one they have instead.
    """

    code = "feed_already_connected"
    status = 409


class FeedAccountUnknown(LedgerError):
    """A mapping names a provider account the link does not reach."""

    code = "feed_account_unknown"
    status = 422


class FeedUnavailable(LedgerError):
    """This deployment connects no bank: it names no feed provider (ADR-0062 § 2).

    The routes are served either way, because the published contract does not depend on how a
    deployment is configured; this is what they answer where uploads remain the only way in.
    """

    code = "feed_unavailable"
    status = 501
