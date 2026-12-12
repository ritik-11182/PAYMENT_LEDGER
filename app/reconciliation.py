"""Nightly reconciliation. Reports problems, never fixes them.

All checks run in ONE REPEATABLE READ transaction, so they all see the same
snapshot even while transfers keep committing. A row in job_locks, taken with
SELECT ... FOR UPDATE NOWAIT, makes sure only one run happens at a time.
"""
from datetime import datetime, timezone

import psycopg

from app.config import settings


class JobAlreadyRunning(Exception):
    pass


# 1. Everything balances (one row: the totals).
TOTALS = """
SELECT COALESCE(SUM(amount) FILTER (WHERE direction = 'debit'), 0)::bigint  AS debits,
       COALESCE(SUM(amount) FILTER (WHERE direction = 'credit'), 0)::bigint AS credits
  FROM ledger_entries"""

# 2. Every transfer balances.
UNBALANCED_TRANSFERS = """
SELECT transfer_id,
       COALESCE(SUM(amount) FILTER (WHERE direction = 'debit'), 0)::bigint  AS debits,
       COALESCE(SUM(amount) FILTER (WHERE direction = 'credit'), 0)::bigint AS credits
  FROM ledger_entries
 GROUP BY transfer_id
HAVING COALESCE(SUM(amount) FILTER (WHERE direction = 'debit'), 0)
    <> COALESCE(SUM(amount) FILTER (WHERE direction = 'credit'), 0)
 ORDER BY transfer_id"""

# 3. Stored balances match entries (only user wallets store a balance).
STORED_BALANCES = """
SELECT a.id, COALESCE(c.computed, 0)::bigint AS computed, a.balance AS stored
  FROM accounts a
  LEFT JOIN (SELECT account_id,
                    SUM(CASE WHEN direction = 'credit' THEN amount ELSE -amount END) AS computed
               FROM ledger_entries
              GROUP BY account_id) c ON c.account_id = a.id
 WHERE a.kind = 'user_wallet'
   AND a.balance <> COALESCE(c.computed, 0)
 ORDER BY a.id"""

# 4. No user wallet's computed balance is below zero.
OVERDRAFTS = """
SELECT e.account_id,
       SUM(CASE WHEN e.direction = 'credit' THEN e.amount ELSE -e.amount END)::bigint AS computed
  FROM ledger_entries e
  JOIN accounts a ON a.id = e.account_id
 WHERE a.kind = 'user_wallet'
 GROUP BY e.account_id
HAVING SUM(CASE WHEN e.direction = 'credit' THEN e.amount ELSE -e.amount END) < 0
 ORDER BY e.account_id"""

# 5a. Every posted transfer has entries (held/rejected ones legitimately have none).
TRANSFERS_WITHOUT_ENTRIES = """
SELECT t.id
  FROM transfers t
 WHERE t.status IN ('completed', 'reversed')
   AND NOT EXISTS (SELECT 1 FROM ledger_entries e WHERE e.transfer_id = t.id)
 ORDER BY t.id"""

# 5b. Every entry has a transfer.
ENTRIES_WITHOUT_TRANSFER = """
SELECT e.id
  FROM ledger_entries e
  LEFT JOIN transfers t ON t.id = e.transfer_id
 WHERE t.id IS NULL
 ORDER BY e.id"""

CHECKS = {
    "totals": TOTALS,
    "transfer_balance": UNBALANCED_TRANSFERS,
    "stored_balance": STORED_BALANCES,
    "overdraft": OVERDRAFTS,
    "transfer_without_entries": TRANSFERS_WITHOUT_ENTRIES,
    "entry_without_transfer": ENTRIES_WITHOUT_TRANSFER,
}

# (check, entity_type, entity_id, expected, actual)
Mismatch = tuple[str, str | None, int | None, int | None, int | None]


def _run_checks(conn: psycopg.Connection) -> tuple[int, int, list[Mismatch]]:
    found: list[Mismatch] = []

    debits, credits = conn.execute(TOTALS).fetchone()

    for transfer_id, d, c in conn.execute(UNBALANCED_TRANSFERS):
        found.append(("transfer_balance", "transfer", transfer_id, d, c))

    # A global imbalance always decomposes into the per-transfer rows above
    # (ledger_entries.transfer_id is NOT NULL). Only report it on its own if it doesn't.
    per_transfer_gap = sum(d - c for _, _, _, d, c in found)
    if debits - credits != per_transfer_gap:
        found.append(("totals", None, None, debits, credits))

    for account_id, computed, stored in conn.execute(STORED_BALANCES):
        found.append(("stored_balance", "account", account_id, computed, stored))

    for account_id, computed in conn.execute(OVERDRAFTS):
        found.append(("overdraft", "account", account_id, 0, computed))

    for (transfer_id,) in conn.execute(TRANSFERS_WITHOUT_ENTRIES):
        found.append(("transfer_without_entries", "transfer", transfer_id, None, 0))

    for (entry_id,) in conn.execute(ENTRIES_WITHOUT_TRANSFER):
        found.append(("entry_without_transfer", "ledger_entry", entry_id, None, None))

    return debits, credits, found


def run_reconciliation(database_url: str | None = None) -> dict:
    started = datetime.now(timezone.utc)
    with psycopg.connect(database_url or settings.database_url, autocommit=True) as conn:
        try:
            with conn.transaction():  # BEGIN
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                try:
                    conn.execute(
                        "SELECT id FROM job_locks WHERE job_name = 'reconciliation' FOR UPDATE NOWAIT"
                    )
                except psycopg.errors.LockNotAvailable:
                    raise JobAlreadyRunning("reconciliation is already running") from None

                (run_id,) = conn.execute(
                    """INSERT INTO reconciliation_runs (started_at, status)
                       VALUES (%s, 'running') RETURNING id""",
                    (started,),
                ).fetchone()

                debits, credits, found = _run_checks(conn)

                with conn.cursor() as cur:
                    cur.executemany(
                        """INSERT INTO reconciliation_mismatches
                               (run_id, check_name, entity_type, entity_id, expected, actual)
                           VALUES (%s, %s, %s, %s, %s, %s)""",
                        [(run_id, *m) for m in found],
                    )
                status = "mismatches_found" if found else "passed"
                conn.execute(
                    """UPDATE reconciliation_runs
                          SET finished_at = clock_timestamp(), status = %s, checks_run = %s,
                              mismatch_count = %s, total_debits = %s, total_credits = %s
                        WHERE id = %s""",
                    (status, len(CHECKS), len(found), debits, credits, run_id),
                )
            # COMMIT (releases the job lock)
        except JobAlreadyRunning:
            raise
        except Exception as e:
            with conn.transaction():
                (run_id,) = conn.execute(
                    """INSERT INTO reconciliation_runs (started_at, finished_at, status, error)
                       VALUES (%s, clock_timestamp(), 'error', %s) RETURNING id""",
                    (started, repr(e)[:2000]),
                ).fetchone()
            raise

    return {
        "run_id": run_id,
        "status": status,
        "checks_run": len(CHECKS),
        "mismatch_count": len(found),
        "total_debits": debits,
        "total_credits": credits,
        "mismatches": [
            {"check": m[0], "entity_type": m[1], "entity_id": m[2], "expected": m[3], "actual": m[4]}
            for m in found
        ],
    }
