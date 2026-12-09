"""``python -m cfokit.server work`` — run unattended work (ADR-0061 § 3).

The pass is the ledger's (`cfokit.ledger.service.work`); which kinds of work exist is this
package's to say, because only the composition point knows the module list. A module declares
its kinds; they are listed here.

**Two ways to run it, one code path.** `--once` runs a single pass and exits, which is how a
platform that starts a job on a tick and on request runs it — a Cloud Run job, on GCP. Without
it, passes run back to back, a few seconds apart, until the process is told to stop, which is
how a deployment with no tick runs it: the local stack, or one always-running worker.
"""

from __future__ import annotations

import logging
import signal
import threading
from datetime import timedelta
from types import FrameType

from cfokit.activity.config import FeedSettings
from cfokit.activity.feed import Provider
from cfokit.activity.feed_service import (
    FEED_SYNC,
    FeedLine,
    handoffs_owed,
    record_handoff,
    synchronize,
)
from cfokit.activity.seal import Seal
from cfokit.assignment.candidate import Candidate, SourceKind
from cfokit.assignment.service import apply_rules
from cfokit.ledger.config import Settings
from cfokit.ledger.repository.unit_of_work import Database
from cfokit.ledger.service.work import Flow, Handler, Kind, PassReport, Run, run_pass

__all__ = ["feed_sync_handler", "kinds", "work"]

logger = logging.getLogger("cfokit.server")

# Between passes when looping. Short, because a local deployment has no wake: a run a person is
# waiting on is claimed by the next pass, so this is how long they wait at most.
IDLE_SECONDS = 5


# A connection with no successful sync for this long is synced anyway (ADR-0061 § 2). The
# provider's webhook says sooner when there is something new; this is what catches a webhook
# that never came.
FEED_SYNC_INTERVAL = timedelta(hours=6)

# Plaid's default Production limit on /transactions/sync is 2,500 a minute per client, and 500 a
# minute for a request with an empty cursor, which every first sync is
# (https://plaid.com/docs/errors/rate-limit-exceeded/). A run is at least one request and a
# first one may be several pages, so runs are held to the lower figure.
FEED_SYNC_PER_MINUTE = 500


def kinds(settings: Settings, feed: FeedSettings | None = None) -> dict[str, Kind]:
    """Every kind of unattended work this deployment runs, by name.

    Built from what each module declares. A pass with none still sweeps runs whose worker
    stopped, so a deployment that has run work keeps its record of it straight. A deployment
    with no feed provider runs no feed work (ADR-0062 § 2).
    """
    del settings
    registered: dict[str, Kind] = {}
    if feed is not None and feed.enabled:
        registered[FEED_SYNC] = Kind(
            name=FEED_SYNC,
            handler=feed_sync_handler(
                provider_name=feed.provider,
                provider=feed.build_provider(),
                seal=feed.build_seal(),
            ),
            flow=Flow.INGESTION,
            max_attempts=5,
            failure_link=lambda entity_id, reference: f"/app/companies/{entity_id}",
            per_minute=FEED_SYNC_PER_MINUTE,
            interval=FEED_SYNC_INTERVAL,
        )
    return registered


def feed_sync_handler(*, provider_name: str, provider: Provider, seal: Seal) -> Handler:
    """A connection's sync, then its lines to assignment (ADR-0062 § 4, § 5).

    Composed here because activity and assignment never import each other (ADR-0022): activity
    stores what the bank said and says which changes are lines; assignment matches each, then
    codes it by rule. A line a rule resolves posts, because a feed line is one no caller can
    forge (ADR-0047, ADR-0062 § 1).

    **Every sync still owed is handed off, not only this run's**, so a run cut off between its
    sync and its hand-off is finished by the next. Assignment reports a line it has decided as
    it was decided, so handing one off twice codes nothing twice.
    """

    def handle(database: Database, run: Run) -> None:
        synchronize(
            database,
            entity_id=run.entity_id,
            connection_id=run.reference,
            run_id=run.id,
            window=(run.window_start, run.window_end),
            provider_name=provider_name,
            provider=provider,
            seal=seal,
        )
        for owed in handoffs_owed(
            database, entity_id=run.entity_id, connection_id=run.reference
        ):
            applied = apply_rules(
                database,
                entity_id=run.entity_id,
                principal=owed.principal,
                request_id=run.id,
                candidates=[_candidate(line) for line in owed.lines],
            )
            record_handoff(
                database,
                entity_id=run.entity_id,
                owed=owed,
                run_id=run.id,
                booked=len(applied.booked),
                unresolved=len(applied.unresolved),
            )

    return handle


def _candidate(line: FeedLine) -> Candidate:
    return Candidate(
        payee=line.payee,
        amount=line.amount,
        commodity=line.commodity,
        source_account_id=line.account_id,
        transaction_date=line.transaction_date,
        source_kind=SourceKind.FEED,
        source_ref=line.source_ref,
        description=line.description,
    )


def work(settings: Settings, *, once: bool, feed: FeedSettings | None = None) -> int:
    """Run one pass, or passes until stopped. Returns the process's exit status."""
    stop = threading.Event()

    def _stop(signum: int, frame: FrameType | None) -> None:
        del signum, frame
        # Claim nothing more; finish what is held (§ 3). A run cut off by the platform anyway
        # is due again when its lease lapses.
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    database = Database(settings.database_url)
    registered = kinds(settings, feed)
    while True:
        if once:
            # A job's pass that fails exits non-zero, so the platform records the failure; what
            # it did not finish is due again for the next.
            _log(run_pass(database, registered, stop=stop))
            return 0
        try:
            _log(run_pass(database, registered, stop=stop))
        except Exception:
            # Looping, a pass that fails — the database away for a moment — is followed by the
            # next, rather than ending the worker and relying on the target to restart it.
            logger.exception("pass failed")
        if stop.wait(IDLE_SECONDS):
            return 0


def _log(report: PassReport) -> None:
    logger.info(
        "pass complete",
        extra={
            "fields": {
                "enqueued": report.enqueued,
                "succeeded": report.succeeded,
                "retrying": report.retrying,
                "failed": report.failed,
                "interrupted": report.interrupted,
                "by_kind": report.by_kind,
            }
        },
    )
