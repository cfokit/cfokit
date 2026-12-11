"""A bank feed synchronized against real books, through the replay provider (ADR-0062).

ADR-0036 layer 3. Each expected value is one of ADR-0062's stated confirmations or a line of
the replay's script, which cites the Plaid reference page it plays (`activity/replay.py`): a
failure mid-loop leaves the cursor and the stored changes as they were; a pending transaction
never becomes a line; pending-then-posted produces one line; a sync replayed codes nothing new;
a modification or removal of a coded line changes no posting. And from ADR-0061: a run cut off
between its sync and its hand-off is finished by the next.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest

from cfokit.activity.errors import (
    FeedAccountUnknown,
    FeedAlreadyConnected,
    FeedProviderFailed,
    FeedTokenUnreadable,
)
from cfokit.activity.feed_repository import changed_lines
from cfokit.activity.feed_service import (
    FEED_SYNC,
    AccountMapping,
    connect,
    handoffs_owed,
    synchronize,
)
from cfokit.activity.replay import PUBLIC_TOKEN, ReplayTransport, replay_provider
from cfokit.activity.seal import LocalSeal
from cfokit.assignment import Field, Operator, Predicate
from cfokit.assignment.service import approve
from cfokit.ledger.errors import NotAPerson, NotAuthorized
from cfokit.ledger.repository.unit_of_work import Database
from cfokit.ledger.service.administration import create_account, grant_role, revoke_grant
from cfokit.ledger.service.principal import ActorClass, Principal
from cfokit.ledger.service.work import Run
from cfokit.server.work import feed_sync_handler

pytestmark = pytest.mark.integration

OWNER = Principal(id="user:geoff", actor_class=ActorClass.PERSON)
SEAL = LocalSeal(b"\x07" * 32)
CHECKING = "acct-replay-checking"
CARD = "acct-replay-card"
POSTED_AMOUNTS = (
    "SELECT p.amount FROM posting p JOIN ledger_transaction t ON t.id = p.transaction_id"
    " WHERE t.entity_id = %(entity)s AND t.status = 'posted' ORDER BY p.amount"
)


@pytest.fixture
def chart(database: Database, owned_books: tuple[str, str, str]) -> dict[str, str]:
    entity_id, cash, _ = owned_books
    accounts = {"Bank": cash}
    for name, code, kind in (
        ("Card", "2100", "liability"),
        ("Meals", "6100", "expense"),
    ):
        accounts[name] = create_account(
            database,
            entity_id=entity_id,
            principal=OWNER,
            request_id="feed-test",
            code=code,
            name=name,
            account_type=kind,
        )
    return accounts


@pytest.fixture
def entity(owned_books: tuple[str, str, str]) -> str:
    return owned_books[0]


class Feed:
    """One connection to the replay bank, and the runs that sync it."""

    def __init__(
        self,
        database: Database,
        owner_conn: psycopg.Connection[Any],
        entity: str,
        chart: dict[str, str],
    ) -> None:
        self.database = database
        self.owner_conn = owner_conn
        self.entity = entity
        self.transport = ReplayTransport()
        self.provider = replay_provider(self.transport)
        self.connection_id = connect(
            database,
            entity_id=entity,
            principal=OWNER,
            request_id="feed-test",
            provider_name="replay",
            completed=self.provider.complete_link(PUBLIC_TOKEN),
            mappings=[
                AccountMapping(CHECKING, chart["Bank"]),
                AccountMapping(CARD, chart["Card"]),
            ],
            seal=SEAL,
        )
        self.handler = feed_sync_handler(
            provider_name="replay", provider=self.provider, seal=SEAL
        )

    def run(self) -> Run:
        """A run of this connection's sync, as the queue would hand one to the handler."""
        with self.database.entity_write(self.entity) as write:
            run_id = write.enqueue_work(
                kind=FEED_SYNC,
                reference=self.connection_id,
                cause="request",
                cause_ref=uuid.uuid4().hex,
            )
        return Run(
            id=run_id,
            entity_id=self.entity,
            kind=FEED_SYNC,
            reference=self.connection_id,
            window_start=None,
            window_end=datetime.now(UTC),
            attempt=1,
        )

    def sync(self) -> None:
        self.handler(self.database, self.run())

    def rows(self, sql: str) -> list[tuple[Any, ...]]:
        with self.owner_conn.cursor() as cur:
            cur.execute(sql, {"connection": self.connection_id, "entity": self.entity})
            return cur.fetchall()

    def syncs(self) -> list[tuple[Any, ...]]:
        """(cursor before, cursor after, added, modified, removed, pending), in order."""
        return self.rows(
            "SELECT cursor_before, cursor_after, added, modified, removed, pending"
            " FROM feed_sync WHERE connection_id = %(connection)s ORDER BY sequence"
        )

    def decided(self) -> list[str]:
        """Every line reference assignment has decided for this connection, sorted."""
        return [
            r[0]
            for r in self.rows(
                "SELECT DISTINCT candidate_source_ref FROM assignment_decision"
                " WHERE entity_id = %(entity)s ORDER BY 1"
            )
        ]

    def posted(self) -> int:
        count = self.rows(
            "SELECT count(*) FROM ledger_transaction"
            " WHERE entity_id = %(entity)s AND status = 'posted'"
        )[0][0]
        return int(count)

    def questions(self) -> list[tuple[str, str]]:
        """Each open question about a changed line, as (recipient, line reference), sorted."""
        return [
            (str(r[0]), str(r[1]))
            for r in self.rows(
                "SELECT recipient, subject_ref FROM notification"
                " WHERE entity_id = %(entity)s AND notification_class = 'feed_line_changed'"
                " ORDER BY subject_ref, recipient"
            )
        ]

    def ref(self, transaction_id: str) -> str:
        return f"feed:{self.connection_id}:{transaction_id}"


@pytest.fixture
def feed(
    database: Database, owner_conn: psycopg.Connection[Any], entity: str, chart: dict[str, str]
) -> Feed:
    return Feed(database, owner_conn, entity, chart)


# --- Connecting -----------------------------------------------------------------------------


def test_connecting_enqueues_the_first_sync_and_starts_its_backstop(feed: Feed) -> None:
    waiting = feed.rows(
        "SELECT count(*) FROM work_run WHERE kind = 'feed_sync'"
        " AND reference = %(connection)s AND state = 'waiting'"
    )
    timers = feed.rows(
        "SELECT count(*) FROM work_schedule WHERE kind = 'feed_sync'"
        " AND reference = %(connection)s"
    )
    assert waiting == [(1,)]
    assert timers == [(1,)]


def test_the_token_is_stored_sealed_to_its_connection(feed: Feed) -> None:
    """ADR-0062 § 6: no row holds the token as written, and the sealed one opens only here."""
    (sealed,) = feed.rows("SELECT sealed FROM feed_token WHERE connection_id = %(connection)s")[
        0
    ]
    assert b"access-replay" not in bytes(sealed)
    opened = SEAL.open(bytes(sealed), entity_id=feed.entity, connection_id=feed.connection_id)
    assert opened.reveal() == "access-replay-0001"


def test_the_same_link_twice_is_refused(feed: Feed, chart: dict[str, str]) -> None:
    """ADR-0062 § 3: a second connection would sync every transaction twice."""
    with pytest.raises(FeedAlreadyConnected):
        connect(
            feed.database,
            entity_id=feed.entity,
            principal=OWNER,
            request_id="feed-test",
            provider_name="replay",
            completed=feed.provider.complete_link(PUBLIC_TOKEN),
            mappings=[AccountMapping(CHECKING, chart["Bank"])],
            seal=SEAL,
        )


def test_a_mapping_to_an_account_the_link_does_not_reach_is_refused(
    database: Database, entity: str, chart: dict[str, str]
) -> None:
    provider = replay_provider()
    with pytest.raises(FeedAccountUnknown):
        connect(
            database,
            entity_id=entity,
            principal=OWNER,
            request_id="feed-test",
            provider_name="replay",
            completed=provider.complete_link(PUBLIC_TOKEN),
            mappings=[AccountMapping("acct-not-reached", chart["Bank"])],
            seal=SEAL,
        )


def test_connecting_is_a_persons_own_act(
    database: Database, entity: str, chart: dict[str, str]
) -> None:
    """ADR-0062 § 3: a delegated session does not send a person's bank anywhere."""
    agent = Principal(id="client:skill", actor_class=ActorClass.AGENT, acting_for=OWNER.id)
    with pytest.raises(NotAPerson):
        connect(
            database,
            entity_id=entity,
            principal=agent,
            request_id="feed-test",
            provider_name="replay",
            completed=replay_provider().complete_link(PUBLIC_TOKEN),
            mappings=[AccountMapping(CHECKING, chart["Bank"])],
            seal=SEAL,
        )


# --- Synchronizing --------------------------------------------------------------------------


def test_the_first_sync_stores_both_pages_and_books_no_pending(feed: Feed) -> None:
    """The replay's first sync: two pages, five transactions, the flight still pending."""
    feed.sync()

    assert feed.syncs() == [(None, "cursor-replay-2", 5, 0, 0, 1)]
    assert feed.decided() == sorted(
        feed.ref(t)
        for t in ("txn-replay-0001", "txn-replay-0002", "txn-replay-0003", "txn-replay-0004")
    )
    assert feed.rows(
        "SELECT lines, booked, unresolved FROM feed_handoff h"
        " JOIN feed_sync s ON s.id = h.sync_id WHERE s.connection_id = %(connection)s"
    ) == [(4, 0, 4)]


def test_a_line_a_rule_resolves_posts_straight_through(
    feed: Feed, chart: dict[str, str]
) -> None:
    """ADR-0062 § 1 and ADR-0047: a feed line is not drafted, because nobody could forge it."""
    approve(
        feed.database,
        entity_id=feed.entity,
        principal=OWNER,
        label="Coffee to meals",
        precedence=10,
        account_id=chart["Meals"],
        predicates=(Predicate(1, Field.PAYEE, Operator.CONTAINS, "blue bottle"),),
    )
    feed.sync()

    assert feed.posted() == 1


def test_pending_then_posted_is_one_line_and_changes_move_nothing(
    feed: Feed, chart: dict[str, str]
) -> None:
    """The second sync posts the flight under a new id, tips the coffee and withdraws the
    design tool. One new line; the coffee's coded posting is untouched."""
    approve(
        feed.database,
        entity_id=feed.entity,
        principal=OWNER,
        label="Coffee to meals",
        precedence=10,
        account_id=chart["Meals"],
        predicates=(Predicate(1, Field.PAYEE, Operator.CONTAINS, "blue bottle"),),
    )
    feed.sync()
    coffee = feed.rows(POSTED_AMOUNTS)

    feed.sync()

    assert feed.syncs()[1] == ("cursor-replay-2", "cursor-replay-3", 1, 1, 2, 0)
    assert feed.ref("txn-replay-0005") in feed.decided()
    assert feed.ref("txn-replay-0005p") not in feed.decided()
    assert len(feed.decided()) == 5
    assert feed.posted() == 1
    assert feed.rows(POSTED_AMOUNTS) == coffee


def test_a_change_to_a_booked_line_is_a_question_and_moves_nothing(
    feed: Feed, chart: dict[str, str]
) -> None:
    """ADR-0062 § 5: the bank tips the coffee and withdraws the design tool, both lines already
    booked, so each is a question to whoever could post the correction. The pending flight it
    withdraws when the flight posts was never a line, so it asks nothing."""
    approve(
        feed.database,
        entity_id=feed.entity,
        principal=OWNER,
        label="Coffee to meals",
        precedence=10,
        account_id=chart["Meals"],
        predicates=(Predicate(1, Field.PAYEE, Operator.CONTAINS, "blue bottle"),),
    )
    feed.sync()
    coffee = feed.rows(POSTED_AMOUNTS)
    assert feed.questions() == []

    feed.sync()

    assert feed.questions() == [
        (OWNER.id, feed.ref("txn-replay-0001")),
        (OWNER.id, feed.ref("txn-replay-0003")),
    ]
    assert feed.rows(POSTED_AMOUNTS) == coffee


def test_a_modification_that_changes_nothing_booked_asks_nothing(feed: Feed) -> None:
    """ADR-0062 § 5 asks about a change to a coded line. A provider also sends modifications
    to fields CFOKit does not store, which arrive identical in every field the line booked;
    those change nothing and ask nothing. Arranged by hand, because the replay sends neither."""
    feed.sync()
    run = feed.run()
    with feed.owner_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO feed_sync (entity_id, connection_id, run_id, cursor_before,"
            " cursor_after, added, modified, removed, pending, pages, restarts)"
            " VALUES (%s, %s, %s, 'cursor-replay-2', 'cursor-hand', 0, 2, 0, 0, 1, 0)"
            " RETURNING id",
            (feed.entity, feed.connection_id, run.id),
        )
        row = cur.fetchone()
        assert row is not None
        sync_id = str(row[0])
        # The coffee twice over: once exactly as booked, once with its description changed.
        for position, description in ((1, None), (2, "BLUE BOTTLE #12 OAKLAND")):
            cur.execute(
                "INSERT INTO feed_change (entity_id, connection_id, sync_id, position, kind,"
                " transaction_id, provider_account_id, pending, pending_transaction_id,"
                " transaction_date, amount, commodity, payee, description, received)"
                " SELECT entity_id, connection_id, %s, %s, 'modified', transaction_id,"
                " provider_account_id, pending, pending_transaction_id, transaction_date,"
                " amount, commodity, payee, coalesce(%s, description), received"
                " FROM feed_change WHERE connection_id = %s"
                " AND transaction_id = 'txn-replay-0001' AND kind = 'added'",
                (sync_id, position, description, feed.connection_id),
            )

    changed = changed_lines(feed.owner_conn, sync_id)

    assert [(c.kind, c.transaction_id) for c in changed] == [("modified", "txn-replay-0001")]


def test_a_sync_with_nothing_new_is_recorded_and_codes_nothing(feed: Feed) -> None:
    """`BKP-21`: a sync that delivered nothing is a row, told apart from one that never ran."""
    feed.sync()
    feed.sync()
    decided = feed.decided()

    questions = feed.questions()

    feed.sync()

    assert feed.syncs()[2] == ("cursor-replay-3", "cursor-replay-3", 0, 0, 0, 0)
    assert feed.decided() == decided
    assert feed.questions() == questions


def test_a_refusal_mid_sync_leaves_the_cursor_and_the_changes_as_they_were(feed: Feed) -> None:
    feed.sync()
    feed.transport.login_required = True

    with pytest.raises(FeedProviderFailed, match="ITEM_LOGIN_REQUIRED"):
        feed.sync()

    assert len(feed.syncs()) == 1
    assert feed.rows(
        "SELECT count(*) FROM feed_change WHERE connection_id = %(connection)s"
    ) == [(5,)]


def test_a_run_cut_off_after_its_sync_is_handed_off_by_the_next(feed: Feed) -> None:
    """ADR-0061: a handler tolerates running again from the start."""
    run = feed.run()
    synchronize(
        feed.database,
        entity_id=feed.entity,
        connection_id=feed.connection_id,
        run_id=run.id,
        window=(None, None),
        provider_name="replay",
        provider=feed.provider,
        seal=SEAL,
    )
    assert feed.decided() == []
    assert (
        len(
            handoffs_owed(
                feed.database, entity_id=feed.entity, connection_id=feed.connection_id
            )
        )
        == 1
    )

    feed.sync()

    # The next run hands off the owed sync's four lines, as well as the line its own sync adds.
    first = {
        feed.ref(t)
        for t in ("txn-replay-0001", "txn-replay-0002", "txn-replay-0003", "txn-replay-0004")
    }
    assert first <= set(feed.decided())
    assert (
        handoffs_owed(feed.database, entity_id=feed.entity, connection_id=feed.connection_id)
        == []
    )


def test_a_revoked_grant_stops_the_feed_at_its_next_sync(
    database: Database, owner_conn: psycopg.Connection[Any], entity: str, chart: dict[str, str]
) -> None:
    """`IAM-15`: the sync runs on the connecting person's grant, read again at every run."""
    bookkeeper = Principal(id=f"user:{uuid.uuid4().hex[:8]}", actor_class=ActorClass.PERSON)
    grant_id = grant_role(
        database,
        entity_id=entity,
        principal=OWNER,
        request_id="feed-test",
        to_principal=bookkeeper.id,
        role="importer",
    )
    transport = ReplayTransport()
    provider = replay_provider(transport)
    connection_id = connect(
        database,
        entity_id=entity,
        principal=bookkeeper,
        request_id="feed-test",
        provider_name="replay",
        completed=provider.complete_link(PUBLIC_TOKEN),
        mappings=[AccountMapping(CHECKING, chart["Bank"])],
        seal=SEAL,
    )
    revoke_grant(
        database, entity_id=entity, principal=OWNER, request_id="feed-test", grant_id=grant_id
    )
    with database.entity_write(entity) as write:
        run_id = write.enqueue_work(
            kind=FEED_SYNC, reference=connection_id, cause="request", cause_ref="revoked"
        )

    with pytest.raises(NotAuthorized):
        synchronize(
            database,
            entity_id=entity,
            connection_id=connection_id,
            run_id=run_id,
            window=(None, None),
            provider_name="replay",
            provider=provider,
            seal=SEAL,
        )
    assert transport.calls.count("/transactions/sync") == 0


def test_an_unmapped_account_is_stored_and_never_booked(
    database: Database, owner_conn: psycopg.Connection[Any], entity: str, chart: dict[str, str]
) -> None:
    """ADR-0062 § 3: a line names a mapped ledger account; the card was not mapped."""
    provider = replay_provider()
    connection_id = connect(
        database,
        entity_id=entity,
        principal=OWNER,
        request_id="feed-test",
        provider_name="replay",
        completed=provider.complete_link(PUBLIC_TOKEN),
        mappings=[AccountMapping(CHECKING, chart["Bank"])],
        seal=SEAL,
    )
    with database.entity_write(entity) as write:
        run_id = write.enqueue_work(
            kind=FEED_SYNC, reference=connection_id, cause="request", cause_ref="unmapped"
        )
    handler = feed_sync_handler(provider_name="replay", provider=provider, seal=SEAL)
    handler(
        database,
        Run(run_id, entity, FEED_SYNC, connection_id, None, None, 1),
    )

    with owner_conn.cursor() as cur:
        cur.execute(
            "SELECT lines FROM feed_handoff h JOIN feed_sync s ON s.id = h.sync_id"
            " WHERE s.connection_id = %s",
            (connection_id,),
        )
        # Coffee, payroll and the utility are on checking; the design tool is the card's.
        assert cur.fetchall() == [(3,)]

    # The bank then withdraws the design tool. It was never a line, so it asks nothing; the
    # coffee it tips was one.
    handler(database, Run(run_id, entity, FEED_SYNC, connection_id, None, None, 2))
    with owner_conn.cursor() as cur:
        cur.execute(
            "SELECT subject_ref FROM notification"
            " WHERE entity_id = %s AND notification_class = 'feed_line_changed'",
            (entity,),
        )
        assert cur.fetchall() == [(f"feed:{connection_id}:txn-replay-0001",)]


def test_a_key_that_did_not_seal_the_token_opens_nothing(feed: Feed) -> None:
    other = LocalSeal(b"\x08" * 32)
    handler = feed_sync_handler(provider_name="replay", provider=feed.provider, seal=other)
    with pytest.raises(FeedTokenUnreadable):
        handler(feed.database, feed.run())
    assert feed.syncs() == []
