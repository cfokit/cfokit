"""Connecting a bank feed and synchronizing it (ADR-0062 § 3 to § 5).

**The synchronization is the only producer of a feed line** (§ 1). It reads every change since
the connection's cursor, stores each as received in one transaction with the advanced cursor,
and only then says which of them are lines. Handing those lines to assignment is the caller's
— `cfokit.server` composes the two — because modules never depend on each other (ADR-0022), as
`record_statement` leaves its lines to the caller too.

**A sync runs on the grant of the person who connected.** Their grant is read again at every
run, inside the transaction that writes, so revoking it stops the feed at its next sync
(`IAM-15`). The audit rows carry the run's id as their request id (ADR-0061 § 4), which is
what says the act was unattended.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from cfokit.activity.errors import (
    FeedAccountUnknown,
    FeedAlreadyConnected,
    FeedConnectionNotFound,
    FeedProviderFailed,
    FeedTokenUnreadable,
)
from cfokit.activity.feed import LinkCompleted, LinkStarted, Provider, line_reference
from cfokit.activity.feed_repository import (
    MappedAccount,
    StoredConnection,
    changed_lines,
    connection,
    current_cursor,
    holding_link,
    insert_account,
    insert_connection,
    insert_handoff,
    insert_sync,
    lines_of,
    sealed_token,
    syncs_owed,
)
from cfokit.activity.seal import Seal
from cfokit.ledger.errors import AccountNotFound, LedgerError
from cfokit.ledger.repository.unit_of_work import Database, EntityWrite
from cfokit.ledger.service.authorization import Capability, authorize, authorize_own_act
from cfokit.ledger.service.notifications import notify_holders
from cfokit.ledger.service.principal import ActorClass, Principal

__all__ = [
    "FEED_LINE_CHANGED",
    "FEED_SYNC",
    "AccountMapping",
    "FeedLine",
    "LinkedAccount",
    "Owed",
    "Synced",
    "begin_link",
    "connect",
    "feed_user_reference",
    "finish_link",
    "handoffs_owed",
    "record_handoff",
    "synchronize",
]

_log = logging.getLogger(__name__)

FEED_SYNC = "feed_sync"
"""The kind of unattended work a connection's sync is (ADR-0061). Its reference is the
connection's id."""

FEED_LINE_CHANGED = "feed_line_changed"
"""The notification asking a person about a line the bank changed or removed after it was
booked (ADR-0062 § 5). Its subject is the line's reference, so every question about one line is
closed by one answer."""


@dataclass(frozen=True, slots=True)
class AccountMapping:
    """A person's choice: this provider account's activity lands on this ledger account."""

    provider_account_id: str
    account_id: str


@dataclass(frozen=True, slots=True)
class LinkedAccount:
    """One account the linking screen reported, and the ledger account the person chose for it.

    `mask` is the last digits the provider shows, as the screen handed them back: with the
    institution, what tells a duplicate before the exchange (ADR-0062 § 3).
    """

    provider_account_id: str
    mask: str | None
    account_id: str


@dataclass(frozen=True, slots=True)
class Synced:
    """What one synchronization stored. `sync_id` is None when another run had already moved
    the cursor on, in which case this one stored nothing and the other's record stands."""

    sync_id: str | None
    added: int
    modified: int
    removed: int
    pending: int


@dataclass(frozen=True, slots=True)
class FeedLine:
    """A stored change that is a line: added, posted, on a mapped account. Signed as a posting
    is, positive a debit to `account_id`."""

    source_ref: str
    account_id: str
    transaction_date: date
    amount: Decimal
    commodity: str
    payee: str
    description: str | None


@dataclass(frozen=True, slots=True)
class Owed:
    """A sync whose lines are not yet handed off, and whose grant they are handed off on."""

    sync_id: str
    principal: Principal
    lines: tuple[FeedLine, ...]


def connect(
    database: Database,
    *,
    entity_id: str,
    principal: Principal,
    request_id: str,
    provider_name: str,
    completed: LinkCompleted,
    mappings: Sequence[AccountMapping],
    seal: Seal,
) -> str:
    """Store a finished link, its sealed token and its account mappings, and start its sync.

    **A person's own act** (§ 3): their bank goes where they say, so a delegated session may
    not connect one. The first sync is enqueued in the same transaction and the daily
    backstop is started with it, so a connection that exists is one that will sync.
    """
    connection_id = str(uuid.uuid4())
    with database.entity_write(entity_id) as write:
        authorize_own_act(write, principal)
        authorize(write, Capability.RECORD, principal)
        reached = {account.account_id: account for account in completed.accounts}
        mapped: list[MappedAccount] = []
        for mapping in mappings:
            account = reached.get(mapping.provider_account_id)
            if account is None:
                raise FeedAccountUnknown(
                    "a mapping names a provider account this link does not reach"
                )
            if write.account(mapping.account_id) is None:
                raise AccountNotFound(f"no account {mapping.account_id} in this entity")
            mapped.append(
                MappedAccount(
                    provider_account_id=account.account_id,
                    account_id=mapping.account_id,
                    name=account.name,
                    mask=account.mask,
                )
            )
        if len({m.provider_account_id for m in mapped}) != len(mapped):
            raise FeedAccountUnknown("a provider account is mapped once")

        sealed = seal.seal(
            completed.access_token, entity_id=entity_id, connection_id=connection_id
        )
        if not insert_connection(
            write.connection,
            connection_id=connection_id,
            entity_id=entity_id,
            provider=provider_name,
            item_id=completed.item_id,
            institution_name=completed.institution_name,
            connected_by=principal.id,
            sealed=sealed,
        ):
            raise FeedAlreadyConnected(
                "this company already holds this link; repair it rather than connect again"
            )
        for chosen in mapped:
            insert_account(
                write.connection,
                entity_id=entity_id,
                connection_id=connection_id,
                mapped=chosen,
                mapped_by=principal.id,
            )
        write.start_work_schedule(kind=FEED_SYNC, reference=connection_id)
        write.enqueue_work(
            kind=FEED_SYNC, reference=connection_id, cause="request", cause_ref=connection_id
        )
        write.record_audit(
            request_id=request_id,
            actor=principal.audit_actor,
            action="connect_feed",
            subject_type="feed_connection",
            subject_id=connection_id,
            detail={"provider": provider_name, "accounts": len(mapped)},
        )
    return connection_id


def feed_user_reference(principal_id: str) -> str:
    """The provider's name for the person linking: opaque, stable, and not their identity.

    Plaid asks that `client_user_id` carry no personal information, and an issuer's subject
    can be an email address, so it is a digest of the subject rather than the subject.
    """
    return hashlib.sha256(f"cfokit-feed-user:{principal_id}".encode()).hexdigest()


def begin_link(
    database: Database, *, entity_id: str, principal: Principal, provider: Provider
) -> LinkStarted:
    """A link token for the connect page, for a person who may connect this company's bank.

    Checked first, in a transaction that writes nothing, so a token is never created for
    someone who could not use it (ADR-0062 § 3). The provider is called after it commits, as
    no transaction is ever open across a provider call. Records nothing: a token that is never
    used changes nothing, and expires.
    """
    with database.entity_write(entity_id) as write:
        authorize_own_act(write, principal)
        authorize(write, Capability.RECORD, principal)
    return provider.begin_link(user_reference=feed_user_reference(principal.id), webhook=None)


def finish_link(
    database: Database,
    *,
    entity_id: str,
    principal: Principal,
    request_id: str,
    provider_name: str,
    provider: Provider,
    seal: Seal,
    public_token: str,
    institution_name: str | None,
    accounts: Sequence[LinkedAccount],
) -> str:
    """Exchange what the linking screen returned and connect it, refusing a duplicate first.

    Everything that can be refused without the provider is refused before the exchange — the
    person's right to connect, the ledger accounts chosen, and a link this company already
    holds — because an exchanged link is billed until it is removed. If connecting still fails
    after the exchange, the new link is removed at the provider at once, so a refusal leaves
    nothing billing.
    """
    if not accounts:
        raise FeedAccountUnknown("choose at least one account to connect")
    if len({account.provider_account_id for account in accounts}) != len(accounts):
        raise FeedAccountUnknown("a provider account is mapped once")
    with database.entity_write(entity_id) as write:
        authorize_own_act(write, principal)
        authorize(write, Capability.RECORD, principal)
        for account in accounts:
            if write.account(account.account_id) is None:
                raise AccountNotFound(f"no account {account.account_id} in this entity")
        masks = [account.mask for account in accounts if account.mask]
        if institution_name and holding_link(
            write.connection, institution_name=institution_name, masks=masks
        ):
            raise FeedAlreadyConnected(
                "this company already reaches this account; repair it rather than connect again"
            )

    completed = provider.complete_link(public_token)
    try:
        return connect(
            database,
            entity_id=entity_id,
            principal=principal,
            request_id=request_id,
            provider_name=provider_name,
            completed=completed,
            mappings=[
                AccountMapping(account.provider_account_id, account.account_id)
                for account in accounts
            ],
            seal=seal,
        )
    except LedgerError:
        try:
            provider.remove(completed.access_token)
        except FeedProviderFailed as exc:
            # The refusal still reaches the person; this says a link may be left billing.
            _log.warning(
                "a refused link could not be removed at the provider",
                extra={"fields": {"entity_id": entity_id, "provider_code": exc.provider_code}},
            )
        raise


def synchronize(
    database: Database,
    *,
    entity_id: str,
    connection_id: str,
    run_id: str,
    window: tuple[datetime | None, datetime | None],
    provider_name: str,
    provider: Provider,
    seal: Seal,
) -> Synced:
    """Read every change since the connection's cursor, then store them and advance (§ 4).

    Three steps, and only the last writes. The token and cursor are read under the lock; the
    provider is called with no transaction open, because holding an entity's lock across a
    bank's paging is what ADR-0011 rules out; then one transaction stores the sync and every
    change. A provider that fails at any page raises before that transaction, so the cursor
    and the stored changes are as they were.
    """
    with database.entity_write(entity_id) as write:
        stored = _connection(write, connection_id)
        authorize(write, Capability.RECORD, _acting(stored.connected_by))
        if stored.provider != provider_name:
            # A replay's token reaches no real bank, and a real one no replay.
            raise FeedProviderFailed(
                "this connection was made with a provider this deployment does not run"
            )
        sealed = sealed_token(write.connection, connection_id)
        _, cursor = current_cursor(write.connection, connection_id)
    if sealed is None:
        raise FeedTokenUnreadable("this connection holds no credential")

    token = seal.open(sealed, entity_id=entity_id, connection_id=connection_id)
    synchronized = provider.synchronize(token, cursor)

    changes = synchronized.changes
    counts = Synced(
        sync_id=None,
        added=sum(1 for c in changes if c.kind.value == "added"),
        modified=sum(1 for c in changes if c.kind.value == "modified"),
        removed=sum(1 for c in changes if c.kind.value == "removed"),
        pending=sum(1 for c in changes if c.transaction is not None and c.transaction.pending),
    )
    with database.entity_write(entity_id) as write:
        stored = _connection(write, connection_id)
        # Again, in the transaction that writes: a grant revoked while the bank was paging is
        # revoked before anything it sent is stored.
        authorize(write, Capability.RECORD, _acting(stored.connected_by))
        _, now_at = current_cursor(write.connection, connection_id)
        if now_at != cursor:
            # Another run moved the cursor on while this one read: a run whose lease lapsed
            # and was taken again. What it stored came from the same cursor, so it stands.
            return counts
        sync_id = insert_sync(
            write.connection,
            entity_id=entity_id,
            connection_id=connection_id,
            run_id=run_id,
            window=window,
            synchronized=synchronized,
        )
        # The books are untouched: a person's answer is a correcting entry or nothing
        # (ADR-0007). Asked of whoever could post that entry, in the transaction that stores
        # the change, so the change is never stored without the question.
        changed = changed_lines(write.connection, sync_id)
        for line in changed:
            notify_holders(
                write,
                Capability.POST,
                notification_class=FEED_LINE_CHANGED,
                subject_ref=line_reference(connection_id, line.transaction_id),
                link=f"/app/companies/{entity_id}",
            )
        write.record_audit(
            request_id=run_id,
            actor=_acting(stored.connected_by).audit_actor,
            action="synchronize_feed",
            subject_type="feed_sync",
            subject_id=sync_id,
            detail={
                "connection_id": connection_id,
                "added": counts.added,
                "modified": counts.modified,
                "removed": counts.removed,
                "pending": counts.pending,
                "questions": len(changed),
                "pages": synchronized.pages,
                "restarts": synchronized.restarts,
            },
        )
    return Synced(
        sync_id=sync_id,
        added=counts.added,
        modified=counts.modified,
        removed=counts.removed,
        pending=counts.pending,
    )


def handoffs_owed(database: Database, *, entity_id: str, connection_id: str) -> list[Owed]:
    """Every sync of this connection whose lines have not reached assignment, oldest first.

    A run cut off after its sync and before its hand-off owes that sync's lines; the next run
    finds them here. Assignment replays a line it has already decided, so handing one off
    twice codes nothing twice (ADR-0062 § 5).
    """
    with database.entity_write(entity_id) as write:
        stored = _connection(write, connection_id)
        principal = _acting(stored.connected_by)
        authorize(write, Capability.READ, principal)
        return [
            Owed(
                sync_id=sync_id,
                principal=principal,
                lines=tuple(
                    FeedLine(
                        source_ref=line_reference(connection_id, line.transaction_id),
                        account_id=line.account_id,
                        transaction_date=line.transaction_date,
                        amount=line.amount,
                        commodity=line.commodity,
                        payee=line.payee,
                        description=line.description,
                    )
                    for line in lines_of(write.connection, sync_id)
                ),
            )
            for sync_id in syncs_owed(write.connection, connection_id)
        ]


def record_handoff(
    database: Database,
    *,
    entity_id: str,
    owed: Owed,
    run_id: str,
    booked: int,
    unresolved: int,
) -> None:
    """Record that a sync's lines reached assignment, and what became of them."""
    with database.entity_write(entity_id) as write:
        authorize(write, Capability.RECORD, owed.principal)
        if insert_handoff(
            write.connection,
            entity_id=entity_id,
            sync_id=owed.sync_id,
            run_id=run_id,
            lines=len(owed.lines),
            booked=booked,
            unresolved=unresolved,
        ):
            write.record_audit(
                request_id=run_id,
                actor=owed.principal.audit_actor,
                action="hand_off_feed_lines",
                subject_type="feed_sync",
                subject_id=owed.sync_id,
                detail={"lines": len(owed.lines), "booked": booked, "unresolved": unresolved},
            )


def _connection(write: EntityWrite, connection_id: str) -> StoredConnection:
    try:
        uuid.UUID(connection_id)
    except ValueError:
        raise FeedConnectionNotFound(f"no feed connection {connection_id}") from None
    stored = connection(write.connection, connection_id)
    if stored is None:
        raise FeedConnectionNotFound(f"no feed connection {connection_id}")
    return stored


def _acting(connected_by: str) -> Principal:
    """The person a connection's syncs run as.

    Not from a request: from the stored record of their own act of connecting (§ 3), which is
    the credential here, as a token is for a request (ADR-0033). Their grants are what
    `authorize` reads, at every run.
    """
    return Principal(id=connected_by, actor_class=ActorClass.PERSON)
