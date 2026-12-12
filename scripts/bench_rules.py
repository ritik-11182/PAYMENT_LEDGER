"""How much time do the fraud rules add to a transfer?

Two measurements against a seeded database:
  1. Each rule's query on its own, run N times (server-side cost of the rule).
  2. The real money path (transfers.create_transfer) with no rules vs. all rules,
     interleaved, each in a transaction that is rolled back (nothing changes).

    python -m scripts.bench_rules
"""
import random
import statistics
import time

import psycopg

from app import fraud, transfers
from app.config import settings

N = 1000


def _ms(fn, n=N):
    out = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t) * 1000)
    return statistics.mean(out), statistics.quantiles(out, n=20)[18]


def main() -> None:
    rng = random.Random(7)
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        wallets = [r[0] for r in conn.execute(
            "SELECT id FROM accounts WHERE kind = 'user_wallet' AND balance > 2000000 LIMIT 500")]
        pair = lambda: rng.sample(wallets, 2)  # noqa: E731

        print("1. rule queries alone")
        print(f"{'rule':<18} {'index':<34} {'mean ms':>8} {'p95 ms':>8}")
        baseline = _ms(lambda: conn.execute("SELECT 1").fetchone())
        print(f"{'(SELECT 1)':<18} {'-':<34} {baseline[0]:8.3f} {baseline[1]:8.3f}")
        v = _ms(lambda: conn.execute(fraud.VELOCITY_SQL, (pair()[0], 300)).fetchone())
        print(f"{'velocity':<18} {'transfers_from_account_created':<34} {v[0]:8.3f} {v[1]:8.3f}")
        p = _ms(lambda: conn.execute(fraud.NEW_PAYEE_SQL, tuple(pair())).fetchone())
        print(f"{'new_payee_large':<18} {'transfers_from_to':<34} {p[0]:8.3f} {p[1]:8.3f}")
        print(f"{'large_amount':<18} {'none (no query)':<34} {0:8.3f} {0:8.3f}")

        (original,) = conn.execute("SELECT array_agg(code) FROM risk_rules WHERE enabled").fetchone()
        timings = {"no rules": [], "all rules": []}
        all_codes = ["large_amount", "velocity", "new_payee_large"]
        try:
            for i in range(N + 100):
                label = "no rules" if i % 2 else "all rules"
                conn.execute("UPDATE risk_rules SET enabled = (code = ANY(%s))",
                             ([] if label == "no rules" else all_codes,))
                src_id, dst_id = pair()
                t = time.perf_counter()
                with conn.transaction(force_rollback=True):
                    src, dst = transfers.get_wallet(conn, src_id), transfers.get_wallet(conn, dst_id)
                    transfers.create_transfer(conn, transfer_type="p2p", src=src, dst=dst,
                                              amount=1_500_000, note=None, actor="bench")
                if i >= 100:  # first 100 are warm-up
                    timings[label].append((time.perf_counter() - t) * 1000)
        finally:
            conn.execute("UPDATE risk_rules SET enabled = (code = ANY(%s))", (original,))

        print("\n2. whole transfer (interleaved, rolled back)")
        for label, ts in timings.items():
            print(f"{label:<10} mean {statistics.mean(ts):7.3f} ms   median {statistics.median(ts):7.3f} ms")
        print(f"added by all rules (median): "
              f"{statistics.median(timings['all rules']) - statistics.median(timings['no rules']):.3f} ms")


if __name__ == "__main__":
    main()
