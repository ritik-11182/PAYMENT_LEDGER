"""Acceptance test: the stampede.

₹500 in one wallet, 100 concurrent ₹10 transfers out of it. Run 20 times.
"""
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import balance, new_user, new_wallet, post, topup

RUNS = 20
REQUESTS = 100
START = 50_000   # ₹500 in paise
AMOUNT = 1_000   # ₹10 in paise


@pytest.mark.parametrize("run", range(RUNS))
def test_stampede(client, db, run):
    src = new_wallet(client, new_user(client))
    dst = new_wallet(client, new_user(client))
    topup(client, src, START)

    def send(_):
        return post(client, "/transfers", {"from_wallet_id": src, "to_wallet_id": dst, "amount": AMOUNT})

    with ThreadPoolExecutor(max_workers=REQUESTS) as pool:
        responses = list(pool.map(send, range(REQUESTS)))

    ok = [r for r in responses if r.status_code == 201]
    rejected = [r for r in responses if r.status_code == 422]
    assert all(r.json()["status"] == "completed" for r in ok)
    assert all(r.json()["code"] == "INSUFFICIENT_FUNDS" for r in rejected)

    # exactly 50 transfers succeed
    assert len(ok) == START // AMOUNT == 50
    assert len(rejected) == REQUESTS - 50

    # the wallet ends at ₹0 ...
    assert balance(client, src) == 0
    assert balance(client, dst) == START

    # ... and was never negative: replay its entries in insertion order
    (min_running,) = db.execute(
        """SELECT min(running) FROM (
               SELECT SUM(CASE WHEN direction = 'credit' THEN amount ELSE -amount END)
                      OVER (ORDER BY id) AS running
                 FROM ledger_entries WHERE account_id = %s) r""",
        (src,),
    ).fetchone()
    assert min_running >= 0

    # total debits equal total credits
    debits, credits = db.execute(
        """SELECT SUM(amount) FILTER (WHERE direction = 'debit'),
                  SUM(amount) FILTER (WHERE direction = 'credit')
             FROM ledger_entries"""
    ).fetchone()
    assert debits == credits
