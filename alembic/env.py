"""Alembic environment for the local SQLite database."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from alembic import context
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL


config = context.config


def _database_path() -> Path:
    configured = config.attributes.get("database_path")
    if configured is not None:
        return Path(configured)
    return Path(os.environ.get("ASSISTANT_DB_PATH", "data/assistant.sqlite3")).expanduser().resolve()


def run_migrations_offline() -> None:
    """Generate SQL using the configured local database URL."""
    path = _database_path()
    context.configure(
        url=URL.create("sqlite", database=str(path)).render_as_string(hide_password=False),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run revisions against the configured SQLite file."""
    path = _database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        URL.create("sqlite", database=str(path)),
        connect_args={
            "timeout": float(config.attributes.get("busy_timeout_ms", 5000)) / 1000,
        },
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys = ON")
            busy_timeout = int(config.attributes.get("busy_timeout_ms", 5000))
            cursor.execute(f"PRAGMA busy_timeout = {busy_timeout}")
            cursor.execute("PRAGMA journal_mode = WAL")
            cursor.execute("PRAGMA synchronous = FULL")
        finally:
            cursor.close()

    try:
        with engine.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=None,
                render_as_batch=True,
                transaction_per_migration=True,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
