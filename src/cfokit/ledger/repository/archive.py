"""Every row this entity holds, for the complete export (`EXP-02`).

> "Everything the entity holds — the interchange content, plus supporting documents,
> attachments, raw ingested payloads, rule definitions and the attribution linking them to
> postings, approvals, the record of what an agent did and on what basis, and the audit trail."

**Rows as they are stored, not as a report renders them.** `EXP-04` requires a complete export
to reproduce the books in another deployment, and a figure that has been through a presentation
step cannot do that. Nothing here rounds, groups, or derives (ADR-0025).

**One literal SELECT per table.** No query builder and no table loop composing identifiers:
what this reads out of a customer's books is the kind of thing that has to be readable as
text, which is the same reason there is no ORM (ADR-0028). The cost is repetition, and it is
the right cost.

**Only what the entity holds.** `role` and `role_privilege` describe the deployment rather than
the entity, and `schema_migration` describes the database. `idempotency_key` is a replay cache
with a lifetime of its own; it is not part of the books, and carrying it would let a restored
entity refuse a write because an unrelated deployment once saw the key.
"""

from __future__ import annotations

from typing import Any

import psycopg

__all__ = ["TABLES", "file_contents", "read", "schema_version"]

# Ordered so a reader can create rows in the order it reads them: a row naming another arrives
# after the one it names. `account` is self-referencing, so it is additionally ordered
# parents-first within itself.
TABLES: tuple[tuple[str, str], ...] = (
    (
        "entity",
        "SELECT id, slug, name, accounting_basis, fiscal_year_end_month,"
        " fiscal_year_end_day, functional_currency, time_zone, created_at,"
        " retained_earnings_account_id, opening_balance_account_id"
        " FROM entity WHERE id = %(entity_id)s",
    ),
    (
        "account",
        "SELECT id, code, name, type, parent_id, created_at FROM account"
        " WHERE entity_id = %(entity_id)s ORDER BY parent_id NULLS FIRST, code",
    ),
    (
        "ledger_transaction",
        "SELECT id, status, transaction_date, recorded_at, posted_at, description,"
        " reverses_id, actor_principal_id, actor_class, acting_for_principal_id,"
        " decision_record_id, derived_from, entry_kind FROM ledger_transaction"
        " WHERE entity_id = %(entity_id)s ORDER BY transaction_date, recorded_at, id",
    ),
    (
        "posting",
        "SELECT p.id, p.transaction_id, p.account_id, p.amount, p.commodity, p.cost_amount,"
        " p.cost_commodity, p.lot_id, p.created_at, p.assigned_by_rule_version_id"
        " FROM posting p"
        " JOIN ledger_transaction t ON t.id = p.transaction_id"
        " WHERE p.entity_id = %(entity_id)s"
        " ORDER BY t.transaction_date, t.recorded_at, p.transaction_id, p.id",
    ),
    (
        # `EXP-02`: "rule definitions and the attribution linking them to postings,
        # approvals". Versions before predicates and decisions, because both name one.
        "assignment_rule_version",
        "SELECT id, rule_id, version, status, label, account_id, precedence,"
        " effective_from, approved_by, approved_at FROM assignment_rule_version"
        " WHERE entity_id = %(entity_id)s ORDER BY effective_from, rule_id, version",
    ),
    (
        "assignment_predicate",
        "SELECT id, rule_version_id, position, field, operator, value_text, value_numeric,"
        " value_uuid FROM assignment_predicate"
        " WHERE entity_id = %(entity_id)s ORDER BY rule_version_id, position",
    ),
    (
        "assignment_decision",
        "SELECT id, transaction_id, decided_at, outcome, winning_rule_version_id,"
        " resolved_by, match_count, rule_set_digest, evaluator_version,"
        " supersedes_decision_id, candidate_payee, candidate_payee_raw,"
        " candidate_description, candidate_amount, candidate_commodity,"
        " candidate_source_account_id, candidate_transaction_date, candidate_source_kind,"
        " candidate_source_ref, counterpart_digest, chosen_by, decided_with_decision_id"
        " FROM assignment_decision WHERE entity_id = %(entity_id)s"
        # The earlier side of a transfer is decided in the same moment as the line that
        # decided it, and names it, so it comes second.
        " ORDER BY decided_at, decided_with_decision_id NULLS FIRST, id",
    ),
    (
        "assignment_decision_match",
        "SELECT id, decision_id, rule_version_id, rank, order_key"
        " FROM assignment_decision_match"
        " WHERE entity_id = %(entity_id)s ORDER BY decision_id, rank",
    ),
    (
        # ADR-0059 § 5: what each decision's search found, which replay rebuilds and compares.
        "assignment_decision_counterpart",
        "SELECT id, decision_id, position, kind, counterpart_id, account_id, amount,"
        " commodity, counterpart_date FROM assignment_decision_counterpart"
        " WHERE entity_id = %(entity_id)s ORDER BY decision_id, position",
    ),
    (
        # `BKP-19`: a transaction derived from a statement names its line, and an export that
        # dropped the statement would leave that name pointing nowhere. After `account`,
        # which a statement names; lines after the statement they belong to.
        "account_statement",
        "SELECT id, account_id, period_start, period_end, opening_balance, closing_balance,"
        " commodity, source_kind, content_digest, recorded_by, recorded_at"
        " FROM account_statement"
        " WHERE entity_id = %(entity_id)s ORDER BY account_id, period_start, id",
    ),
    (
        "account_statement_line",
        "SELECT id, statement_id, line, transaction_date, payee, description, amount"
        " FROM account_statement_line"
        " WHERE entity_id = %(entity_id)s ORDER BY statement_id, line",
    ),
    (
        "obligation",
        "SELECT id, transaction_id, account_id, amount, commodity, created_at FROM obligation"
        " WHERE entity_id = %(entity_id)s ORDER BY created_at, id",
    ),
    (
        "settlement",
        "SELECT id, obligation_id, transaction_id, amount, commodity, created_at"
        " FROM settlement WHERE entity_id = %(entity_id)s ORDER BY created_at, id",
    ),
    (
        "period_close",
        "SELECT id, period_year, period_month, closed_at, closed_by, reopened_at,"
        " reopened_by, reopen_reason FROM period_close"
        " WHERE entity_id = %(entity_id)s ORDER BY period_year, period_month, closed_at",
    ),
    (
        "issued_statement",
        "SELECT id, report, since, as_of, watermark, issued_by, issued_at, issued_to, figures"
        " FROM issued_statement WHERE entity_id = %(entity_id)s ORDER BY issued_at, id",
    ),
    (
        "entity_grant",
        "SELECT id, principal_id, role, granted_by, granted_at, lapses_at, revoked_at,"
        " revoked_by FROM entity_grant WHERE entity_id = %(entity_id)s ORDER BY granted_at, id",
    ),
    (
        "customer",
        "SELECT id, name, email, created_at, archived_at FROM customer"
        " WHERE entity_id = %(entity_id)s ORDER BY created_at, id",
    ),
    (
        "invoice",
        "SELECT id, customer_id, status, number, issue_date, due_date, terms, commodity,"
        " note, created_at, issued_at, transaction_id, canceled_at, cancel_reason"
        " FROM invoice WHERE entity_id = %(entity_id)s ORDER BY created_at, id",
    ),
    (
        "invoice_line",
        "SELECT l.id, l.invoice_id, l.position, l.description, l.account_id, l.quantity,"
        " l.unit_amount, l.created_at FROM invoice_line l"
        " JOIN invoice i ON i.id = l.invoice_id"
        " WHERE l.entity_id = %(entity_id)s ORDER BY i.created_at, l.invoice_id, l.position",
    ),
    (
        # Where the gapless series stands. A restore without it would begin numbering at 1
        # again and collide with every invoice already issued (`AR-05`).
        "invoice_series",
        "SELECT entity_id, next FROM invoice_series WHERE entity_id = %(entity_id)s",
    ),
    (
        # What each import was reconciled to when it finished (`IMP-08`): the comparison the
        # person was shown, which a restore keeps rather than reruns against later books.
        "import_reconciliation",
        "SELECT id, import_id, since, as_of, stated_debits, stated_credits, our_debits,"
        " our_credits, recorded_by, recorded_at FROM import_reconciliation"
        " WHERE entity_id = %(entity_id)s ORDER BY recorded_at, id",
    ),
    (
        "import_reconciliation_comparison",
        "SELECT c.id, c.reconciliation_id, c.position, c.report, c.their_basis, c.our_basis,"
        " c.agreed FROM import_reconciliation_comparison c"
        " JOIN import_reconciliation r ON r.id = c.reconciliation_id"
        " WHERE c.entity_id = %(entity_id)s ORDER BY r.recorded_at, c.reconciliation_id,"
        " c.position",
    ),
    (
        "import_reconciliation_line",
        "SELECT l.id, l.comparison_id, l.kind, l.account_code, l.ours, l.theirs"
        " FROM import_reconciliation_line l"
        " WHERE l.entity_id = %(entity_id)s ORDER BY l.comparison_id, l.account_code, l.id",
    ),
    (
        # ADR-0052 § 7: notifications are the entity's data and go with its complete export,
        # with what closed each of them after the notification it closed.
        "notification",
        "SELECT id, recipient, notification_class, subject_ref, link, raised_at"
        " FROM notification WHERE entity_id = %(entity_id)s ORDER BY raised_at, id",
    ),
    (
        "notification_closing",
        "SELECT id, notification_id, kind, closed_by, act_ref, closed_at"
        " FROM notification_closing WHERE entity_id = %(entity_id)s ORDER BY closed_at, id",
    ),
    (
        # ADR-0061 § 4: the record of what ran unattended, and why, is `PLT-18`'s evidence for
        # the entity, so it goes with the entity. A run's causes and attempts follow the run.
        "work_schedule",
        "SELECT id, kind, reference, created_at, last_window_end, ended_at"
        " FROM work_schedule WHERE entity_id = %(entity_id)s ORDER BY created_at, id",
    ),
    (
        "work_run",
        "SELECT id, kind, reference, window_start, window_end, state, due_at, enqueued_at,"
        " attempts, claimed_at, lease_expires_at, finished_at, merged_into"
        # Newest first: a run is only ever merged into one enqueued after it, so this puts the
        # run a merged one names before the run naming it.
        " FROM work_run WHERE entity_id = %(entity_id)s ORDER BY enqueued_at DESC, id",
    ),
    (
        "work_run_cause",
        "SELECT id, run_id, cause, cause_ref, caused_at"
        " FROM work_run_cause WHERE entity_id = %(entity_id)s ORDER BY caused_at, id",
    ),
    (
        "work_attempt",
        "SELECT id, run_id, attempt, started_at, ended_at, outcome, error_code"
        " FROM work_attempt WHERE entity_id = %(entity_id)s ORDER BY run_id, attempt",
    ),
    (
        # A bank feed: what was connected, which of its accounts maps to which ledger account,
        # each sync with every change it received as received, and what each sync handed to
        # assignment (ADR-0062). `EXP-02` names raw ingested payloads. The sealed access token
        # does not go: it is a credential, it opens only under this deployment's key, and a
        # receiving deployment connects the bank again.
        "feed_connection",
        "SELECT id, provider, item_id, institution_name, connected_by, connected_at"
        " FROM feed_connection WHERE entity_id = %(entity_id)s ORDER BY connected_at, id",
    ),
    (
        "feed_account",
        "SELECT id, connection_id, provider_account_id, account_id, name, mask, mapped_by,"
        " mapped_at FROM feed_account WHERE entity_id = %(entity_id)s ORDER BY mapped_at, id",
    ),
    (
        "feed_sync",
        "SELECT id, sequence, connection_id, run_id, window_start, window_end, cursor_before,"
        " cursor_after, added, modified, removed, pending, update_status, pages, restarts,"
        " synced_at FROM feed_sync WHERE entity_id = %(entity_id)s ORDER BY sequence",
    ),
    (
        "feed_change",
        "SELECT id, connection_id, sync_id, position, kind, transaction_id,"
        " provider_account_id, pending, pending_transaction_id, transaction_date, amount,"
        " commodity, payee, description, received FROM feed_change"
        " WHERE entity_id = %(entity_id)s ORDER BY sync_id, position",
    ),
    (
        "feed_handoff",
        "SELECT sync_id, run_id, lines, booked, unresolved, handed_at FROM feed_handoff"
        " WHERE entity_id = %(entity_id)s ORDER BY handed_at, sync_id",
    ),
    (
        # Conversations with CFOKit's runtime: the record of what an agent was given and did
        # (`EXP-02`, `SOC1-06`, ADR-0076). A file's row here carries its identity, not its
        # bytes; the bytes travel beside the tables, named by their digest (`file_contents`).
        "conversation",
        "SELECT id, person, started_by, started_at FROM conversation"
        " WHERE entity_id = %(entity_id)s ORDER BY started_at, id",
    ),
    (
        "conversation_file",
        "SELECT id, sha256, media_type, size, classification, uploaded_by, uploaded_at"
        " FROM conversation_file WHERE entity_id = %(entity_id)s ORDER BY uploaded_at, id",
    ),
    (
        "conversation_message",
        "SELECT id, conversation_id, position, kind, content, model, model_version,"
        " skill_version, recorded_by, recorded_at FROM conversation_message"
        " WHERE entity_id = %(entity_id)s ORDER BY conversation_id, position",
    ),
    (
        "conversation_message_file",
        "SELECT message_id, file_id FROM conversation_message_file"
        " WHERE entity_id = %(entity_id)s ORDER BY message_id, file_id",
    ),
    (
        "audit_log",
        "SELECT id, request_id, actor, action, subject_type, subject_id, occurred_at, detail"
        " FROM audit_log WHERE entity_id = %(entity_id)s ORDER BY occurred_at, id",
    ),
)


def read(
    conn: psycopg.Connection[Any], *, entity_id: str, table: str
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """One table's rows for this entity, with the column names they came back under.

    Every statement carries its own `entity_id` predicate rather than relying on row-level
    security to apply one. RLS is the backstop and it does apply here; a query that would read
    another entity's rows if the policy were ever dropped is not one to write (ADR-0003).
    """
    statement = dict(TABLES)[table]
    with conn.cursor() as cur:
        cur.execute(statement, {"entity_id": entity_id})
        columns = [column.name for column in cur.description or ()]
        return columns, cur.fetchall()


def file_contents(conn: psycopg.Connection[Any], *, entity_id: str) -> list[tuple[str, bytes]]:
    """Every file the entity holds, as (sha256, bytes), in digest order.

    Beside the tables rather than in them: a file is a document, and a JSON line is the wrong
    place for 32 MB of a PDF. The digest names it, so it is the same name in every export.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT sha256, content FROM conversation_file"
            " WHERE entity_id = %(entity_id)s ORDER BY sha256",
            {"entity_id": entity_id},
        )
        return [(str(row[0]), bytes(row[1])) for row in cur.fetchall()]


def schema_version(conn: psycopg.Connection[Any]) -> str:
    """The highest migration version applied to this database.

    Not entity-scoped, and deliberately part of a complete export: `EXP-04` has a receiving
    deployment reproduce the books, and rows written under a schema it has not caught up to are
    rows it cannot place. The archive states the version so that is a refusal rather than a
    silent partial restore.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT max(version) FROM schema_migration")
        row = cur.fetchone()
    return str(row[0]) if row is not None and row[0] is not None else ""
