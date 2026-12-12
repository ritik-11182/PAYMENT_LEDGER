# Schema design

The migrations in [`migrations/`](../migrations) build all of this from an empty database
(`python -m app.db`, which the `migrate` service runs on `docker compose up`).

## 1. Nouns → tables

Every noun in the requirements, and whether it became a table:

| Noun | Table? | Why |
|---|---|---|
| platform | no | There is only one. Nothing to store about it. |
| user | **`users`** | We store name, email, phone and KYC status for each user. |
| name, email, phone, KYC status | no (columns) | Attributes of a user, not things with their own attributes. |
| wallet | **`accounts`** (`kind = 'user_wallet'`) | A user has many; each has a currency and a balance. |
| currency | no (column) | INR only. A `CHAR(3)` column with `CHECK (currency = 'INR')`. A table would hold one row. |
| system account (cash-in, cash-out, fee revenue) | **`accounts`** (`kind = 'system'`) | Same role as a wallet in the ledger: entries point at it. Same table, see §5. |
| transfer | **`transfers`** | The business event. Has a type, status, amount, created time, source, destination. |
| transfer type, status | no (columns) | Small fixed sets, enforced with `CHECK`. No extra attributes per value. |
| ledger entry (debit / credit) | **`ledger_entries`** | Each line has an account, a direction and an amount. |
| reversal | no (row in `transfers`) | A reversal *is* a transfer, of type `reversal`, with `reverses_transfer_id` → the original. |
| balance | no (column) | `accounts.balance` for user wallets; computed for system accounts. See README. |
| idempotency key | **`idempotency_keys`** | We store user, key, request hash, status, saved response. |
| statement | no | A query over `ledger_entries`, not stored data. |
| nightly job / report | **`reconciliation_runs`** | One row per run: start, end, status, counts. |
| mismatch | **`reconciliation_mismatches`** | One row per problem: check, entity id, expected, actual. |
| job lock | **`job_locks`** | One row per job; `SELECT … FOR UPDATE NOWAIT` on it = only one run at a time. |
| fraud rule | **`risk_rules`** | Thresholds must live in the database, not in code. |
| flag | **`risk_flags`** | Which rule fired on which transfer, plus the LLM's explanation and label. |
| review (hold) | no | A transfer status (`held`) plus the admin action that changes it. |
| admin | no | Only an identifier, recorded as `changed_by` in the audit log (auth is out of scope). |
| question / answer (statement Q&A) | no | Computed on request from the ledger; not persisted (beyond the idempotent response). |
| audit log of status changes | **`transfer_status_changes`** | Who changed which transfer from what status to what, and when. |

## 2. Tables and attributes

Every table has a system-generated `id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY`.
Money is always `BIGINT` paise.

| Table | Columns (besides `id`) | Key constraints |
|---|---|---|
| `users` | name, email, phone, kyc_status, created_at | unique `lower(email)`, unique `phone`, `kyc_status IN (pending, verified, rejected)` |
| `accounts` | kind, user_id, name, currency, balance, created_at | wallet ⇔ has user and balance; system ⇔ neither; **`CHECK (balance >= 0)`**; unique (user_id, name); unique system name |
| `transfers` | type, status, amount, from_account_id, to_account_id, reverses_transfer_id, note, created_at | `amount > 0`; from ≠ to; reversal ⇔ has original; one reversal per original (partial unique index) |
| `ledger_entries` | transfer_id, account_id, direction, amount, created_at | **`amount > 0`**, `direction IN (debit, credit)`; **append-only trigger**; **deferred trigger: each transfer's debits = credits at COMMIT** |
| `transfer_status_changes` | transfer_id, old_status, new_status, changed_by, changed_at | append-only; written by a trigger on `transfers` |
| `idempotency_keys` | user_id, key (UUID), request_hash, status, response_code, response_body, created_at | **`UNIQUE NULLS NOT DISTINCT (user_id, key)`** |
| `risk_rules` | code, description, action, threshold_amount, threshold_count, window_seconds, enabled | unique code, `action IN (hold, flag)` |
| `risk_flags` | transfer_id, rule_id, action, created_at, llm_label, llm_explanation, explained_at | unique (transfer_id, rule_id), `llm_label IN (likely_ok, review, likely_fraud)` |
| `job_locks` | job_name | unique job_name |
| `reconciliation_runs` | started_at, finished_at, status, checks_run, mismatch_count, total_debits, total_credits, error | |
| `reconciliation_mismatches` | run_id, check_name, entity_type, entity_id, expected, actual | |

**Signed vs. positive amounts.** Entries store a positive `amount` and a separate `direction`.
`CHECK (amount > 0)` then rules out zero and sign mistakes, "debits = credits" reads literally
in SQL (`SUM … FILTER (WHERE direction = 'debit')`), and a statement can show the direction
without interpreting a sign. Convention: **debit = money leaves the account, credit = money
enters it**, so `balance = Σcredits − Σdebits`.

## 3. Cardinality

| Pair | From the left | From the right | Result | FK placed on |
|---|---|---|---|---|
| users – accounts | a user has 0..many wallets | a wallet has exactly 1 user; a system account has 0 | 1:M (optional) | `accounts.user_id` (NULL for system) |
| transfers – ledger_entries | a transfer has 0 (held/rejected) or ≥2 entries | an entry belongs to exactly 1 transfer | 1:M | `ledger_entries.transfer_id` |
| accounts – ledger_entries | an account has many entries | an entry is on exactly 1 account | 1:M | `ledger_entries.account_id` |
| accounts – transfers (source) | an account is the source of many transfers | a transfer has exactly 1 source | 1:M | `transfers.from_account_id` |
| accounts – transfers (destination) | an account is the destination of many transfers | a transfer has exactly 1 destination | 1:M | `transfers.to_account_id` |
| transfers – transfers (reversal) | a transfer is reversed by at most 1 reversal | a reversal reverses exactly 1 transfer | 1:1 (optional) | `transfers.reverses_transfer_id` + partial unique index |
| transfers – transfer_status_changes | a transfer has ≥1 status changes | a change is about exactly 1 transfer | 1:M | `transfer_status_changes.transfer_id` |
| transfers – risk_rules | a transfer can trip many rules | a rule can flag many transfers | **M:N** | mapping table **`risk_flags`** (transfer_id, rule_id) |
| users – idempotency_keys | a user has many keys | a key belongs to 0..1 user (NULL = no-user / admin scope) | 1:M | `idempotency_keys.user_id` |
| reconciliation_runs – reconciliation_mismatches | a run finds 0..many problems | a problem belongs to 1 run | 1:M | `reconciliation_mismatches.run_id` |

`transfers.from_account_id` / `to_account_id` repeat information that the entries also hold.
They are kept because a **held** transfer has no entries yet but must still know who pays
whom, and because the fraud rules query by source and destination.

## 4. ER diagram

```mermaid
erDiagram
    users ||--o{ accounts : owns
    users ||--o{ idempotency_keys : sends
    accounts ||--o{ ledger_entries : "is posted to"
    accounts ||--o{ transfers : "is source of"
    accounts ||--o{ transfers : "is destination of"
    transfers ||--o{ ledger_entries : "is made of"
    transfers |o--o| transfers : reverses
    transfers ||--|{ transfer_status_changes : "audit log"
    transfers ||--o{ risk_flags : "is flagged by"
    risk_rules ||--o{ risk_flags : raises
    reconciliation_runs ||--o{ reconciliation_mismatches : finds

    users {
        bigint id PK
        text name
        text email UK
        text phone UK
        text kyc_status
        timestamptz created_at
    }
    accounts {
        bigint id PK
        text kind "user_wallet | system"
        bigint user_id FK "NULL for system"
        text name
        char currency "INR"
        bigint balance "paise, >= 0; NULL for system"
        timestamptz created_at
    }
    transfers {
        bigint id PK
        text type "topup | p2p | withdrawal | fee | reversal"
        text status "held | completed | rejected | reversed"
        bigint amount "paise, > 0"
        bigint from_account_id FK
        bigint to_account_id FK
        bigint reverses_transfer_id FK
        text note
        timestamptz created_at
    }
    ledger_entries {
        bigint id PK
        bigint transfer_id FK
        bigint account_id FK
        text direction "debit | credit"
        bigint amount "paise, > 0"
        timestamptz created_at
    }
    transfer_status_changes {
        bigint id PK
        bigint transfer_id FK
        text old_status
        text new_status
        text changed_by
        timestamptz changed_at
    }
    idempotency_keys {
        bigint id PK
        bigint user_id FK
        uuid key
        char request_hash "sha256"
        text status
        int response_code
        text response_body
        timestamptz created_at
    }
    risk_rules {
        bigint id PK
        text code UK
        text description
        text action "hold | flag"
        bigint threshold_amount
        int threshold_count
        int window_seconds
        boolean enabled
    }
    risk_flags {
        bigint id PK
        bigint transfer_id FK
        bigint rule_id FK
        text action
        timestamptz created_at
        text llm_label
        text llm_explanation
        timestamptz explained_at
    }
    job_locks {
        bigint id PK
        text job_name UK
    }
    reconciliation_runs {
        bigint id PK
        timestamptz started_at
        timestamptz finished_at
        text status
        int checks_run
        int mismatch_count
        bigint total_debits
        bigint total_credits
        text error
    }
    reconciliation_mismatches {
        bigint id PK
        bigint run_id FK
        text check_name
        text entity_type
        bigint entity_id
        bigint expected
        bigint actual
    }
```

## 5. What the database enforces

| Rule | How |
|---|---|
| Entry amounts are positive, direction separate | `CHECK (amount > 0)`, `CHECK (direction IN ('debit','credit'))` |
| A user wallet's balance never goes negative | `accounts_wallet_balance_non_negative CHECK (balance >= 0)` |
| Entries are never updated or deleted | `BEFORE UPDATE OR DELETE` and `BEFORE TRUNCATE` triggers that raise |
| Each transfer's debits = credits | `DEFERRABLE INITIALLY DEFERRED` constraint trigger, checked at COMMIT |
| Idempotency key unique per user | `UNIQUE NULLS NOT DISTINCT (user_id, key)` |
| Only INR | `CHECK (currency = 'INR')` |
| Wallet vs. system account shape | `accounts_kind_shape` CHECK |
| A transfer is reversed at most once | partial unique index on `reverses_transfer_id` |
| Every status change is audited | `AFTER INSERT OR UPDATE OF status` trigger on `transfers` |

## 6. Indexes and what they cost

Each index is one more B-tree to update on every insert. A transfer writes 1 `transfers`
row (3 indexes + PK), 2 `ledger_entries` rows (2 indexes + PK each) and 1 audit row.

| Index | Serves |
|---|---|
| `ledger_entries (account_id, created_at DESC, id DESC)` | Statement, newest first; Q&A; last-10-transfers for the LLM. Also the "computed balance of one account" query. |
| `ledger_entries (transfer_id)` | The balance trigger at commit, reversals, the per-transfer reconciliation check. |
| `transfers (from_account_id, created_at)` | Fraud rule `velocity`. |
| `transfers (from_account_id, to_account_id)` | Fraud rule `new_payee_large`. |
| `transfers (reverses_transfer_id) WHERE NOT NULL` | One reversal per original (tiny, partial). |
| `users (lower(email))`, `users (phone)` | Uniqueness. |
| `accounts (user_id, name)` | Uniqueness, and "the caller's wallets" in Q&A. |
| `idempotency_keys (user_id, key)` | The unique constraint that makes retries safe. |
| `transfer_status_changes (transfer_id)` | Reading a transfer's history. |
| `risk_flags (created_at)` | Nightly "flags from the last 24 hours". |

Deliberately **not** indexed: `transfers.to_account_id`, `transfers.created_at`,
`ledger_entries.created_at` alone. No real query needs them, and the reconciliation checks
are nightly full scans anyway (see README).
