"""Milestone 2, step 2: break it first.

A naive transfer -- read the balance, check it in Python, write the new balance
computed in Python -- with NO row locks. Fire 100 parallel ₹10 transfers at a
wallet holding ₹500 and see what happens.

    DATABASE_URL=... python -m scripts.break_it
"""
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg

from app.config import settings

START, AMOUNT, REQUESTS = 50_000, 1_000, 100


def unsafe_transfer(src: int, dst: int) -> bool:
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        with conn.transaction():  # READ COMMITTED, no FOR UPDATE anywhere
            (src_balance,) = conn.execute("SELECT balance FROM accounts WHERE id = %s", (src,)).fetchone()
            if src_balance < AMOUNT:  # check in code
                return False
            (dst_balance,) = conn.execute("SELECT balance FROM accounts WHERE id = %s", (dst,)).fetchone()
            time.sleep(0.005)  # the "work" an app does between read and write
            (tid,) = conn.execute(
                """INSERT INTO transfers (type, status, amount, from_account_id, to_account_id)
                   VALUES ('p2p', 'completed', %s, %s, %s) RETURNING id""",
                (AMOUNT, src, dst),
            ).fetchone()
            conn.execute(
                """INSERT INTO ledger_entries (transfer_id, account_id, direction, amount)
                   VALUES (%s, %s, 'debit', %s), (%s, %s, 'credit', %s)""",
                (tid, src, AMOUNT, tid, dst, AMOUNT),
            )
            # write back values computed in code from a stale read
            conn.execute("UPDATE accounts SET balance = %s WHERE id = %s", (src_balance - AMOUNT, src))
            conn.execute("UPDATE accounts SET balance = %s WHERE id = %s", (dst_balance + AMOUNT, dst))
    return True


def main() -> None:
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        with conn.transaction():
            ids = []
            for name in ("break-src", "break-dst"):
                n = uuid.uuid4().int % 10**10
                (uid,) = conn.execute(
                    "INSERT INTO users (name, email, phone) VALUES (%s, %s, %s) RETURNING id",
                    (name, f"{name}-{n}@example.com", f"+91{n:010d}"),
                ).fetchone()
                (wid,) = conn.execute(
                    "INSERT INTO accounts (kind, user_id, name, balance) VALUES ('user_wallet', %s, 'main', 0) RETURNING id",
                    (uid,),
                ).fetchone()
                ids.append(wid)
            src, dst = ids
            (cash_in,) = conn.execute("SELECT id FROM accounts WHERE name = 'cash_in'").fetchone()
            (tid,) = conn.execute(
                """INSERT INTO transfers (type, status, amount, from_account_id, to_account_id)
                   VALUES ('topup', 'completed', %s, %s, %s) RETURNING id""",
                (START, cash_in, src),
            ).fetchone()
            conn.execute(
                """INSERT INTO ledger_entries (transfer_id, account_id, direction, amount)
                   VALUES (%s, %s, 'debit', %s), (%s, %s, 'credit', %s)""",
                (tid, cash_in, START, tid, src, START),
            )
            conn.execute("UPDATE accounts SET balance = %s WHERE id = %s", (START, src))

    with ThreadPoolExecutor(max_workers=40) as pool:
        results = list(pool.map(lambda _: unsafe_transfer(src, dst), range(REQUESTS)))

    with psycopg.connect(settings.database_url) as conn:
        def stored(a):
            return conn.execute("SELECT balance FROM accounts WHERE id = %s", (a,)).fetchone()[0]

        def computed(a):
            return conn.execute(
                """SELECT SUM(CASE WHEN direction = 'credit' THEN amount ELSE -amount END)
                     FROM ledger_entries WHERE account_id = %s""",
                (a,),
            ).fetchone()[0]

        print(f"start balance            : {START} paise (₹{START // 100})")
        print(f"requests                 : {REQUESTS} x {AMOUNT} paise")
        print(f"succeeded                : {sum(results)}   (correct answer: {START // AMOUNT})")
        print(f"source stored balance    : {stored(src)}")
        print(f"source ledger balance    : {computed(src)}   <- negative = overdraft")
        print(f"dest   stored balance    : {stored(dst)}")
        print(f"dest   ledger balance    : {computed(dst)}   <- differs from stored = lost updates")


if __name__ == "__main__":
    main()
