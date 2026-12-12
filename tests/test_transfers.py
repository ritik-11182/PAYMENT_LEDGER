"""Transfers end to end: types, holds, reversals, audit log, constraints."""
import psycopg
import pytest

from app.config import settings
from conftest import balance, new_user, new_wallet, post, topup


def test_topup_transfer_withdraw_with_fee(client, db, monkeypatch):
    monkeypatch.setattr(settings, "withdrawal_fee_paise", 500)
    a = new_wallet(client, new_user(client))
    b = new_wallet(client, new_user(client))
    topup(client, a, 100_000)

    r = post(client, "/transfers", {"from_wallet_id": a, "to_wallet_id": b, "amount": 30_000, "note": "rent"})
    assert r.status_code == 201 and r.json()["status"] == "completed"

    w = post(client, f"/wallets/{a}/withdraw", {"amount": 20_000})
    assert w.status_code == 201, w.text
    fee_id = w.json()["fee_transfer_id"]
    (fee_type, fee_amount) = db.execute("SELECT type, amount FROM transfers WHERE id = %s", (fee_id,)).fetchone()
    assert (fee_type, fee_amount) == ("fee", 500)

    assert balance(client, a) == 100_000 - 30_000 - 20_000 - 500
    assert balance(client, b) == 30_000

    # withdrawal + fee must fit in the balance
    too_much = post(client, f"/wallets/{a}/withdraw", {"amount": 49_500})
    assert too_much.status_code == 422 and too_much.json()["code"] == "INSUFFICIENT_FUNDS"


def test_statement_newest_first_and_paginated(client):
    a = new_wallet(client, new_user(client))
    for amount in (100, 200, 300):
        topup(client, a, amount)
    page1 = client.get(f"/wallets/{a}/statement", params={"limit": 2}).json()
    page2 = client.get(f"/wallets/{a}/statement", params={"limit": 2, "offset": 2}).json()
    assert [e["amount"] for e in page1["entries"]] == [300, 200]
    assert [e["amount"] for e in page2["entries"]] == [100]
    assert page1["balance"] == 600


def test_large_transfer_is_held_until_released(client, db):
    a = new_wallet(client, new_user(client))
    b = new_wallet(client, new_user(client))
    for _ in range(2):
        topup(client, a, 4_000_000)

    r = post(client, "/transfers", {"from_wallet_id": a, "to_wallet_id": b, "amount": 5_000_000})
    held = r.json()
    assert r.status_code == 201 and held["status"] == "held"
    assert "large_amount" in held["risk_flags"]
    assert balance(client, a) == 8_000_000 and balance(client, b) == 0  # no money moved
    (entries,) = db.execute("SELECT count(*) FROM ledger_entries WHERE transfer_id = %s", (held["id"],)).fetchone()
    assert entries == 0

    released = post(client, f"/admin/transfers/{held['id']}/release", admin="alice")
    assert released.status_code == 200 and released.json()["status"] == "completed"
    assert balance(client, a) == 3_000_000 and balance(client, b) == 5_000_000

    again = post(client, f"/admin/transfers/{held['id']}/release", admin="alice")
    assert again.status_code == 409

    audit = db.execute(
        "SELECT old_status, new_status, changed_by FROM transfer_status_changes WHERE transfer_id = %s ORDER BY id",
        (held["id"],),
    ).fetchall()
    assert audit == [(None, "held", f"user:{db.execute('SELECT user_id FROM accounts WHERE id=%s', (a,)).fetchone()[0]}"),
                     ("held", "completed", "admin:alice")]


def test_held_transfer_can_be_rejected(client):
    a = new_wallet(client, new_user(client))
    b = new_wallet(client, new_user(client))
    for _ in range(2):
        topup(client, a, 4_000_000)
    held = post(client, "/transfers", {"from_wallet_id": a, "to_wallet_id": b, "amount": 6_000_000}).json()
    rejected = post(client, f"/admin/transfers/{held['id']}/reject", admin="bob")
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
    assert balance(client, a) == 8_000_000


def test_reversal_points_to_original_and_restores_balances(client, db):
    a = new_wallet(client, new_user(client))
    b = new_wallet(client, new_user(client))
    topup(client, a, 10_000)
    t = post(client, "/transfers", {"from_wallet_id": a, "to_wallet_id": b, "amount": 4_000}).json()

    r = post(client, f"/admin/transfers/{t['id']}/reverse", admin="carol")
    assert r.status_code == 201, r.text
    assert r.json()["type"] == "reversal" and r.json()["reverses_transfer_id"] == t["id"]
    assert balance(client, a) == 10_000 and balance(client, b) == 0
    (status,) = db.execute("SELECT status FROM transfers WHERE id = %s", (t["id"],)).fetchone()
    assert status == "reversed"

    twice = post(client, f"/admin/transfers/{t['id']}/reverse", admin="carol")
    assert twice.status_code == 409


def test_ledger_entries_cannot_be_updated_or_deleted(db):
    with pytest.raises(psycopg.errors.RestrictViolation):
        db.execute("UPDATE ledger_entries SET amount = amount + 1 WHERE id = (SELECT min(id) FROM ledger_entries)")
    with pytest.raises(psycopg.errors.RestrictViolation):
        db.execute("DELETE FROM ledger_entries WHERE id = (SELECT min(id) FROM ledger_entries)")


def test_wallet_balance_cannot_go_negative_in_the_database(client, db):
    a = new_wallet(client, new_user(client))
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("UPDATE accounts SET balance = -1 WHERE id = %s", (a,))


def test_unbalanced_transfer_cannot_commit(client, db):
    a = new_wallet(client, new_user(client))
    with pytest.raises(psycopg.errors.CheckViolation):
        with db.transaction():
            (tid,) = db.execute(
                """INSERT INTO transfers (type, status, amount, from_account_id, to_account_id)
                   SELECT 'topup', 'completed', 100, id, %s FROM accounts WHERE name = 'cash_in'
                   RETURNING id""",
                (a,),
            ).fetchone()
            db.execute(
                "INSERT INTO ledger_entries (transfer_id, account_id, direction, amount) VALUES (%s, %s, 'credit', 100)",
                (tid, a),
            )


def test_error_shape(client):
    r = client.get("/wallets/999999999/balance")
    assert r.status_code == 404
    assert set(r.json()) == {"code", "message", "request_id"}
    bad = post(client, "/transfers", {"from_wallet_id": 1, "to_wallet_id": 2, "amount": 10.5})
    assert bad.status_code == 400 and bad.json()["code"] == "VALIDATION_ERROR"
