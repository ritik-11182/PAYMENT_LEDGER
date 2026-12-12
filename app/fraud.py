"""Fraud rules. Every rule is a query that runs INSIDE the transfer transaction,
after the wallet rows are locked and before commit. Thresholds come from risk_rules.

Rule             Action  Query / index
large_amount     hold    no query (compares the amount)
velocity         flag    COUNT(*) on transfers_from_account_created (from_account_id, created_at)
new_payee_large  flag    EXISTS  on transfers_from_to (from_account_id, to_account_id)

Top-ups are checked too (large_amount). velocity and new_payee_large only make
sense when money leaves a user wallet, so they are skipped when the source is a
system account. Fee and reversal transfers are created by the platform/admins
and are not checked.
"""
from dataclasses import dataclass

import psycopg

CHECKED_TYPES = ("topup", "p2p", "withdrawal")

VELOCITY_SQL = """
SELECT count(*)
  FROM transfers
 WHERE from_account_id = %s
   AND created_at > now() - make_interval(secs => %s)"""

NEW_PAYEE_SQL = """
SELECT EXISTS (SELECT 1
                 FROM transfers
                WHERE from_account_id = %s
                  AND to_account_id = %s)"""


@dataclass
class RuleHit:
    rule_id: int
    code: str
    action: str  # 'hold' | 'flag'


def evaluate(
    conn: psycopg.Connection,
    *,
    transfer_type: str,
    from_account_id: int,
    from_is_wallet: bool,
    to_account_id: int,
    amount: int,
) -> list[RuleHit]:
    if transfer_type not in CHECKED_TYPES:
        return []

    rules = conn.execute(
        """SELECT id, code, action, threshold_amount, threshold_count, window_seconds
             FROM risk_rules
            WHERE enabled
            ORDER BY id"""
    ).fetchall()

    hits: list[RuleHit] = []
    for rule_id, code, action, threshold_amount, threshold_count, window_seconds in rules:
        hit = False

        if code == "large_amount":
            hit = amount >= threshold_amount

        elif code == "velocity" and from_is_wallet:
            (recent,) = conn.execute(VELOCITY_SQL, (from_account_id, window_seconds)).fetchone()
            hit = recent + 1 >= threshold_count  # +1 = the transfer being made now

        elif code == "new_payee_large" and from_is_wallet and transfer_type == "p2p":
            if amount >= threshold_amount:
                (paid_before,) = conn.execute(NEW_PAYEE_SQL, (from_account_id, to_account_id)).fetchone()
                hit = not paid_before

        if hit:
            hits.append(RuleHit(rule_id, code, action))
    return hits
