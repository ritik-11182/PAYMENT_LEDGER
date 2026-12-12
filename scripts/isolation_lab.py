"""Milestone 2, step 1: the two-session isolation lab, scripted.

Runs the exact statements from docs/isolation.md on two connections (A and B)
and prints every statement with its result, so the doc can be reproduced:

    DATABASE_URL=... python -m scripts.isolation_lab
"""
import uuid

import psycopg

from app.config import settings


def show(session: str, conn: psycopg.Connection, sql: str, params=None):
    print(f"{session}=> {sql}")
    try:
        cur = conn.execute(sql, params)
        if cur.description:
            rows = cur.fetchall()
            print("   " + " | ".join(d.name for d in cur.description))
            for r in rows:
                print("   " + " | ".join(str(v) for v in r))
        else:
            print(f"   {cur.statusmessage}")
    except psycopg.Error as e:
        print(f"   ERROR:  {e.diag.message_primary}  (SQLSTATE {e.sqlstate})")
        if e.diag.message_detail:
            print(f"   DETAIL: {e.diag.message_detail}")
        if e.diag.message_hint:
            print(f"   HINT:   {e.diag.message_hint}")


def setup(conn) -> tuple[int, int, int]:
    n = uuid.uuid4().int % 10**10
    (uid,) = conn.execute(
        "INSERT INTO users (name, email, phone) VALUES ('Asha', %s, %s) RETURNING id",
        (f"lab{n}@example.com", f"+91{n:010d}"),
    ).fetchone()
    w1, w2 = (
        conn.execute(
            "INSERT INTO accounts (kind, user_id, name, balance) VALUES ('user_wallet', %s, %s, 50000) RETURNING id",
            (uid, name),
        ).fetchone()[0]
        for name in ("main", "savings")
    )
    return uid, w1, w2


def main() -> None:
    a = psycopg.connect(settings.database_url, autocommit=True)
    b = psycopg.connect(settings.database_url, autocommit=True)
    uid, w1, w2 = setup(b)
    print(f"-- setup: user {uid}, wallets {w1} (main) and {w2} (savings), 50000 paise each\n")

    print("=== Case 1: READ COMMITTED ===")
    show("A", a, "BEGIN ISOLATION LEVEL READ COMMITTED")
    show("A", a, f"SELECT balance FROM accounts WHERE id = {w1}")
    show("B", b, f"UPDATE accounts SET balance = balance + 100 WHERE id = {w1}")
    show("A", a, f"SELECT balance FROM accounts WHERE id = {w1}")
    show("A", a, "COMMIT")
    print()

    print("=== Case 2: REPEATABLE READ ===")
    show("A", a, "BEGIN ISOLATION LEVEL REPEATABLE READ")
    show("A", a, f"SELECT balance FROM accounts WHERE id = {w1}")
    show("B", b, f"UPDATE accounts SET balance = balance + 100 WHERE id = {w1}")
    show("A", a, f"SELECT balance FROM accounts WHERE id = {w1}")
    show("A", a, f"UPDATE accounts SET balance = balance - 10 WHERE id = {w1}")
    show("A", a, "ROLLBACK")
    print()

    print("=== Case 3: SERIALIZABLE (write skew) ===")
    print("-- rule: the user's two wallets together must keep at least 50000 paise")
    show("A", a, "BEGIN ISOLATION LEVEL SERIALIZABLE")
    show("B", b, "BEGIN ISOLATION LEVEL SERIALIZABLE")
    show("A", a, f"SELECT sum(balance) FROM accounts WHERE user_id = {uid}")
    show("B", b, f"SELECT sum(balance) FROM accounts WHERE user_id = {uid}")
    show("A", a, f"UPDATE accounts SET balance = balance - 50000 WHERE id = {w1}")
    show("B", b, f"UPDATE accounts SET balance = balance - 50000 WHERE id = {w2}")
    show("A", a, "COMMIT")
    show("B", b, "COMMIT")
    show("B", b, f"SELECT id, balance FROM accounts WHERE user_id = {uid} ORDER BY id")
    print()

    print("=== Case 4: REPEATABLE READ with a join ===")
    show("A", a, "BEGIN ISOLATION LEVEL REPEATABLE READ")
    join = (f"SELECT u.name, a.name AS wallet, a.balance FROM accounts a "
            f"JOIN users u ON u.id = a.user_id WHERE u.id = {uid} ORDER BY a.id")
    show("A", a, join)
    show("B", b, f"UPDATE users SET name = 'Asha Rao' WHERE id = {uid}")
    show("B", b, f"UPDATE accounts SET balance = balance + 999 WHERE id = {w2}")
    show("A", a, join)
    show("A", a, "COMMIT")
    show("A", a, join)

    a.close()
    b.close()


if __name__ == "__main__":
    main()
