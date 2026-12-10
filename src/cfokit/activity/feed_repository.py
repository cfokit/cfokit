"""SQL for bank feeds. Hand-written, like the ledger's (ADR-0028).

Every function takes a connection already scoped and locked to one entity by the ledger's unit
of work, so row-level security is what keeps one company's feed out of another's.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import psycopg

from cfokit.activity.feed import Change, Synchronized

__all__ = [
    "ChangedLine",
    "MappedAccount",
    "OwedLine",
    "StoredConnection",
    "changed_lines",
    "connection",
    "current_cursor",
    "holding_link",
    "insert_account",
    "insert_connection",
    "insert_handoff",
    "insert_sync",
    "lines_of",
    "mapped_accounts",
    "sealed_token",
    "syncs_owed",
]


@dataclass(frozen=True, slots=True)
class StoredConnection:
    id: str
    provider: str
    item_id: str
    institution_name: str | None
    connected_by: str


@dataclass(frozen=True, slots=True)
class MappedAccount:
    provider_account_id: str
    account_id: str
    name: str
    mask: str | None


@dataclass(frozen=True, slots=True)
class OwedLine:
    """A stored change that becomes a line: added, posted, on a mapped account."""

    position: int
    transaction_id: str
    account_id: str
    transaction_date: date
    amount: Decimal
    commodity: str
    payee: str
    description: str | None


def insert_connection(
    conn: psycopg.Connection[Any],
    *,
    connection_id: str,
    entity_id: str,
    provider: str,
    item_id: str,
    institution_name: str | None,
    connected_by: str,
    sealed: bytes,
) -> bool:
    """Write the connection and its sealed token. False if the entity holds this link."""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO feed_connection"
            " (id, entity_id, provider, item_id, institution_name, connected_by)"
            " VALUES (%s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (entity_id, provider, item_id) DO NOTHING RETURNING id",
            (connection_id, entity_id, provider, item_id, institution_name, connected_by),
        )
        if cur.fetchone() is None:
            return False
        cur.execute(
            "INSERT INTO feed_token (connection_id, entity_id, sealed) VALUES (%s, %s, %s)",
            (connection_id, entity_id, sealed),
        )
    return True


def holding_link(
    conn: psycopg.Connection[Any], *, institution_name: str, masks: Sequence[str]
) -> str | None:
    """The connection that already reaches one of these accounts at this institution, if any.

    How a duplicate is told before the exchange (ADR-0062 § 3): the provider's own id for a
    link exists only after it, and exchanging a second link is what the provider bills twice.
    An account is known by its institution and the last digits the provider shows of it, which
    is all the linking screen hands back before the exchange.
    """
    if not masks:
        return None
    with conn.cursor() as cur:
        cur.execute(
            "SELECT c.id FROM feed_connection c"
            " JOIN feed_account a ON a.connection_id = c.id"
            " WHERE c.institution_name = %s AND a.mask = ANY(%s)"
            " ORDER BY c.connected_at LIMIT 1",
            (institution_name, list(masks)),
        )
        row = cur.fetchone()
    return None if row is None else str(row[0])


def insert_account(
    conn: psycopg.Connection[Any],
    *,
    entity_id: str,
    connection_id: str,
    mapped: MappedAccount,
    mapped_by: str,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO feed_account"
            " (entity_id, connection_id, provider_account_id, account_id, name, mask,"
            "  mapped_by)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                entity_id,
                connection_id,
                mapped.provider_account_id,
                mapped.account_id,
                mapped.name,
                mapped.mask,
                mapped_by,
            ),
        )


def connection(conn: psycopg.Connection[Any], connection_id: str) -> StoredConnection | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, provider, item_id, institution_name, connected_by"
            " FROM feed_connection WHERE id = %s",
            (connection_id,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return StoredConnection(
        id=str(row[0]),
        provider=str(row[1]),
        item_id=str(row[2]),
        institution_name=row[3],
        connected_by=str(row[4]),
    )


def sealed_token(conn: psycopg.Connection[Any], connection_id: str) -> bytes | None:
    with conn.cursor() as cur:
        cur.execute("SELECT sealed FROM feed_token WHERE connection_id = %s", (connection_id,))
        row = cur.fetchone()
    return bytes(row[0]) if row else None


def mapped_accounts(
    conn: psycopg.Connection[Any], connection_id: str
) -> dict[str, MappedAccount]:
    """The connection's mappings, by the provider's account id."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT provider_account_id, account_id, name, mask FROM feed_account"
            " WHERE connection_id = %s",
            (connection_id,),
        )
        rows = cur.fetchall()
    return {
        str(r[0]): MappedAccount(
            provider_account_id=str(r[0]), account_id=str(r[1]), name=str(r[2]), mask=r[3]
        )
        for r in rows
    }


def current_cursor(
    conn: psycopg.Connection[Any], connection_id: str
) -> tuple[bool, str | None]:
    """(whether the connection has synced at all, the cursor its last sync ended on)."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT cursor_after FROM feed_sync WHERE connection_id = %s"
            " ORDER BY sequence DESC LIMIT 1",
            (connection_id,),
        )
        row = cur.fetchone()
    return (False, None) if row is None else (True, row[0])


def insert_sync(
    conn: psycopg.Connection[Any],
    *,
    entity_id: str,
    connection_id: str,
    run_id: str,
    window: tuple[datetime | None, datetime | None],
    synchronized: Synchronized,
) -> str:
    """Write one sync and every change it received, in the order received."""
    changes = synchronized.changes
    pending = sum(1 for c in changes if c.transaction is not None and c.transaction.pending)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO feed_sync"
            " (entity_id, connection_id, run_id, window_start, window_end, cursor_before,"
            "  cursor_after, added, modified, removed, pending, update_status, pages, restarts)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (
                entity_id,
                connection_id,
                run_id,
                window[0],
                window[1],
                synchronized.cursor_before,
                synchronized.cursor_after,
                _count(changes, "added"),
                _count(changes, "modified"),
                _count(changes, "removed"),
                pending,
                synchronized.update_status,
                synchronized.pages,
                synchronized.restarts,
            ),
        )
        row = cur.fetchone()
        assert row is not None  # noqa: S101 - RETURNING on a successful insert always yields
        sync_id = str(row[0])
        cur.executemany(
            "INSERT INTO feed_change"
            " (entity_id, connection_id, sync_id, position, kind, transaction_id,"
            "  provider_account_id, pending, pending_transaction_id, transaction_date, amount,"
            "  commodity, payee, description, received)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                _change_row(entity_id, connection_id, sync_id, position, change)
                for position, change in enumerate(changes, start=1)
            ],
        )
    return sync_id


def _count(changes: Sequence[Change], kind: str) -> int:
    return sum(1 for c in changes if c.kind.value == kind)


def _change_row(
    entity_id: str, connection_id: str, sync_id: str, position: int, change: Change
) -> tuple[Any, ...]:
    t = change.transaction
    return (
        entity_id,
        connection_id,
        sync_id,
        position,
        change.kind.value,
        change.transaction_id,
        change.account_id,
        None if t is None else t.pending,
        None if t is None else t.pending_transaction_id,
        None if t is None else t.on,
        None if t is None else t.amount,
        None if t is None else t.currency,
        None if t is None else t.payee,
        None if t is None else t.description,
        change.received,
    )


def syncs_owed(conn: psycopg.Connection[Any], connection_id: str) -> list[str]:
    """Syncs of this connection not yet handed to assignment, oldest first."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT s.id FROM feed_sync s"
            " LEFT JOIN feed_handoff h ON h.sync_id = s.id"
            " WHERE s.connection_id = %s AND h.sync_id IS NULL"
            " ORDER BY s.sequence",
            (connection_id,),
        )
        return [str(r[0]) for r in cur.fetchall()]


def lines_of(conn: psycopg.Connection[Any], sync_id: str) -> list[OwedLine]:
    """A sync's lines: every added, posted change on an account a person mapped.

    The mapping is read now, not when the change arrived, so an account re-pointed before its
    lines were handed off sends them where the person last said (ADR-0062 § 3).
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT c.position, c.transaction_id, a.account_id, c.transaction_date, c.amount,"
            "       c.commodity, c.payee, c.description"
            " FROM feed_change c"
            " JOIN feed_account a ON a.connection_id = c.connection_id"
            "                    AND a.provider_account_id = c.provider_account_id"
            " WHERE c.sync_id = %s AND c.kind = 'added' AND c.pending = false"
            " ORDER BY c.position",
            (sync_id,),
        )
        rows = cur.fetchall()
    return [
        OwedLine(
            position=int(r[0]),
            transaction_id=str(r[1]),
            account_id=str(r[2]),
            transaction_date=r[3],
            amount=Decimal(r[4]),
            commodity=str(r[5]),
            payee=str(r[6]),
            description=r[7],
        )
        for r in rows
    ]


@dataclass(frozen=True, slots=True)
class ChangedLine:
    """A change in one sync to a transaction that had already become a line."""

    change_id: str
    kind: str
    transaction_id: str


def changed_lines(conn: psycopg.Connection[Any], sync_id: str) -> list[ChangedLine]:
    """This sync's modifications and removals of transactions that were lines (ADR-0062 § 5).

    A transaction was a line when an added, posted version of it arrived on a mapped account,
    in an earlier sync or earlier in this one. A pending transaction, or one on an account
    nobody mapped, was never a line, so its change asks nothing; that is the pending one
    removed when it posts. A modification asks only when it changes something the line
    carried into the books (the date, the amount, the currency, the account, the payee or the
    description) against the version stored just before it.
    """
    with conn.cursor() as cur:
        cur.execute(
            "WITH ordered AS ("
            "  SELECT c.*, s.sequence"
            "  FROM feed_change c JOIN feed_sync s ON s.id = c.sync_id"
            "  WHERE c.connection_id ="
            "    (SELECT connection_id FROM feed_sync WHERE id = %(sync)s)"
            ")"
            " SELECT c.id, c.kind, c.transaction_id"
            " FROM ordered c"
            " WHERE c.sync_id = %(sync)s AND c.kind IN ('modified', 'removed')"
            "   AND EXISTS ("
            "     SELECT 1 FROM ordered a"
            "     JOIN feed_account m ON m.connection_id = a.connection_id"
            "                        AND m.provider_account_id = a.provider_account_id"
            "     WHERE a.transaction_id = c.transaction_id"
            "       AND a.kind = 'added' AND a.pending = false"
            "       AND (a.sequence, a.position) < (c.sequence, c.position))"
            "   AND (c.kind = 'removed' OR EXISTS ("
            "     SELECT 1 FROM ("
            "       SELECT p.* FROM ordered p"
            "       WHERE p.transaction_id = c.transaction_id AND p.kind <> 'removed'"
            "         AND (p.sequence, p.position) < (c.sequence, c.position)"
            "       ORDER BY p.sequence DESC, p.position DESC LIMIT 1"
            "     ) prior"
            "     WHERE (prior.transaction_date, prior.amount, prior.commodity,"
            "            prior.provider_account_id, prior.payee, prior.description)"
            "       IS DISTINCT FROM (c.transaction_date, c.amount, c.commodity,"
            "            c.provider_account_id, c.payee, c.description)))"
            " ORDER BY c.position",
            {"sync": sync_id},
        )
        return [
            ChangedLine(change_id=str(r[0]), kind=str(r[1]), transaction_id=str(r[2]))
            for r in cur.fetchall()
        ]


def insert_handoff(
    conn: psycopg.Connection[Any],
    *,
    entity_id: str,
    sync_id: str,
    run_id: str,
    lines: int,
    booked: int,
    unresolved: int,
) -> bool:
    """Record a sync's lines handed off. False if another run recorded it first."""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO feed_handoff (sync_id, entity_id, run_id, lines, booked, unresolved)"
            " VALUES (%s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (sync_id) DO NOTHING RETURNING sync_id",
            (sync_id, entity_id, run_id, lines, booked, unresolved),
        )
        return cur.fetchone() is not None
