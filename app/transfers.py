"""The money path.

Every function here runs inside a transaction the caller opened (see
idempotency.run_idempotent: BEGIN ... COMMIT, READ COMMITTED). The rules:

  1. Lock the user-wallet rows with SELECT ... FOR UPDATE, one by one, in
     ascending account id order. Same order everywhere = no deadlocks.
     System accounts store no balance, so they are never locked (no hot row).
  2. Re-read the balance while holding the lock; reject if it is not enough.
  3. Run the fraud rules (still holding the locks).
  4. Insert the transfer and its balanced ledger entries, update stored balances.
  5. The caller commits. Any exception before that rolls everything back.
"""
from dataclasses import dataclass

import psycopg

from app import fraud
from app.config import settings
from app.errors import ApiError, not_found


@dataclass
class Account:
    id: int
    kind: str
    user_id: int | None

    @property
    def is_wallet(self) -> bool:
        return self.kind == "user_wallet"


def get_account(conn: psycopg.Connection, account_id: int) -> Account | None:
    row = conn.execute(
        "SELECT id, kind, user_id FROM accounts WHERE id = %s", (account_id,)
    ).fetchone()
    return Account(*row) if row else None


def get_wallet(conn: psycopg.Connection, wallet_id: int) -> Account:
    acct = get_account(conn, wallet_id)
    if acct is None or not acct.is_wallet:
        raise not_found(f"Wallet {wallet_id}")
    return acct


def system_account(conn: psycopg.Connection, name: str) -> Account:
    row = conn.execute(
        "SELECT id, kind, user_id FROM accounts WHERE kind = 'system' AND name = %s", (name,)
    ).fetchone()
    return Account(*row)


def set_actor(conn: psycopg.Connection, actor: str) -> None:
    """Who is making this change; read by the transfers_status_audit trigger."""
    conn.execute("SELECT set_config('app.actor', %s, true)", (actor,))


def lock_wallets(conn: psycopg.Connection, wallet_ids: set[int]) -> dict[int, int]:
    """SELECT ... FOR UPDATE each wallet row in ascending id order. Returns id -> balance."""
    balances: dict[int, int] = {}
    for wallet_id in sorted(wallet_ids):
        (balance,) = conn.execute(
            "SELECT balance FROM accounts WHERE id = %s FOR UPDATE", (wallet_id,)
        ).fetchone()
        balances[wallet_id] = balance
    return balances


def _insert_transfer(conn, *, transfer_type, status, amount, from_id, to_id, note, reverses=None) -> int:
    (transfer_id,) = conn.execute(
        """INSERT INTO transfers (type, status, amount, from_account_id, to_account_id, note,
                                  reverses_transfer_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           RETURNING id""",
        (transfer_type, status, amount, from_id, to_id, note, reverses),
    ).fetchone()
    return transfer_id


def _post_entries(conn, transfer_id: int, lines: list[tuple[int, str, int]], wallet_ids: set[int]) -> None:
    """Insert ledger lines and move stored balances of user wallets.
    The deferred trigger ledger_entries_transfer_balanced re-checks debits = credits at COMMIT."""
    for account_id, direction, amount in lines:
        conn.execute(
            """INSERT INTO ledger_entries (transfer_id, account_id, direction, amount)
               VALUES (%s, %s, %s, %s)""",
            (transfer_id, account_id, direction, amount),
        )
        if account_id in wallet_ids:
            delta = amount if direction == "credit" else -amount
            # CHECK (balance >= 0) is the last line of defence if the code above is wrong.
            conn.execute(
                "UPDATE accounts SET balance = balance + %s WHERE id = %s", (delta, account_id)
            )


def _withdrawal_fee(transfer_type: str) -> int:
    return settings.withdrawal_fee_paise if transfer_type == "withdrawal" else 0


def _post_transfer(conn, *, transfer_id, transfer_type, src: Account, dst: Account, amount, wallet_ids) -> int | None:
    """Write the entries of a transfer (and its fee, for withdrawals). Returns fee transfer id."""
    _post_entries(conn, transfer_id, [(src.id, "debit", amount), (dst.id, "credit", amount)], wallet_ids)

    fee = _withdrawal_fee(transfer_type)
    if fee == 0:
        return None
    fee_account = system_account(conn, "fee_revenue")
    fee_id = _insert_transfer(
        conn, transfer_type="fee", status="completed", amount=fee, from_id=src.id,
        to_id=fee_account.id, note=f"Fee for transfer {transfer_id}",
    )
    _post_entries(conn, fee_id, [(src.id, "debit", fee), (fee_account.id, "credit", fee)], wallet_ids)
    return fee_id


def _require_funds(balances: dict[int, int], src: Account, needed: int) -> None:
    if src.is_wallet and balances[src.id] < needed:
        raise ApiError(
            422, "INSUFFICIENT_FUNDS",
            f"Wallet {src.id} has {balances[src.id]} paise, needs {needed} paise",
        )


def create_transfer(
    conn: psycopg.Connection,
    *,
    transfer_type: str,
    src: Account,
    dst: Account,
    amount: int,
    note: str | None,
    actor: str,
) -> dict:
    """Top-up, peer transfer or withdrawal."""
    set_actor(conn, actor)
    wallet_ids = {a.id for a in (src, dst) if a.is_wallet}

    # 1 + 2: lock in ascending id order, then check the balance we now hold.
    balances = lock_wallets(conn, wallet_ids)
    _require_funds(balances, src, amount + _withdrawal_fee(transfer_type))

    # 3: fraud rules, inside the same transaction.
    hits = fraud.evaluate(
        conn, transfer_type=transfer_type, from_account_id=src.id, from_is_wallet=src.is_wallet,
        to_account_id=dst.id, amount=amount,
    )
    status = "held" if any(h.action == "hold" for h in hits) else "completed"

    # 4: the transfer, and (unless held) its entries and balance updates.
    transfer_id = _insert_transfer(
        conn, transfer_type=transfer_type, status=status, amount=amount,
        from_id=src.id, to_id=dst.id, note=note,
    )
    fee_id = None
    if status == "completed":
        fee_id = _post_transfer(
            conn, transfer_id=transfer_id, transfer_type=transfer_type, src=src, dst=dst,
            amount=amount, wallet_ids=wallet_ids,
        )
    for h in hits:
        conn.execute(
            "INSERT INTO risk_flags (transfer_id, rule_id, action) VALUES (%s, %s, %s)",
            (transfer_id, h.rule_id, h.action),
        )
    return transfer_view(conn, transfer_id, fee_transfer_id=fee_id)


def _lock_transfer(conn, transfer_id: int):
    row = conn.execute(
        """SELECT id, type, status, amount, from_account_id, to_account_id
             FROM transfers WHERE id = %s FOR UPDATE""",
        (transfer_id,),
    ).fetchone()
    if row is None:
        raise not_found(f"Transfer {transfer_id}")
    return row


def release_held(conn: psycopg.Connection, transfer_id: int, actor: str) -> dict:
    """Admin releases a held transfer: only now does money move."""
    set_actor(conn, actor)
    _, transfer_type, status, amount, from_id, to_id = _lock_transfer(conn, transfer_id)
    if status != "held":
        raise ApiError(409, "INVALID_TRANSFER_STATE", f"Transfer {transfer_id} is {status}, not held")

    src, dst = get_account(conn, from_id), get_account(conn, to_id)
    wallet_ids = {a.id for a in (src, dst) if a.is_wallet}
    balances = lock_wallets(conn, wallet_ids)
    _require_funds(balances, src, amount + _withdrawal_fee(transfer_type))

    conn.execute("UPDATE transfers SET status = 'completed' WHERE id = %s", (transfer_id,))
    fee_id = _post_transfer(
        conn, transfer_id=transfer_id, transfer_type=transfer_type, src=src, dst=dst,
        amount=amount, wallet_ids=wallet_ids,
    )
    return transfer_view(conn, transfer_id, fee_transfer_id=fee_id)


def reject_held(conn: psycopg.Connection, transfer_id: int, actor: str) -> dict:
    set_actor(conn, actor)
    _, _, status, *_ = _lock_transfer(conn, transfer_id)
    if status != "held":
        raise ApiError(409, "INVALID_TRANSFER_STATE", f"Transfer {transfer_id} is {status}, not held")
    conn.execute("UPDATE transfers SET status = 'rejected' WHERE id = %s", (transfer_id,))
    return transfer_view(conn, transfer_id)


def reverse_transfer(conn: psycopg.Connection, transfer_id: int, actor: str) -> dict:
    """Fix a mistake with a new 'reversal' transfer whose entries mirror the original's."""
    set_actor(conn, actor)
    _, transfer_type, status, amount, from_id, to_id = _lock_transfer(conn, transfer_id)
    if status != "completed" or transfer_type == "reversal":
        raise ApiError(
            409, "INVALID_TRANSFER_STATE",
            f"Transfer {transfer_id} ({transfer_type}, {status}) cannot be reversed",
        )

    original = conn.execute(
        "SELECT account_id, direction, amount FROM ledger_entries WHERE transfer_id = %s ORDER BY id",
        (transfer_id,),
    ).fetchall()
    mirrored = [(acc, "credit" if d == "debit" else "debit", amt) for acc, d, amt in original]

    wallet_ids = {
        acc for (acc,) in conn.execute(
            "SELECT id FROM accounts WHERE id = ANY(%s) AND kind = 'user_wallet'",
            ([acc for acc, _, _ in mirrored],),
        )
    }
    balances = lock_wallets(conn, wallet_ids)
    for wallet_id in wallet_ids:
        change = sum(amt if d == "credit" else -amt for acc, d, amt in mirrored if acc == wallet_id)
        if balances[wallet_id] + change < 0:
            raise ApiError(
                422, "INSUFFICIENT_FUNDS",
                f"Wallet {wallet_id} has {balances[wallet_id]} paise, reversal needs {-change}",
            )

    reversal_id = _insert_transfer(
        conn, transfer_type="reversal", status="completed", amount=amount, from_id=to_id,
        to_id=from_id, note=f"Reversal of transfer {transfer_id}", reverses=transfer_id,
    )
    _post_entries(conn, reversal_id, mirrored, wallet_ids)
    conn.execute("UPDATE transfers SET status = 'reversed' WHERE id = %s", (transfer_id,))
    return transfer_view(conn, reversal_id)


def transfer_view(conn: psycopg.Connection, transfer_id: int, fee_transfer_id: int | None = None) -> dict:
    row = conn.execute(
        """SELECT t.id, t.type, t.status, t.amount, t.from_account_id, t.to_account_id,
                  t.reverses_transfer_id, t.note, t.created_at,
                  COALESCE(array_agg(r.code ORDER BY r.id) FILTER (WHERE r.id IS NOT NULL), '{}')
             FROM transfers t
             LEFT JOIN risk_flags f ON f.transfer_id = t.id
             LEFT JOIN risk_rules r ON r.id = f.rule_id
            WHERE t.id = %s
            GROUP BY t.id""",
        (transfer_id,),
    ).fetchone()
    view = {
        "id": row[0], "type": row[1], "status": row[2], "amount": row[3],
        "from_account_id": row[4], "to_account_id": row[5], "reverses_transfer_id": row[6],
        "note": row[7], "created_at": row[8].isoformat(), "risk_flags": list(row[9]),
    }
    if fee_transfer_id is not None:
        view["fee_transfer_id"] = fee_transfer_id
    return view
