"""EXPLAIN ANALYZE for every reconciliation check and for statement pagination.

Prepare a large ledger first (≈1.2M entries), e.g.:
    python -m app.seed --users 1000 --wallets 2000 --transfers 500000   # 1,000,000 entries
    python -m app.seed --users 1 --wallets 1 --transfers 120000         # one very busy wallet
then:
    python -m scripts.explain_analyze
"""
import psycopg

from app.config import settings
from app.reconciliation import CHECKS

STATEMENT_OFFSET = """
SELECT e.id, e.transfer_id, e.direction, e.amount, e.created_at
  FROM ledger_entries e
 WHERE e.account_id = %(wallet)s
 ORDER BY e.created_at DESC, e.id DESC
 LIMIT 20 OFFSET 100000"""

# Cursor ("keyset") pagination: continue after the last row of the previous page.
STATEMENT_CURSOR = """
SELECT e.id, e.transfer_id, e.direction, e.amount, e.created_at
  FROM ledger_entries e
 WHERE e.account_id = %(wallet)s
   AND (e.created_at, e.id) < (%(after_ts)s, %(after_id)s)
 ORDER BY e.created_at DESC, e.id DESC
 LIMIT 20"""


def explain(conn, title, sql, params=None):
    print(f"\n===== {title} =====")
    for (line,) in conn.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql, params):
        print(line)


def main() -> None:
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        conn.execute("ANALYZE")
        (entries,) = conn.execute("SELECT count(*) FROM ledger_entries").fetchone()
        print(f"ledger_entries: {entries} rows")

        for name, sql in CHECKS.items():
            explain(conn, f"check: {name}", sql)

        wallet, n = conn.execute(
            """SELECT account_id, count(*) FROM ledger_entries e JOIN accounts a ON a.id = e.account_id
                WHERE a.kind = 'user_wallet' GROUP BY account_id ORDER BY count(*) DESC LIMIT 1"""
        ).fetchone()
        print(f"\nbusiest wallet: {wallet} with {n} entries")
        explain(conn, "statement: LIMIT 20 OFFSET 100000", STATEMENT_OFFSET, {"wallet": wallet})

        # The cursor for the same page is the 100000th row of the previous pages.
        after_ts, after_id = conn.execute(
            """SELECT created_at, id FROM ledger_entries WHERE account_id = %s
                ORDER BY created_at DESC, id DESC OFFSET 99999 LIMIT 1""",
            (wallet,),
        ).fetchone()
        explain(conn, "statement: cursor (created_at, id) < (...) LIMIT 20", STATEMENT_CURSOR,
                {"wallet": wallet, "after_ts": after_ts, "after_id": after_id})


if __name__ == "__main__":
    main()
