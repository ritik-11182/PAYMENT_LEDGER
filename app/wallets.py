"""Users, wallets, balance and statement."""
import psycopg

from app.errors import ApiError, not_found


def create_user(conn: psycopg.Connection, name: str, email: str, phone: str) -> dict:
    try:
        with conn.transaction():  # SAVEPOINT, so a duplicate doesn't abort the outer transaction
            row = conn.execute(
                """INSERT INTO users (name, email, phone) VALUES (%s, %s, %s)
                   RETURNING id, name, email, phone, kyc_status, created_at""",
                (name, email, phone),
            ).fetchone()
    except psycopg.errors.UniqueViolation:
        raise ApiError(409, "USER_EXISTS", "A user with this email or phone already exists") from None
    return {
        "id": row[0], "name": row[1], "email": row[2], "phone": row[3],
        "kyc_status": row[4], "created_at": row[5].isoformat(),
    }


def user_exists(conn: psycopg.Connection, user_id: int) -> bool:
    return conn.execute("SELECT 1 FROM users WHERE id = %s", (user_id,)).fetchone() is not None


def create_wallet(conn: psycopg.Connection, user_id: int, name: str) -> dict:
    try:
        with conn.transaction():  # SAVEPOINT
            row = conn.execute(
                """INSERT INTO accounts (kind, user_id, name, balance)
                   VALUES ('user_wallet', %s, %s, 0)
                   RETURNING id, user_id, name, currency, balance, created_at""",
                (user_id, name),
            ).fetchone()
    except psycopg.errors.UniqueViolation:
        raise ApiError(409, "WALLET_EXISTS", f"User {user_id} already has a wallet named {name!r}") from None
    return {
        "id": row[0], "user_id": row[1], "name": row[2], "currency": row[3],
        "balance": row[4], "created_at": row[5].isoformat(),
    }


def balance(conn: psycopg.Connection, wallet_id: int) -> dict:
    row = conn.execute(
        "SELECT id, currency, balance FROM accounts WHERE id = %s AND kind = 'user_wallet'",
        (wallet_id,),
    ).fetchone()
    if row is None:
        raise not_found(f"Wallet {wallet_id}")
    return {"wallet_id": row[0], "currency": row[1], "balance": row[2]}


def statement(conn: psycopg.Connection, wallet_id: int, limit: int, offset: int) -> dict:
    """Newest first. Uses ledger_entries_account_created (account_id, created_at DESC, id DESC)."""
    info = balance(conn, wallet_id)
    rows = conn.execute(
        """SELECT e.id, e.transfer_id, t.type, e.direction, e.amount, e.created_at, t.note,
                  CASE WHEN e.direction = 'debit' THEN t.to_account_id ELSE t.from_account_id END
             FROM ledger_entries e
             JOIN transfers t ON t.id = e.transfer_id
            WHERE e.account_id = %s
            ORDER BY e.created_at DESC, e.id DESC
            LIMIT %s OFFSET %s""",
        (wallet_id, limit, offset),
    ).fetchall()
    return {
        **info,
        "limit": limit,
        "offset": offset,
        "entries": [
            {
                "id": r[0], "transfer_id": r[1], "transfer_type": r[2], "direction": r[3],
                "amount": r[4], "created_at": r[5].isoformat(), "note": r[6],
                "counterparty_account_id": r[7],
            }
            for r in rows
        ],
    }
