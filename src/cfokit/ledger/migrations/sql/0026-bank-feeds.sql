-- Bank feeds: connections, their accounts, their syncs and every change a sync received
-- (`BKP-01`, `BKP-19`, `BKP-21`, ADR-0062).
--
-- **These tables are not the ledger's.** `cfokit.activity` owns them, and they live in this
-- schema and this sequence for the reason 0014 gives: a module is a sibling in the same
-- deployable, sharing one database (ADR-0022 § 3, ADR-0023).
--
-- **What is stored is what the provider said, not what the books did with it.** A change here
-- is the bank's claim; the transaction coded from it is the ledger's, and names the change's
-- reference in its `derived_from`. The two are kept apart so the books can be compared with
-- what the bank sent, and so a bank that changes its mind changes nothing here but adds a row.
--
-- The migration runner wraps each file in a transaction; there is no BEGIN/COMMIT here.

-- ---------------------------------------------------------------------------
-- One link to one institution, as the provider names it.
--
-- **No cursor and no status column.** Both change, and a row that changes is a row whose past
-- is lost. The cursor is the last sync's `cursor_after`, so where a connection stands is
-- always the record of how it got there (ADR-0062 § 4). A connection's health arrives with
-- its repair (§ 7), as rows of its own.
-- ---------------------------------------------------------------------------
CREATE TABLE feed_connection (
    -- Chosen by the service, not defaulted, because the sealed token is bound to it before
    -- the row exists (ADR-0062 § 6).
    id                uuid        PRIMARY KEY,
    entity_id         uuid        NOT NULL REFERENCES entity (id),
    provider          text        NOT NULL CHECK (provider IN ('plaid', 'replay')),
    -- The provider's own id for the link. One link is one connection in one entity.
    item_id           text        NOT NULL CHECK (length(trim(item_id)) > 0),
    institution_name  text,
    -- The person whose act the connection was, and on whose grant every sync runs. Re-checked
    -- at each run, so a revoked grant stops the feed at its next sync (`IAM-15`).
    connected_by      text        NOT NULL CHECK (length(trim(connected_by)) > 0),
    connected_at      timestamptz NOT NULL DEFAULT now(),

    UNIQUE (entity_id, provider, item_id)
);

-- ---------------------------------------------------------------------------
-- The connection's credential, sealed (ADR-0062 § 6).
--
-- Its own table because it is the one thing here that is not a record: a credential is
-- deleted once the provider confirms its removal, and a financial record never is. That
-- delete arrives with the removal; until then the application role can only write it once.
-- ---------------------------------------------------------------------------
CREATE TABLE feed_token (
    connection_id     uuid        PRIMARY KEY REFERENCES feed_connection (id),
    entity_id         uuid        NOT NULL REFERENCES entity (id),
    -- Version byte, nonce, ciphertext and tag; the entity and connection are its
    -- authenticated data, so these bytes moved to another row do not open.
    sealed            bytea       NOT NULL CHECK (length(sealed) > 0),
    sealed_at         timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- Each provider account, mapped by a person to one of the entity's own accounts (ADR-0062 § 3).
--
-- A line names the ledger account, never the provider's id, so an id the provider changes is
-- re-pointed rather than becoming a new account. A provider account with no row here is
-- stored when it reports activity and never booked: the person did not ask for it.
-- ---------------------------------------------------------------------------
CREATE TABLE feed_account (
    id                  uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    entity_id           uuid        NOT NULL REFERENCES entity (id),
    connection_id       uuid        NOT NULL REFERENCES feed_connection (id),
    provider_account_id text        NOT NULL CHECK (length(trim(provider_account_id)) > 0),
    account_id          uuid        NOT NULL REFERENCES account (id),
    -- As the provider named it when it was mapped: what the person saw when they chose.
    name                text        NOT NULL CHECK (length(trim(name)) > 0),
    mask                text,
    mapped_by           text        NOT NULL CHECK (length(trim(mapped_by)) > 0),
    mapped_at           timestamptz NOT NULL DEFAULT now(),

    -- One mapping per provider account. Re-mapping (`PLT-15`) will record each mapping with
    -- the one it replaces, and relaxes this when it lands.
    UNIQUE (connection_id, provider_account_id)
);

-- ---------------------------------------------------------------------------
-- One synchronization: what was asked for, from where, and what came back (ADR-0062 § 4).
--
-- **Written in the same transaction as every change it received**, so a sync is all there or
-- not there. A sync that received nothing is a row with zero counts, which is how "delivered
-- nothing" is told apart from "never ran" (`BKP-21`).
-- ---------------------------------------------------------------------------
CREATE TABLE feed_sync (
    id                uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    -- The order syncs were recorded in, and so which cursor is current. A timestamp cannot
    -- say it: two syncs a moment apart can share one.
    sequence          bigint      GENERATED ALWAYS AS IDENTITY UNIQUE,
    entity_id         uuid        NOT NULL REFERENCES entity (id),
    connection_id     uuid        NOT NULL REFERENCES feed_connection (id),
    -- The run that did it (ADR-0061), and the window it was run for when a timer started it.
    run_id            uuid        NOT NULL REFERENCES work_run (id),
    window_start      timestamptz,
    window_end        timestamptz,
    cursor_before     text,
    cursor_after      text,
    added             integer     NOT NULL CHECK (added >= 0),
    modified          integer     NOT NULL CHECK (modified >= 0),
    removed           integer     NOT NULL CHECK (removed >= 0),
    pending           integer     NOT NULL CHECK (pending >= 0),
    -- The provider's own account of how current its data is: Plaid's
    -- `transactions_update_status`. A source that has stopped refreshing is one whose status
    -- stops advancing, which an empty sync alone cannot show.
    update_status     text,
    pages             integer     NOT NULL CHECK (pages >= 0),
    restarts          integer     NOT NULL CHECK (restarts >= 0),
    synced_at         timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT a_sync_window_is_ordered CHECK (window_start IS NULL OR window_end IS NULL
                                               OR window_start <= window_end)
);

CREATE INDEX feed_sync_connection_idx ON feed_sync (connection_id, sequence);

-- ---------------------------------------------------------------------------
-- One change, as received: added, modified or removed, pending or posted (ADR-0062 § 4, § 5).
--
-- **`BKP-20`: none of this was authored by the organization.** The payee and description are
-- the bank's text, stored as data and never interpreted as anything else. `received` is the
-- provider's own JSON for the entry, so "what did the bank say?" is answered in its words.
-- A removal carries only the ids, because the provider sends only those.
-- ---------------------------------------------------------------------------
CREATE TABLE feed_change (
    id                     uuid           PRIMARY KEY DEFAULT gen_random_uuid(),
    entity_id              uuid           NOT NULL REFERENCES entity (id),
    connection_id          uuid           NOT NULL REFERENCES feed_connection (id),
    sync_id                uuid           NOT NULL REFERENCES feed_sync (id),
    -- Order within the sync, from 1: the order the provider sent them in.
    position               integer        NOT NULL CHECK (position > 0),
    kind                   text           NOT NULL
                                          CHECK (kind IN ('added', 'modified', 'removed')),
    transaction_id         text           NOT NULL CHECK (length(trim(transaction_id)) > 0),
    provider_account_id    text           NOT NULL CHECK (length(trim(provider_account_id)) > 0),
    pending                boolean,
    pending_transaction_id text,
    transaction_date       date,
    -- Signed as a posting is signed: positive is a debit to the account it appeared on. Plaid
    -- signs the other way, and the provider translates before anything is stored.
    amount                 numeric(28,10),
    commodity              text,
    payee                  text,
    description            text,
    received               text           NOT NULL,

    UNIQUE (sync_id, position),
    -- A removal is ids alone; anything else is a whole transaction.
    CONSTRAINT a_change_carries_its_transaction CHECK (
        (kind = 'removed') = (pending IS NULL AND transaction_date IS NULL AND amount IS NULL
                              AND commodity IS NULL AND payee IS NULL)
    ),
    CONSTRAINT a_transaction_moves_something CHECK (amount IS NULL OR amount <> 0)
);

-- A change is looked up by the bank's id for it: the line it may have become, and the changes
-- that came after.
CREATE INDEX feed_change_transaction_idx ON feed_change (connection_id, transaction_id);

-- ---------------------------------------------------------------------------
-- A sync's lines handed to assignment (ADR-0062 § 5).
--
-- The sync and the hand-off are two transactions, because assignment writes each line under
-- the entity's lock on its own and a module never writes another's tables. This row is how a
-- run cut off between them knows what it still owes: every sync without one is handed off
-- again, and assignment's idempotency makes that safe.
-- ---------------------------------------------------------------------------
CREATE TABLE feed_handoff (
    sync_id           uuid        PRIMARY KEY REFERENCES feed_sync (id),
    entity_id         uuid        NOT NULL REFERENCES entity (id),
    run_id            uuid        NOT NULL REFERENCES work_run (id),
    lines             integer     NOT NULL CHECK (lines >= 0),
    booked            integer     NOT NULL CHECK (booked >= 0),
    unresolved        integer     NOT NULL CHECK (unresolved >= 0),
    handed_at         timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT every_line_has_a_fate CHECK (booked + unresolved = lines)
);

-- ---------------------------------------------------------------------------
-- Append-only (ADR-0007). The token is the exception, for the reason above, and its delete is
-- granted when the removal that needs it lands; until then it is refused like the rest.
-- ---------------------------------------------------------------------------
CREATE TRIGGER feed_connection_append_only
    BEFORE UPDATE OR DELETE ON feed_connection
    FOR EACH ROW EXECUTE FUNCTION link_append_only();

CREATE TRIGGER feed_token_append_only
    BEFORE UPDATE ON feed_token
    FOR EACH ROW EXECUTE FUNCTION link_append_only();

CREATE TRIGGER feed_account_append_only
    BEFORE UPDATE OR DELETE ON feed_account
    FOR EACH ROW EXECUTE FUNCTION link_append_only();

CREATE TRIGGER feed_sync_append_only
    BEFORE UPDATE OR DELETE ON feed_sync
    FOR EACH ROW EXECUTE FUNCTION link_append_only();

CREATE TRIGGER feed_change_append_only
    BEFORE UPDATE OR DELETE ON feed_change
    FOR EACH ROW EXECUTE FUNCTION link_append_only();

CREATE TRIGGER feed_handoff_append_only
    BEFORE UPDATE OR DELETE ON feed_handoff
    FOR EACH ROW EXECUTE FUNCTION link_append_only();

ALTER TABLE feed_connection ENABLE ROW LEVEL SECURITY;
ALTER TABLE feed_token      ENABLE ROW LEVEL SECURITY;
ALTER TABLE feed_account    ENABLE ROW LEVEL SECURITY;
ALTER TABLE feed_sync       ENABLE ROW LEVEL SECURITY;
ALTER TABLE feed_change     ENABLE ROW LEVEL SECURITY;
ALTER TABLE feed_handoff    ENABLE ROW LEVEL SECURITY;

CREATE POLICY feed_connection_entity_isolation ON feed_connection
    USING (entity_id = current_setting('cfokit.entity_id', true)::uuid);

CREATE POLICY feed_token_entity_isolation ON feed_token
    USING (entity_id = current_setting('cfokit.entity_id', true)::uuid);

CREATE POLICY feed_account_entity_isolation ON feed_account
    USING (entity_id = current_setting('cfokit.entity_id', true)::uuid);

CREATE POLICY feed_sync_entity_isolation ON feed_sync
    USING (entity_id = current_setting('cfokit.entity_id', true)::uuid);

CREATE POLICY feed_change_entity_isolation ON feed_change
    USING (entity_id = current_setting('cfokit.entity_id', true)::uuid);

CREATE POLICY feed_handoff_entity_isolation ON feed_handoff
    USING (entity_id = current_setting('cfokit.entity_id', true)::uuid);

GRANT SELECT, INSERT
    ON feed_connection, feed_token, feed_account, feed_sync, feed_change, feed_handoff
    TO cfokit_app;
