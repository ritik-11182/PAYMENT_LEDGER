"""Acceptance test: the nightly reconciliation finds exactly the corruption we inject."""
import psycopg
import pytest

from app.reconciliation import JobAlreadyRunning, run_reconciliation
from app.seed import seed
from conftest import create_database, post


@pytest.fixture(scope="module")
def recon_url():
    url = create_database("wallet_recon_test")
    with psycopg.connect(url, autocommit=True) as conn:
        result = seed(conn, users=200, wallets=400, transfers=10_000)
    assert result["transfers"] == 10_000
    return url


def _mismatches(url, run_id):
    with psycopg.connect(url) as conn:
        return sorted(
            conn.execute(
                """SELECT check_name, entity_type, entity_id, expected, actual
                     FROM reconciliation_mismatches WHERE run_id = %s""",
                (run_id,),
            ).fetchall(),
            key=str,
        )


def test_clean_books_pass(recon_url):
    result = run_reconciliation(recon_url)
    assert result["status"] == "passed"
    assert result["mismatch_count"] == 0
    assert result["total_debits"] == result["total_credits"]


def test_reports_exactly_the_three_corruptions(recon_url):
    with psycopg.connect(recon_url, autocommit=True) as conn:
        with conn.transaction():
            # Entries are append-only; a deliberate corruption has to switch that off.
            conn.execute("ALTER TABLE ledger_entries DISABLE TRIGGER ledger_entries_append_only")

            # 1. change one entry's amount (the cash-in debit of a top-up)
            entry_id, changed_transfer, old_amount = conn.execute(
                """SELECT e.id, e.transfer_id, e.amount FROM ledger_entries e
                     JOIN transfers t ON t.id = e.transfer_id
                    WHERE t.type = 'topup' AND e.direction = 'debit'
                    ORDER BY e.id DESC LIMIT 1"""
            ).fetchone()
            conn.execute("UPDATE ledger_entries SET amount = amount + 777 WHERE id = %s", (entry_id,))

            # 2. delete one credit (the cash-out credit of a withdrawal)
            credit_id, deleted_transfer, deleted_amount = conn.execute(
                """SELECT e.id, e.transfer_id, e.amount FROM ledger_entries e
                     JOIN transfers t ON t.id = e.transfer_id
                    WHERE t.type = 'withdrawal' AND e.direction = 'credit'
                    ORDER BY e.id DESC LIMIT 1"""
            ).fetchone()
            conn.execute("DELETE FROM ledger_entries WHERE id = %s", (credit_id,))

            conn.execute("ALTER TABLE ledger_entries ENABLE TRIGGER ledger_entries_append_only")

            # 3. change one stored balance
            wallet_id, stored = conn.execute(
                "SELECT id, balance FROM accounts WHERE kind = 'user_wallet' ORDER BY id LIMIT 1"
            ).fetchone()
            conn.execute("UPDATE accounts SET balance = balance + 100 WHERE id = %s", (wallet_id,))

    result = run_reconciliation(recon_url)

    assert result["status"] == "mismatches_found"
    assert result["total_debits"] - result["total_credits"] == 777 + deleted_amount
    assert _mismatches(recon_url, result["run_id"]) == sorted(
        [
            ("transfer_balance", "transfer", changed_transfer, old_amount + 777, old_amount),
            ("transfer_balance", "transfer", deleted_transfer, deleted_amount, 0),
            ("stored_balance", "account", wallet_id, stored, stored + 100),
        ],
        key=str,
    )
    assert result["mismatch_count"] == 3


def test_only_one_run_at_a_time(recon_url):
    with psycopg.connect(recon_url, autocommit=True) as holder:
        with holder.transaction():
            holder.execute("SELECT id FROM job_locks WHERE job_name = 'reconciliation' FOR UPDATE")
            with pytest.raises(JobAlreadyRunning):
                run_reconciliation(recon_url)


def test_manual_run_endpoint(client):
    r = post(client, "/admin/reconciliation/run", admin="ops")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "passed"
