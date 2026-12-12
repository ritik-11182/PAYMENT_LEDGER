"""Acceptance tests: never charge twice."""
from concurrent.futures import ThreadPoolExecutor

from conftest import balance, key, new_user, new_wallet, post, topup


def _setup(client):
    src = new_wallet(client, new_user(client))
    dst = new_wallet(client, new_user(client))
    topup(client, src, 100_000)
    return src, dst


def _transfer_count(db, src):
    (n,) = db.execute(
        "SELECT count(*) FROM transfers WHERE from_account_id = %s AND type = 'p2p'", (src,)
    ).fetchone()
    return n


def test_same_request_five_times_creates_one_transfer(client, db):
    src, dst = _setup(client)
    k = key()
    body = {"from_wallet_id": src, "to_wallet_id": dst, "amount": 2_500}

    responses = [post(client, "/transfers", body, idem=k) for _ in range(5)]

    assert {r.status_code for r in responses} == {201}
    assert len({r.content for r in responses}) == 1  # byte-for-byte identical
    assert _transfer_count(db, src) == 1
    assert balance(client, src) == 97_500


def test_same_key_ten_times_in_parallel_creates_one_transfer(client, db):
    src, dst = _setup(client)
    k = key()
    body = {"from_wallet_id": src, "to_wallet_id": dst, "amount": 1_000}

    with ThreadPoolExecutor(max_workers=10) as pool:
        responses = list(pool.map(lambda _: post(client, "/transfers", body, idem=k), range(10)))

    assert {r.status_code for r in responses} == {201}
    assert len({r.content for r in responses}) == 1
    assert _transfer_count(db, src) == 1
    assert balance(client, src) == 99_000


def test_same_key_different_amount_is_rejected(client, db):
    src, dst = _setup(client)
    k = key()
    first = post(client, "/transfers", {"from_wallet_id": src, "to_wallet_id": dst, "amount": 1_000}, idem=k)
    assert first.status_code == 201

    second = post(client, "/transfers", {"from_wallet_id": src, "to_wallet_id": dst, "amount": 9_000}, idem=k)

    assert second.status_code == 422
    assert second.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert set(second.json()) == {"code", "message", "request_id"}
    assert _transfer_count(db, src) == 1
    assert balance(client, src) == 99_000


def test_rejected_request_is_replayed_too(client, db):
    src, dst = _setup(client)
    k = key()
    body = {"from_wallet_id": src, "to_wallet_id": dst, "amount": 500_000}
    first = post(client, "/transfers", body, idem=k)
    topup(client, src, 1_000_000)  # now there would be enough money
    second = post(client, "/transfers", body, idem=k)

    assert first.status_code == second.status_code == 422
    assert first.content == second.content
    assert _transfer_count(db, src) == 0


def test_missing_or_bad_key_is_400(client):
    src, dst = _setup(client)
    body = {"from_wallet_id": src, "to_wallet_id": dst, "amount": 1}
    missing = client.post("/transfers", json=body)
    bad = client.post("/transfers", json=body, headers={"Idempotency-Key": "not-a-uuid"})
    assert missing.status_code == 400 and missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    assert bad.status_code == 400 and bad.json()["code"] == "IDEMPOTENCY_KEY_INVALID"
