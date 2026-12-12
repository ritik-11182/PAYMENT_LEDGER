"""Connection pool and the migration runner."""
from pathlib import Path

import psycopg
from psycopg_pool import ConnectionPool

from app.config import settings

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

_pool: ConnectionPool | None = None


def get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        # autocommit=True: nothing runs in an implicit transaction. Every unit of work
        # opens an explicit one with `with conn.transaction():` (BEGIN ... COMMIT),
        # so the transaction boundaries are visible in the code.
        _pool = ConnectionPool(
            settings.database_url,
            min_size=2,
            max_size=settings.db_pool_size,
            kwargs={"autocommit": True},
            open=True,
        )
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def migrate(database_url: str | None = None) -> list[str]:
    """Apply every migrations/*.sql file not yet applied, in filename order."""
    applied_now: list[str] = []
    with psycopg.connect(database_url or settings.database_url, autocommit=True) as conn:
        with conn.transaction():
            # Only one migrator at a time.
            conn.execute("SELECT pg_advisory_xact_lock(4242)")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                       id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                       filename   TEXT NOT NULL UNIQUE,
                       applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"""
            )
            done = {r[0] for r in conn.execute("SELECT filename FROM schema_migrations")}
            for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
                if path.name in done:
                    continue
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_migrations (filename) VALUES (%s)", (path.name,))
                applied_now.append(path.name)
    return applied_now


if __name__ == "__main__":
    print("applied:", migrate() or "nothing new")
