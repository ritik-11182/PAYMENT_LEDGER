"""Seed data: users, wallets and transfers with balanced ledger entries.

    python -m app.seed                       # 1,000 users, 2,000 wallets, 100,000 transfers
    python -m app.seed --users 10 --wallets 20 --transfers 500

Run on a freshly migrated database. Transfers are generated in Python (so every
wallet stays non-negative at every step), bulk-loaded with COPY into staging
tables, then inserted into the real tables in one transaction.
"""
import argparse
import random
import time
from datetime import datetime, timedelta, timezone

import psycopg

from app.config import settings

TOPUP_AMOUNT = 10_000_000  # ₹1,00,000 per wallet to start


def seed(conn: psycopg.Connection, users: int, wallets: int, transfers: int, rng_seed: int = 42) -> dict:
    rng = random.Random(rng_seed)
    started = time.monotonic()
    with conn.transaction():  # BEGIN ... COMMIT: all or nothing
        conn.execute("SELECT set_config('app.actor', 'seed', true)")
        cash_in, cash_out = (
            conn.execute("SELECT id FROM accounts WHERE kind = 'system' AND name = %s", (n,)).fetchone()[0]
            for n in ("cash_in", "cash_out")
        )
        tag = conn.execute("SELECT COALESCE(max(id), 0) FROM users").fetchone()[0]

        user_ids = [
            r[0] for r in conn.execute(
                """INSERT INTO users (name, email, phone, kyc_status)
                   SELECT 'Seed User ' || (%(tag)s + g),
                          'seed' || (%(tag)s + g) || '@example.com',
                          '+91' || lpad((%(tag)s + g)::text, 10, '0'),
                          'verified'
                     FROM generate_series(1, %(n)s) g
                   RETURNING id""",
                {"tag": tag, "n": users},
            ).fetchall()
        ]
        wallet_ids = [
            r[0] for r in conn.execute(
                """INSERT INTO accounts (kind, user_id, name, balance)
                   SELECT 'user_wallet', u.id, 'wallet_' || ((g - 1) / %(nu)s + 1), 0
                     FROM generate_series(1, %(nw)s) g
                     JOIN unnest(%(uids)s::bigint[]) WITH ORDINALITY AS u(id, ord)
                       ON u.ord = (g - 1) %% %(nu)s + 1
                   RETURNING id""",
                {"nu": users, "nw": wallets, "uids": user_ids},
            ).fetchall()
        ]

        # Reserve transfer ids so entries can reference them before the transfers exist.
        transfer_ids = [
            r[0] for r in conn.execute(
                "SELECT nextval(pg_get_serial_sequence('transfers', 'id')) FROM generate_series(1, %s)",
                (transfers,),
            ).fetchall()
        ]

        balance = {w: 0 for w in wallet_ids}
        t0 = datetime.now(timezone.utc) - timedelta(days=90)
        step = timedelta(days=90) / max(transfers, 1)
        transfer_rows, entry_rows = [], []

        for i, tid in enumerate(transfer_ids):
            ts = t0 + step * i
            if i < len(wallet_ids):  # every wallet starts with a top-up
                kind, src, dst, amount = "topup", cash_in, wallet_ids[i], TOPUP_AMOUNT
            else:
                src = rng.choice(wallet_ids)
                amount = rng.randint(100, 50_000)
                if balance[src] < amount:
                    kind, dst, src = "topup", src, cash_in
                elif rng.random() < 0.1 or len(wallet_ids) == 1:
                    kind, dst = "withdrawal", cash_out
                else:
                    kind, dst = "p2p", rng.choice(wallet_ids)
                    while dst == src:
                        dst = rng.choice(wallet_ids)
            if src in balance:
                balance[src] -= amount
            if dst in balance:
                balance[dst] += amount
            transfer_rows.append((tid, kind, amount, src, dst, ts))
            entry_rows.append((tid, src, "debit", amount, ts))
            entry_rows.append((tid, dst, "credit", amount, ts))

        conn.execute(
            """CREATE TEMP TABLE seed_transfers (id BIGINT, type TEXT, amount BIGINT,
                   from_account_id BIGINT, to_account_id BIGINT, created_at TIMESTAMPTZ) ON COMMIT DROP"""
        )
        conn.execute(
            """CREATE TEMP TABLE seed_entries (transfer_id BIGINT, account_id BIGINT, direction TEXT,
                   amount BIGINT, created_at TIMESTAMPTZ) ON COMMIT DROP"""
        )
        with conn.cursor() as cur:
            with cur.copy("COPY seed_transfers FROM STDIN") as copy:
                for row in transfer_rows:
                    copy.write_row(row)
            with cur.copy("COPY seed_entries FROM STDIN") as copy:
                for row in entry_rows:
                    copy.write_row(row)

        conn.execute(
            """INSERT INTO transfers (id, type, status, amount, from_account_id, to_account_id, created_at)
               OVERRIDING SYSTEM VALUE
               SELECT id, type, 'completed', amount, from_account_id, to_account_id, created_at
                 FROM seed_transfers ORDER BY id"""
        )
        conn.execute(
            """INSERT INTO ledger_entries (transfer_id, account_id, direction, amount, created_at)
               SELECT transfer_id, account_id, direction, amount, created_at
                 FROM seed_entries ORDER BY transfer_id, direction DESC"""
        )
        conn.execute(
            """UPDATE accounts a
                  SET balance = b.balance
                 FROM unnest(%s::bigint[], %s::bigint[]) AS b(id, balance)
                WHERE a.id = b.id""",
            (list(balance.keys()), list(balance.values())),
        )
    return {
        "users": len(user_ids),
        "wallets": len(wallet_ids),
        "transfers": len(transfer_rows),
        "ledger_entries": len(entry_rows),
        "seconds": round(time.monotonic() - started, 1),
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--users", type=int, default=1000)
    p.add_argument("--wallets", type=int, default=2000)
    p.add_argument("--transfers", type=int, default=100_000)
    args = p.parse_args()
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        print(seed(conn, args.users, args.wallets, args.transfers))


if __name__ == "__main__":
    main()
