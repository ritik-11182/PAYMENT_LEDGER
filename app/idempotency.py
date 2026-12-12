"""Idempotency keys: the same request can be retried any number of times, money moves once.

Flow (one transaction):
  BEGIN
    INSERT the key            -- the UNIQUE (user_id, key) constraint does the hard part:
                              -- a concurrent duplicate blocks here until we commit
    SAVEPOINT
      run the work            -- e.g. the transfer
    (business error? ROLLBACK TO SAVEPOINT and save the error as the response)
    UPDATE key SET response
  COMMIT

If the INSERT hits the unique constraint, the key was seen before: roll back and
answer from the stored row.
"""
import hashlib
import json
from typing import Callable
from uuid import UUID

import psycopg

from app.errors import ApiError


def parse_key(header_value: str | None) -> UUID:
    if not header_value:
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "Idempotency-Key header is required on every POST")
    try:
        return UUID(header_value)
    except ValueError:
        raise ApiError(400, "IDEMPOTENCY_KEY_INVALID", "Idempotency-Key must be a UUID") from None


def request_hash(method: str, path: str, body: dict | None) -> str:
    """SHA-256 of the canonical request (method + path + JSON body with sorted keys)."""
    canonical = json.dumps(
        {"method": method, "path": path, "body": body}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def dump(body: dict) -> str:
    return json.dumps(body, separators=(",", ":"))


def run_idempotent(
    conn: psycopg.Connection,
    *,
    user_id: int | None,
    key: UUID,
    req_hash: str,
    request_id: str,
    work: Callable[[psycopg.Connection], tuple[int, dict]],
) -> tuple[int, str]:
    """Run `work` at most once per (user_id, key). Returns (status_code, exact body text)."""
    replay: tuple | None = None

    with conn.transaction():  # BEGIN (READ COMMITTED)
        inserted = conn.execute(
            """INSERT INTO idempotency_keys (user_id, key, request_hash, status)
               VALUES (%s, %s, %s, 'in_progress')
               ON CONFLICT ON CONSTRAINT idempotency_keys_user_key_unique DO NOTHING
               RETURNING id""",
            (user_id, key, req_hash),
        ).fetchone()

        if inserted is None:
            # Seen before. ON CONFLICT waited for the other transaction to finish,
            # so this fresh READ COMMITTED statement sees its committed row.
            replay = conn.execute(
                """SELECT request_hash, status, response_code, response_body
                     FROM idempotency_keys
                    WHERE user_id IS NOT DISTINCT FROM %s AND key = %s""",
                (user_id, key),
            ).fetchone()
            raise psycopg.Rollback()  # nothing of ours to keep: ROLLBACK

        key_id = inserted[0]
        try:
            with conn.transaction():  # SAVEPOINT
                status_code, body = work(conn)
        except ApiError as e:
            # Business rejection (e.g. insufficient funds): the savepoint undid the
            # work, but we keep the key so a retry gets this same answer.
            status_code, body = e.status, e.body(request_id)

        body_text = dump(body)
        conn.execute(
            """UPDATE idempotency_keys
                  SET status = 'completed', response_code = %s, response_body = %s
                WHERE id = %s""",
            (status_code, body_text, key_id),
        )
    # COMMIT happened when the block above exited.

    if replay is None:
        return status_code, body_text

    stored_hash, status, code, stored_body = replay
    if stored_hash != req_hash:
        raise ApiError(
            422,
            "IDEMPOTENCY_KEY_REUSED",
            "This Idempotency-Key was already used with a different request body",
        )
    if status != "completed":
        raise ApiError(409, "REQUEST_IN_PROGRESS", "A request with this Idempotency-Key is still in progress")
    return code, stored_body
