# Isolation levels: the two-session lab

Two `psql` sessions, **A** and **B**, side by side against the wallet schema.
Every statement and value below is real (laid out the way psql prints it); it was captured with
[`scripts/isolation_lab.py`](../scripts/isolation_lab.py), which runs exactly these statements
on two connections (`docker compose exec api python -m scripts.isolation_lab` reproduces it).
B runs in autocommit mode unless it says `BEGIN`.

Setup: user 1 with wallets 4 (`main`) and 5 (`savings`), 50,000 paise each.

```sql
INSERT INTO users (name, email, phone) VALUES ('Asha', 'lab@example.com', '+910000000001');
INSERT INTO accounts (kind, user_id, name, balance) VALUES
  ('user_wallet', 1, 'main', 50000), ('user_wallet', 1, 'savings', 50000);
```

---

## Case 1: Read Committed (the Postgres default)

```
A=> BEGIN ISOLATION LEVEL READ COMMITTED;
BEGIN
A=> SELECT balance FROM accounts WHERE id = 4;
 balance
---------
   50000
                                        B=> UPDATE accounts SET balance = balance + 100 WHERE id = 4;
                                        UPDATE 1
A=> SELECT balance FROM accounts WHERE id = 4;
 balance
---------
   50100
A=> COMMIT;
COMMIT
```

**Yes, A sees a different value.** Each statement in Read Committed takes a fresh snapshot,
so A's second read sees B's committed update (a *non-repeatable read*). That's why
"read the balance, check it in code, then write" is unsafe at this level without a lock.

---

## Case 2: Repeatable Read

```
A=> BEGIN ISOLATION LEVEL REPEATABLE READ;
BEGIN
A=> SELECT balance FROM accounts WHERE id = 4;
 balance
---------
   50100
                                        B=> UPDATE accounts SET balance = balance + 100 WHERE id = 4;
                                        UPDATE 1
A=> SELECT balance FROM accounts WHERE id = 4;
 balance
---------
   50100
A=> UPDATE accounts SET balance = balance - 10 WHERE id = 4;
ERROR:  could not serialize access due to concurrent update   (SQLSTATE 40001)
A=> ROLLBACK;
ROLLBACK
```

**A keeps seeing 50100.** The snapshot is taken at A's first query and kept for the whole
transaction, so B's commit (balance is really 50200 now) is invisible. If A then tries to
write the row B changed, Postgres refuses with `40001` instead of letting A overwrite B's
update (no lost update). The application has to retry the whole transaction.

---

## Case 3: Serializable (write skew)

Rule the application wants to keep: the user's two wallets together hold at least 50,000.
Each session reads the total, sees 100,200, and decides it may take 50,000 from *one* wallet.
They write **different rows**, so row locks and Repeatable Read would both let this through.

```
A=> BEGIN ISOLATION LEVEL SERIALIZABLE;
BEGIN
                                        B=> BEGIN ISOLATION LEVEL SERIALIZABLE;
                                        BEGIN
A=> SELECT sum(balance) FROM accounts WHERE user_id = 1;
  sum
--------
 100200
                                        B=> SELECT sum(balance) FROM accounts WHERE user_id = 1;
                                          sum
                                        --------
                                         100200
A=> UPDATE accounts SET balance = balance - 50000 WHERE id = 4;
UPDATE 1
                                        B=> UPDATE accounts SET balance = balance - 50000 WHERE id = 5;
                                        UPDATE 1
A=> COMMIT;
COMMIT
                                        B=> COMMIT;
                                        ERROR:  could not serialize access due to read/write dependencies among transactions   (SQLSTATE 40001)
                                        DETAIL:  Reason code: Canceled on identification as a pivot, during commit attempt.
                                        HINT:  The transaction might succeed if retried.
                                        B=> SELECT id, balance FROM accounts WHERE user_id = 1 ORDER BY id;
                                         id | balance
                                        ----+---------
                                          4 |     200
                                          5 |   50000
```

**One of them fails at COMMIT with `40001 serialization_failure`.** Serializable Snapshot
Isolation noticed that each transaction read data the other one wrote, so no serial order
could produce this result. B is rolled back; only A's withdrawal happened and the rule holds.
B must retry, and on retry it would see a total of 50,200 and refuse.

---

## Case 4: Repeatable Read with a join

Same as case 2, but the query joins `accounts` and `users`, and B changes **both** tables.

```
A=> BEGIN ISOLATION LEVEL REPEATABLE READ;
BEGIN
A=> SELECT u.name, a.name AS wallet, a.balance FROM accounts a
      JOIN users u ON u.id = a.user_id WHERE u.id = 1 ORDER BY a.id;
 name | wallet  | balance
------+---------+---------
 Asha | main    |     200
 Asha | savings |   50000
                                        B=> UPDATE users SET name = 'Asha Rao' WHERE id = 1;
                                        UPDATE 1
                                        B=> UPDATE accounts SET balance = balance + 999 WHERE id = 5;
                                        UPDATE 1
A=> SELECT u.name, a.name AS wallet, a.balance FROM accounts a
      JOIN users u ON u.id = a.user_id WHERE u.id = 1 ORDER BY a.id;
 name | wallet  | balance
------+---------+---------
 Asha | main    |     200
 Asha | savings |   50000
A=> COMMIT;
COMMIT
A=> SELECT u.name, a.name AS wallet, a.balance FROM accounts a
      JOIN users u ON u.id = a.user_id WHERE u.id = 1 ORDER BY a.id;
   name   | wallet  | balance
----------+---------+---------
 Asha Rao | main    |     200
 Asha Rao | savings |   50999
```

**Yes, the guarantee still holds.** The snapshot belongs to the transaction, not to a table
or a query, so every table in the join is read as of the same moment. Neither B's name
change nor its balance change shows up until A's transaction ends. The nightly
reconciliation relies on this: all its checks join and aggregate several tables inside one
Repeatable Read transaction and see one consistent picture.

---

## Step 2: break it first (no locks)

[`scripts/break_it.py`](../scripts/break_it.py) does the naive thing: read the balance, check
it in Python, write `balance = <value computed in Python>`, no `FOR UPDATE`, at Read
Committed. 100 parallel ₹10 transfers out of a wallet holding ₹500:

```
start balance            : 50000 paise (₹500)
requests                 : 100 x 1000 paise
succeeded                : 89   (correct answer: 50)
source stored balance    : 0
source ledger balance    : -39000   <- negative = overdraft
dest   stored balance    : 50000
dest   ledger balance    : 89000   <- differs from stored = lost updates
```

* **Overdraft:** 89 transfers passed the balance check, because many of them read the same
  old balance. ₹890 left a wallet that held ₹500; its ledger says −₹390.
* **Lost updates:** both stored balances were overwritten by stale values. The receiver
  "has" ₹500 but its entries add up to ₹890. The `CHECK (balance >= 0)` constraint did not
  help, because each stale write was itself non-negative.

## Step 3: the fix

The real transfer ([`app/transfers.py`](../app/transfers.py)) runs at Read Committed, locks
the wallet rows with `SELECT balance FROM accounts WHERE id = $1 FOR UPDATE` one at a time
in ascending id order, re-reads the balance under the lock, then writes
`balance = balance ± amount`. The stampede test runs the same 100 × ₹10 scenario 20 times:
exactly 50 succeed every time, the wallet ends at 0, and debits equal credits.
