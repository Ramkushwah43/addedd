"""SQLite connection and Alembic migration helpers for the M2 data layer."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL


M2_REVISION = "0001_m2_data_layer"
M3_REVISION = "0002_m3_api_support"
M4_REVISION = "0003_m4_jobs_and_uploads"
M5_REVISION = "0004_m5_llm_gateway"
M6_REVISION = "0005_m6_knowledge_base"
M7_REVISION = "0006_m7_durable_agents_memory"
REVISIONS = {M2_REVISION: 1, M3_REVISION: 2, M4_REVISION: 3, M5_REVISION: 4, M6_REVISION: 5, M7_REVISION: 6}


def _now() -> str:
    """Return an ISO 8601 UTC timestamp for persisted M2 records."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class MigrationError(RuntimeError):
    """An Alembic revision could not be applied or rolled back."""


class Database:
    """Connection factory and Alembic runner for one local SQLite database."""

    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5000) -> None:
        if busy_timeout_ms < 0:
            raise ValueError("busy_timeout_ms must be non-negative")
        self.path = Path(path).expanduser().resolve()
        self.busy_timeout_ms = busy_timeout_ms

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            self.path,
            timeout=self.busy_timeout_ms / 1000,
            isolation_level=None,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
            yield connection
        finally:
            connection.close()

    def _alembic_config(self) -> Config:
        root = Path(__file__).resolve().parents[3]
        config_path = root / "alembic.ini"
        if not config_path.is_file():
            raise MigrationError(f"Alembic configuration was not found: {config_path}")
        config = Config(str(config_path))
        config.attributes["database_path"] = self.path
        config.attributes["busy_timeout_ms"] = self.busy_timeout_ms
        return config

    def current_version(self) -> int:
        if not self.path.exists():
            return 0
        engine = self._engine()
        try:
            with engine.connect() as connection:
                revision = MigrationContext.configure(connection).get_current_revision()
            if revision is None:
                return 0
            try:
                return REVISIONS[revision]
            except KeyError:
                raise MigrationError(f"Database has an unsupported Alembic revision: {revision}") from None
        finally:
            engine.dispose()

    def migrate(self, target: int | str | None = None) -> int:
        """Apply project Alembic revisions or downgrade to base (which removes all data)."""
        if target in (None, "head", 6, M7_REVISION):
            revision = "head"
        elif target in (5, M6_REVISION):
            revision = M6_REVISION
        elif target in (4, M5_REVISION):
            revision = M5_REVISION
        elif target in (3, M4_REVISION):
            revision = M4_REVISION
        elif target in (2, M3_REVISION):
            revision = M3_REVISION
        elif target in (1, M2_REVISION):
            revision = M2_REVISION
        elif target in (0, "base"):
            revision = "base"
        else:
            raise MigrationError(f"Unsupported M2 migration target: {target!r}")
        try:
            if revision == "head":
                command.upgrade(self._alembic_config(), "head")
            else:
                current = self.current_version()
                target_version = 0 if revision == "base" else REVISIONS[revision]
                if current < target_version:
                    command.upgrade(self._alembic_config(), revision)
                elif current > target_version:
                    command.downgrade(self._alembic_config(), revision)
        except MigrationError:
            raise
        except Exception as exc:
            raise MigrationError(f"Alembic migration to {revision!r} failed: {exc}") from exc
        return self.current_version()

    def _engine(self):
        engine = create_engine(
            URL.create("sqlite", database=str(self.path)),
            connect_args={"timeout": self.busy_timeout_ms / 1000},
        )

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys = ON")
                cursor.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
            finally:
                cursor.close()

        return engine

    def backup(self, destination: str | Path) -> Path:
        """Create a transactionally consistent SQLite backup."""
        target = Path(destination).expanduser().resolve()
        if target == self.path:
            raise ValueError("backup destination must differ from the database path")
        target.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as source:
            backup = sqlite3.connect(target)
            try:
                source.backup(backup)
            finally:
                backup.close()
        return target
