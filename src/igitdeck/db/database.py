"""Thin sqlite3 wrapper: one connection per unit of work, WAL, explicit migrations."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from igitdeck.db.backup import pre_migration_backup
from igitdeck.db.schema import MIGRATIONS, SCHEMA_VERSION


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._generation = 0
        self._generation_lock = threading.Lock()

    @property
    def generation(self) -> int:
        """Monotonic commit counter used to invalidate in-process read caches."""
        return self._generation

    def _bump_generation(self) -> None:
        with self._generation_lock:
            self._generation += 1

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute("PRAGMA synchronous = NORMAL")
        return connection

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        else:
            self._bump_generation()
        finally:
            connection.close()

    def migrate(self, *, backups_dir: Path | None = None) -> None:
        """Apply pending migrations atomically and refuse unknown versions.

        WAL is a database-level pragma and must run outside a transaction;
        each migration's DDL/data changes and its version bump then commit
        together so a crash cannot leave a half-migrated database.

        A cross-process file lock serializes callers: the WAL pragma itself
        takes a SQLite lock outside ``BEGIN IMMEDIATE``, so concurrent
        migrations on a fresh database can race on it with "database is
        locked" instead of waiting for the immediate transaction.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".migrate.lock")
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            connection = self.connect()
            try:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("BEGIN IMMEDIATE")
                try:
                    current = self._version(connection)
                    if current == SCHEMA_VERSION:
                        connection.execute("ROLLBACK")
                        return
                    if current > SCHEMA_VERSION:
                        raise RuntimeError(
                            f"database schema v{current} is newer than this build's "
                            f"v{SCHEMA_VERSION}; restore a matching backup"
                        )
                    if current != 0 and current not in MIGRATIONS:
                        raise RuntimeError(f"database schema v{current} has no migration path")

                    if backups_dir is not None and 0 < current < SCHEMA_VERSION:
                        pre_migration_backup(self.path, backups_dir)

                    for target in sorted(v for v in MIGRATIONS if v > current):
                        for statement in MIGRATIONS[target]:
                            connection.execute(statement)
                        connection.execute(f"PRAGMA user_version = {target}")
                    connection.execute("COMMIT")
                    self._bump_generation()
                except BaseException:
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                    raise
            finally:
                connection.close()
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    @staticmethod
    def _version(connection: sqlite3.Connection) -> int:
        row = connection.execute("PRAGMA user_version").fetchone()
        return int(row[0])
