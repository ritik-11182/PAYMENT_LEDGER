-- 001_schema.sql
-- Builds the whole wallet schema from an empty database.
-- Money is always whole paise in BIGINT. Nothing here uses FLOAT/DOUBLE/NUMERIC for money.

-- ---------------------------------------------------------------------------
-- Generic helper: reject UPDATE / DELETE / TRUNCATE on append-only tables.
-- ---------------------------------------------------------------------------
CREATE FUNCTION reject_modification() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'restrict_violation';
END;
$$;

-- ---------------------------------------------------------------------------
-- users
-- ---------------------------------------------------------------------------
CREATE TABLE users (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name        TEXT        NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
    email       TEXT        NOT NULL CHECK (length(email) BETWEEN 3 AND 320),
    phone       TEXT        NOT NULL CHECK (length(phone) BETWEEN 5 AND 20),
    kyc_status  TEXT        NOT NULL DEFAULT 'pending'
                            CHECK (kyc_status IN ('pending', 'verified', 'rejected')),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX users_email_unique ON users (lower(email));
CREATE UNIQUE INDEX users_phone_unique ON users (phone);

-- ---------------------------------------------------------------------------
-- accounts: user wallets AND system accounts in one table, so a ledger entry
-- always points at exactly one row of exactly one table.
--   * user wallets store their balance (non-negative, enforced by CHECK)
--   * system accounts store no balance (NULL); theirs is computed from entries.
--     They may go negative and are never row-locked, so they are not a hot row.
-- ---------------------------------------------------------------------------
CREATE TABLE accounts (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind        TEXT        NOT NULL CHECK (kind IN ('user_wallet', 'system')),
    user_id     BIGINT      REFERENCES users (id),
    name        TEXT        NOT NULL CHECK (length(name) BETWEEN 1 AND 50),
    currency    CHAR(3)     NOT NULL DEFAULT 'INR' CHECK (currency = 'INR'),
    balance     BIGINT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT accounts_kind_shape CHECK (
        (kind = 'user_wallet' AND user_id IS NOT NULL AND balance IS NOT NULL)
     OR (kind = 'system'      AND user_id IS NULL     AND balance IS NULL)
    ),
    CONSTRAINT accounts_wallet_balance_non_negative CHECK (balance >= 0),
    CONSTRAINT accounts_user_wallet_name_unique UNIQUE (user_id, name)
);
CREATE UNIQUE INDEX accounts_system_name_unique ON accounts (name) WHERE kind = 'system';

-- ---------------------------------------------------------------------------
-- transfers: the business event. Money moves only through a transfer.
-- from/to are stored on the transfer because a HELD transfer has no ledger
-- entries yet, and the fraud rules query by source/destination.
-- ---------------------------------------------------------------------------
CREATE TABLE transfers (
    id                    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    type                  TEXT        NOT NULL
                                      CHECK (type IN ('topup', 'p2p', 'withdrawal', 'fee', 'reversal')),
    status                TEXT        NOT NULL
                                      CHECK (status IN ('held', 'completed', 'rejected', 'reversed')),
    amount                BIGINT      NOT NULL CHECK (amount > 0),
    from_account_id       BIGINT      NOT NULL REFERENCES accounts (id),
    to_account_id         BIGINT      NOT NULL REFERENCES accounts (id),
    reverses_transfer_id  BIGINT      REFERENCES transfers (id),
    note                  TEXT        CHECK (length(note) <= 280),
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT transfers_distinct_accounts CHECK (from_account_id <> to_account_id),
    CONSTRAINT transfers_reversal_has_original CHECK ((type = 'reversal') = (reverses_transfer_id IS NOT NULL))
);
-- A transfer can be reversed at most once.
CREATE UNIQUE INDEX transfers_one_reversal_per_original
    ON transfers (reverses_transfer_id) WHERE reverses_transfer_id IS NOT NULL;
-- Fraud rules: velocity ("transfers out of this wallet in the last N seconds").
CREATE INDEX transfers_from_account_created ON transfers (from_account_id, created_at);
-- Fraud rules: new payee ("has this wallet ever paid that account before?").
CREATE INDEX transfers_from_to ON transfers (from_account_id, to_account_id);

-- ---------------------------------------------------------------------------
-- ledger_entries: the debit and credit lines of a transfer.
-- Convention: amount is always positive; direction says which way it moved.
--   debit  = money leaves the account
--   credit = money enters the account
--   balance(account) = SUM(credits) - SUM(debits)
-- ---------------------------------------------------------------------------
CREATE TABLE ledger_entries (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transfer_id  BIGINT      NOT NULL REFERENCES transfers (id),
    account_id   BIGINT      NOT NULL REFERENCES accounts (id),
    direction    TEXT        NOT NULL CHECK (direction IN ('debit', 'credit')),
    amount       BIGINT      NOT NULL CHECK (amount > 0),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Statement: a wallet's entries, newest first.
CREATE INDEX ledger_entries_account_created ON ledger_entries (account_id, created_at DESC, id DESC);
-- Entries of one transfer (balance trigger, reversals, reconciliation).
CREATE INDEX ledger_entries_transfer ON ledger_entries (transfer_id);

-- Entries can be inserted, never updated or deleted.
CREATE TRIGGER ledger_entries_append_only
    BEFORE UPDATE OR DELETE ON ledger_entries
    FOR EACH ROW EXECUTE FUNCTION reject_modification();
CREATE TRIGGER ledger_entries_no_truncate
    BEFORE TRUNCATE ON ledger_entries
    FOR EACH STATEMENT EXECUTE FUNCTION reject_modification();

-- At COMMIT, every transfer that received entries must balance.
CREATE FUNCTION ledger_entries_check_balanced() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    debits  BIGINT;
    credits BIGINT;
BEGIN
    SELECT COALESCE(SUM(amount) FILTER (WHERE direction = 'debit'), 0),
           COALESCE(SUM(amount) FILTER (WHERE direction = 'credit'), 0)
      INTO debits, credits
      FROM ledger_entries
     WHERE transfer_id = NEW.transfer_id;
    IF debits <> credits THEN
        RAISE EXCEPTION 'transfer % is unbalanced: debits % <> credits %',
            NEW.transfer_id, debits, credits
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER ledger_entries_transfer_balanced
    AFTER INSERT ON ledger_entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_entries_check_balanced();

-- ---------------------------------------------------------------------------
-- transfer_status_changes: audit log of every status a transfer takes.
-- Written by a trigger so no status change can skip it. The actor comes from
-- the transaction-local setting app.actor (set by the API / worker).
-- ---------------------------------------------------------------------------
CREATE TABLE transfer_status_changes (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transfer_id  BIGINT      NOT NULL REFERENCES transfers (id),
    old_status   TEXT,
    new_status   TEXT        NOT NULL,
    changed_by   TEXT        NOT NULL,
    changed_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX transfer_status_changes_transfer ON transfer_status_changes (transfer_id);

CREATE TRIGGER transfer_status_changes_append_only
    BEFORE UPDATE OR DELETE ON transfer_status_changes
    FOR EACH ROW EXECUTE FUNCTION reject_modification();

CREATE FUNCTION transfers_audit_status() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.status IS NOT DISTINCT FROM OLD.status THEN
        RETURN NULL;
    END IF;
    INSERT INTO transfer_status_changes (transfer_id, old_status, new_status, changed_by)
    VALUES (NEW.id,
            CASE WHEN TG_OP = 'UPDATE' THEN OLD.status END,
            NEW.status,
            COALESCE(NULLIF(current_setting('app.actor', true), ''), 'db:' || current_user));
    RETURN NULL;
END;
$$;
CREATE TRIGGER transfers_status_audit
    AFTER INSERT OR UPDATE OF status ON transfers
    FOR EACH ROW EXECUTE FUNCTION transfers_audit_status();

-- ---------------------------------------------------------------------------
-- idempotency_keys: one row per (user, client key). NULL user_id is the scope
-- for requests that have no user yet (POST /users) or come from an admin.
-- ---------------------------------------------------------------------------
CREATE TABLE idempotency_keys (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id        BIGINT      REFERENCES users (id),
    key            UUID        NOT NULL,
    request_hash   CHAR(64)    NOT NULL,
    status         TEXT        NOT NULL CHECK (status IN ('in_progress', 'completed')),
    response_code  INT,
    response_body  TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT idempotency_keys_user_key_unique UNIQUE NULLS NOT DISTINCT (user_id, key)
);

-- ---------------------------------------------------------------------------
-- Fraud rules (thresholds live here, not in code) and the flags they raise.
-- risk_flags is the M:N mapping between transfers and risk_rules.
-- ---------------------------------------------------------------------------
CREATE TABLE risk_rules (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code             TEXT    NOT NULL UNIQUE,
    description      TEXT    NOT NULL,
    action           TEXT    NOT NULL CHECK (action IN ('hold', 'flag')),
    threshold_amount BIGINT  CHECK (threshold_amount > 0),
    threshold_count  INT     CHECK (threshold_count > 0),
    window_seconds   INT     CHECK (window_seconds > 0),
    enabled          BOOLEAN NOT NULL DEFAULT true
);

CREATE TABLE risk_flags (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transfer_id      BIGINT      NOT NULL REFERENCES transfers (id),
    rule_id          BIGINT      NOT NULL REFERENCES risk_rules (id),
    action           TEXT        NOT NULL CHECK (action IN ('hold', 'flag')),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    llm_label        TEXT        CHECK (llm_label IN ('likely_ok', 'review', 'likely_fraud')),
    llm_explanation  TEXT,
    explained_at     TIMESTAMPTZ,
    CONSTRAINT risk_flags_transfer_rule_unique UNIQUE (transfer_id, rule_id)
);
CREATE INDEX risk_flags_created ON risk_flags (created_at);

-- ---------------------------------------------------------------------------
-- Nightly reconciliation: one row per run, one row per problem found.
-- ---------------------------------------------------------------------------
CREATE TABLE job_locks (
    id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_name  TEXT NOT NULL UNIQUE
);

CREATE TABLE reconciliation_runs (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started_at      TIMESTAMPTZ NOT NULL,
    finished_at     TIMESTAMPTZ,
    status          TEXT        NOT NULL CHECK (status IN ('running', 'passed', 'mismatches_found', 'error')),
    checks_run      INT         NOT NULL DEFAULT 0,
    mismatch_count  INT         NOT NULL DEFAULT 0,
    total_debits    BIGINT,
    total_credits   BIGINT,
    error           TEXT
);

CREATE TABLE reconciliation_mismatches (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id       BIGINT NOT NULL REFERENCES reconciliation_runs (id),
    check_name   TEXT   NOT NULL,
    entity_type  TEXT   CHECK (entity_type IN ('transfer', 'account', 'ledger_entry')),
    entity_id    BIGINT,
    expected     BIGINT,
    actual       BIGINT
);
CREATE INDEX reconciliation_mismatches_run ON reconciliation_mismatches (run_id);
