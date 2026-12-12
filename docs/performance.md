# EXPLAIN ANALYZE output

Captured with `python -m scripts.explain_analyze` on a database seeded with `python -m app.seed --transfers 500000` (1,000,000 entries) plus `python -m app.seed --users 1 --wallets 1 --transfers 120000` (one wallet with 120,000 entries): 1,240,000 ledger entries in total. PostgreSQL 16, laptop, default settings. Discussion is in the README.

```text
ledger_entries: 1240000 rows

===== check: totals =====
Finalize Aggregate  (cost=22922.58..22922.59 rows=1 width=16) (actual time=243.519..258.961 rows=1 loops=1)
  Buffers: shared hit=6595 read=4994
  ->  Gather  (cost=22922.34..22922.55 rows=2 width=64) (actual time=243.129..258.937 rows=3 loops=1)
        Workers Planned: 2
        Workers Launched: 2
        Buffers: shared hit=6595 read=4994
        ->  Partial Aggregate  (cost=21922.34..21922.35 rows=1 width=64) (actual time=119.752..119.753 rows=1 loops=3)
              Buffers: shared hit=6595 read=4994
              ->  Parallel Seq Scan on ledger_entries  (cost=0.00..16755.67 rows=516667 width=14) (actual time=0.165..58.473 rows=413333 loops=3)
                    Buffers: shared hit=6595 read=4994
Planning:
  Buffers: shared hit=24
Planning Time: 0.292 ms
Execution Time: 259.010 ms

===== check: transfer_balance =====
GroupAggregate  (cost=0.43..71592.82 rows=603348 width=24) (actual time=914.895..914.896 rows=0 loops=1)
  Group Key: transfer_id
  Filter: (COALESCE(sum(amount) FILTER (WHERE (direction = 'debit'::text)), '0'::numeric) <> COALESCE(sum(amount) FILTER (WHERE (direction = 'credit'::text)), '0'::numeric))
  Rows Removed by Filter: 620000
  Buffers: shared hit=3336 read=11310 written=6162
  ->  Index Scan using ledger_entries_transfer on ledger_entries  (cost=0.43..42464.43 rows=1240000 width=22) (actual time=0.079..502.743 rows=1240000 loops=1)
        Buffers: shared hit=3336 read=11310 written=6162
Planning:
  Buffers: shared hit=6
Planning Time: 0.158 ms
Execution Time: 915.144 ms

===== check: stored_balance =====
Merge Left Join  (cost=23057.52..23786.10 rows=1991 width=24) (actual time=276.358..285.776 rows=0 loops=1)
  Merge Cond: (a.id = ledger_entries.account_id)
  Filter: ((a.balance)::numeric <> COALESCE((sum(CASE WHEN (ledger_entries.direction = 'credit'::text) THEN ledger_entries.amount ELSE (- ledger_entries.amount) END)), '0'::numeric))
  Rows Removed by Filter: 2001
  Buffers: shared hit=8726 read=2916
  ->  Index Scan using accounts_pkey on accounts a  (cost=0.28..136.35 rows=2001 width=16) (actual time=0.056..0.797 rows=2001 loops=1)
        Filter: (kind = 'user_wallet'::text)
        Rows Removed by Filter: 3
        Buffers: shared hit=5 read=32
  ->  Materialize  (cost=23057.24..23604.76 rows=2003 width=40) (actual time=271.465..284.167 rows=2003 loops=1)
        Buffers: shared hit=8721 read=2884
        ->  Finalize GroupAggregate  (cost=23057.24..23579.72 rows=2003 width=40) (actual time=271.459..283.784 rows=2003 loops=1)
              Group Key: ledger_entries.account_id
              Buffers: shared hit=8721 read=2884
              ->  Gather Merge  (cost=23057.24..23524.64 rows=4006 width=40) (actual time=271.445..281.915 rows=6009 loops=1)
                    Workers Planned: 2
                    Workers Launched: 2
                    Buffers: shared hit=8721 read=2884
                    ->  Sort  (cost=22057.22..22062.23 rows=2003 width=40) (actual time=145.612..145.842 rows=2003 loops=3)
                          Sort Key: ledger_entries.account_id
                          Sort Method: quicksort  Memory: 174kB
                          Buffers: shared hit=8721 read=2884
                          Worker 0:  Sort Method: quicksort  Memory: 174kB
                          Worker 1:  Sort Method: quicksort  Memory: 174kB
                          ->  Partial HashAggregate  (cost=21922.34..21947.37 rows=2003 width=40) (actual time=144.213..144.862 rows=2003 loops=3)
                                Group Key: ledger_entries.account_id
                                Batches: 1  Memory Usage: 625kB
                                Buffers: shared hit=8705 read=2884
                                Worker 0:  Batches: 1  Memory Usage: 625kB
                                Worker 1:  Batches: 1  Memory Usage: 625kB
                                ->  Parallel Seq Scan on ledger_entries  (cost=0.00..16755.67 rows=516667 width=22) (actual time=0.207..49.809 rows=413333 loops=3)
                                      Buffers: shared hit=8705 read=2884
Planning:
  Buffers: shared hit=122 read=1
Planning Time: 2.338 ms
Execution Time: 285.998 ms

===== check: overdraft =====
Finalize GroupAggregate  (cost=24504.69..25033.84 rows=668 width=16) (actual time=344.443..357.507 rows=0 loops=1)
  Group Key: e.account_id
  Filter: (sum(CASE WHEN (e.direction = 'credit'::text) THEN e.amount ELSE (- e.amount) END) < '0'::numeric)
  Rows Removed by Filter: 2001
  Buffers: shared hit=8908 read=2841
  ->  Gather Merge  (cost=24504.69..24972.08 rows=4006 width=40) (actual time=341.528..355.620 rows=6003 loops=1)
        Workers Planned: 2
        Workers Launched: 2
        Buffers: shared hit=8908 read=2841
        ->  Sort  (cost=23504.66..23509.67 rows=2003 width=40) (actual time=219.632..219.808 rows=2001 loops=3)
              Sort Key: e.account_id
              Sort Method: quicksort  Memory: 174kB
              Buffers: shared hit=8908 read=2841
              Worker 0:  Sort Method: quicksort  Memory: 174kB
              Worker 1:  Sort Method: quicksort  Memory: 174kB
              ->  Partial HashAggregate  (cost=23369.78..23394.82 rows=2003 width=40) (actual time=218.457..219.046 rows=2001 loops=3)
                    Group Key: e.account_id
                    Batches: 1  Memory Usage: 625kB
                    Buffers: shared hit=8892 read=2841
                    Worker 0:  Batches: 1  Memory Usage: 625kB
                    Worker 1:  Batches: 1  Memory Usage: 625kB
                    ->  Hash Join  (cost=96.06..18210.85 rows=515893 width=22) (actual time=1.172..143.083 rows=355953 loops=3)
                          Hash Cond: (e.account_id = a.id)
                          Buffers: shared hit=8892 read=2841
                          ->  Parallel Seq Scan on ledger_entries e  (cost=0.00..16755.67 rows=516667 width=22) (actual time=0.029..51.601 rows=413333 loops=3)
                                Buffers: shared hit=8769 read=2820
                          ->  Hash  (cost=71.05..71.05 rows=2001 width=8) (actual time=1.111..1.112 rows=2001 loops=3)
                                Buckets: 2048  Batches: 1  Memory Usage: 95kB
                                Buffers: shared hit=117 read=21
                                ->  Seq Scan on accounts a  (cost=0.00..71.05 rows=2001 width=8) (actual time=0.579..0.880 rows=2001 loops=3)
                                      Filter: (kind = 'user_wallet'::text)
                                      Rows Removed by Filter: 3
                                      Buffers: shared hit=117 read=21
Planning:
  Buffers: shared hit=26 read=2
Planning Time: 2.062 ms
Execution Time: 357.849 ms

===== check: transfer_without_entries =====
Gather Merge  (cost=42011.16..43335.42 rows=11350 width=8) (actual time=711.980..882.171 rows=0 loops=1)
  Workers Planned: 2
  Workers Launched: 2
  Buffers: shared hit=10504 read=8398, temp read=6143 written=6272
  ->  Sort  (cost=41011.13..41025.32 rows=5675 width=8) (actual time=604.714..604.718 rows=0 loops=3)
        Sort Key: t.id
        Sort Method: quicksort  Memory: 25kB
        Buffers: shared hit=10504 read=8398, temp read=6143 written=6272
        Worker 0:  Sort Method: quicksort  Memory: 25kB
        Worker 1:  Sort Method: quicksort  Memory: 25kB
        ->  Parallel Hash Anti Join  (cost=25233.00..40657.29 rows=5675 width=8) (actual time=604.644..604.648 rows=0 loops=3)
              Hash Cond: (t.id = e.transfer_id)
              Buffers: shared hit=10430 read=8398, temp read=6143 written=6272
              ->  Parallel Seq Scan on transfers t  (cost=0.00..10366.17 rows=258333 width=8) (actual time=0.969..73.707 rows=206667 loops=3)
                    Filter: (status = ANY ('{completed,reversed}'::text[]))
                    Buffers: shared hit=1468 read=5675
              ->  Parallel Hash  (cost=16755.67..16755.67 rows=516667 width=8) (actual time=248.090..248.091 rows=413333 loops=3)
                    Buckets: 262144  Batches: 16  Memory Usage: 5120kB
                    Buffers: shared hit=8866 read=2723, temp written=4052
                    ->  Parallel Seq Scan on ledger_entries e  (cost=0.00..16755.67 rows=516667 width=8) (actual time=0.157..63.696 rows=413333 loops=3)
                          Buffers: shared hit=8866 read=2723
Planning:
  Buffers: shared hit=46 read=8
Planning Time: 2.792 ms
Execution Time: 882.255 ms

===== check: entry_without_transfer =====
Sort  (cost=39708.77..39708.78 rows=1 width=8) (actual time=605.665..702.048 rows=0 loops=1)
  Sort Key: e.id
  Sort Method: quicksort  Memory: 25kB
  Buffers: shared hit=10642 read=8238, temp read=7328 written=7384
  ->  Gather  (cost=14959.50..39708.76 rows=1 width=8) (actual time=605.659..702.040 rows=0 loops=1)
        Workers Planned: 2
        Workers Launched: 2
        Buffers: shared hit=10642 read=8238, temp read=7328 written=7384
        ->  Parallel Hash Anti Join  (cost=13959.50..38708.66 rows=1 width=8) (actual time=482.844..483.137 rows=0 loops=3)
              Hash Cond: (e.transfer_id = t.id)
              Buffers: shared hit=10642 read=8238, temp read=7328 written=7384
              ->  Parallel Seq Scan on ledger_entries e  (cost=0.00..16755.67 rows=516667 width=16) (actual time=0.236..65.307 rows=413333 loops=3)
                    Buffers: shared hit=8930 read=2659
              ->  Parallel Hash  (cost=9720.33..9720.33 rows=258333 width=8) (actual time=139.682..139.683 rows=206667 loops=3)
                    Buckets: 262144  Batches: 8  Memory Usage: 5152kB
                    Buffers: shared hit=1558 read=5579, temp written=1896
                    ->  Parallel Seq Scan on transfers t  (cost=0.00..9720.33 rows=258333 width=8) (actual time=0.328..49.123 rows=206667 loops=3)
                          Buffers: shared hit=1558 read=5579
Planning:
  Buffers: shared hit=18
Planning Time: 0.251 ms
Execution Time: 702.074 ms

busiest wallet: 2004 with 120000 entries

===== statement: LIMIT 20 OFFSET 100000 =====
Limit  (cost=31466.93..31466.98 rows=20 width=38) (actual time=92.602..92.608 rows=20 loops=1)
  Buffers: shared hit=2251 read=1060, temp read=632 written=736
  ->  Sort  (cost=31216.93..31515.98 rows=119619 width=38) (actual time=79.397..89.092 rows=100020 loops=1)
        Sort Key: created_at DESC, id DESC
        Sort Method: external merge  Disk: 5872kB
        Buffers: shared hit=2251 read=1060, temp read=632 written=736
        ->  Bitmap Heap Scan on ledger_entries e  (cost=4771.47..17855.71 rows=119619 width=38) (actual time=15.003..31.641 rows=120000 loops=1)
              Recheck Cond: (account_id = '2004'::smallint)
              Heap Blocks: exact=2244
              Buffers: shared hit=2251 read=1060
              ->  Bitmap Index Scan on ledger_entries_account_created  (cost=0.00..4741.57 rows=119619 width=0) (actual time=14.663..14.663 rows=120000 loops=1)
                    Index Cond: (account_id = '2004'::smallint)
                    Buffers: shared hit=7 read=1060
Planning:
  Buffers: shared hit=12 read=1
Planning Time: 0.162 ms
Execution Time: 97.184 ms

===== statement: cursor (created_at, id) < (...) LIMIT 20 =====
Limit  (cost=0.43..44.78 rows=20 width=38) (actual time=0.237..0.243 rows=20 loops=1)
  Buffers: shared hit=3 read=1
  ->  Index Scan using ledger_entries_account_created on ledger_entries e  (cost=0.43..43515.62 rows=19621 width=38) (actual time=0.234..0.237 rows=20 loops=1)
        Index Cond: ((account_id = '2004'::smallint) AND (ROW(created_at, id) < ROW('2026-09-28 15:10:33.080793+00'::timestamp with time zone, 1040001)))
        Buffers: shared hit=3 read=1
Planning Time: 0.489 ms
Execution Time: 0.327 ms
```

