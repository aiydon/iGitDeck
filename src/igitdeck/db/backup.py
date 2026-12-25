"""Consistent SQLite backups, restores and pre-migration safety copies."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from pathlib import Path

from igitdeck.clock import utcnow
from igitdeck.db.schema import SCHEMA_VERSION

PRE_MIGRATE_PREFIX = "pre-migrate"
PRE_MIGRATE_KEEP = 3

_BACKUP_NAME_RE = re.compile(
    r"^(?P<prefix>.+)-igiddeck-v(?P<schema>\d+)-(?P<timestamp>\d{8}-\d{6})(?:-(?P<seq>\d+))?\.db$"
)


class BackupError(RuntimeError):
    """Raised when a backup cannot be created or safely restored."""


def _manifest_path(backup_path: Path) -> Path:
    return backup_path.with_name(backup_path.name + ".json")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _remove_if_exists(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


def _remove_sidecars(database_path: Path) -> None:
    _remove_if_exists(database_path.with_name(database_path.name + "-wal"))
    _remove_if_exists(database_path.with_name(database_path.name + "-shm"))
    _remove_if_exists(database_path.with_name(database_path.name + "-journal"))


def _read_only_uri(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro"


def _integrity_check(connection: sqlite3.Connection) -> None:
    rows = [row[0] for row in connection.execute("PRAGMA integrity_check").fetchall()]
    if rows != ["ok"]:
        raise BackupError(f"integrity check failed: {rows!r}")


def _next_backup_target(backups_dir: Path, stem: str) -> Path:
    """Pick the next free name for ``stem`` without reusing earlier sequences."""
    max_sequence = 0
    for path in backups_dir.iterdir():
        name = path.name
        sequence: int | None = None
        if name == f"{stem}.db" or name == f"{stem}.db.json":
            sequence = 1
        elif name.startswith(f"{stem}-"):
            remainder = name[len(stem) + 1 :]
            if remainder.endswith(".json"):
                remainder = remainder[: -len(".json")]
            if remainder.endswith(".db"):
                digits = remainder[: -len(".db")]
                if digits.isdigit() and int(digits) > 0:
                    sequence = int(digits)
        if sequence is not None and sequence > max_sequence:
            max_sequence = sequence
    if max_sequence == 0:
        return backups_dir / f"{stem}.db"
    return backups_dir / f"{stem}-{max_sequence + 1}.db"


def create_backup(database_path: Path, backups_dir: Path, *, prefix: str = "backup") -> Path:
    """Create a self-contained SQLite backup plus a JSON sidecar manifest."""
    database_path = Path(database_path)
    backups_dir = Path(backups_dir)
    if not database_path.is_file():
        raise BackupError(f"database not found: {database_path}")

    backups_dir.mkdir(parents=True, exist_ok=True)
    now = utcnow()
    created_at = int(now.timestamp())
    timestamp = now.strftime("%Y%m%d-%H%M%S")

    source: sqlite3.Connection | None = None
    destination: sqlite3.Connection | None = None
    temp_path: Path | None = None
    manifest_temp: Path | None = None
    published_target: Path | None = None
    manifest_published = False
    try:
        fd, temp_name = tempfile.mkstemp(dir=backups_dir, prefix=".tmp-backup-", suffix=".db")
        os.close(fd)
        temp_path = Path(temp_name)

        source = sqlite3.connect(str(database_path), timeout=10)
        source.execute("PRAGMA busy_timeout = 10000")
        destination = sqlite3.connect(str(temp_path))
        source.backup(destination)
        destination.commit()

        # A backup must be a self-contained single file, never a WAL database.
        destination.execute("PRAGMA journal_mode = DELETE").fetchone()
        _integrity_check(destination)

        schema_version = int(destination.execute("PRAGMA user_version").fetchone()[0])
        has_repos = destination.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'repos'"
        ).fetchone()
        repo_count = (
            int(destination.execute("SELECT count(*) FROM repos").fetchone()[0]) if has_repos else 0
        )

        destination.close()
        destination = None
        source.close()
        source = None

        _remove_sidecars(temp_path)

        stem = f"{prefix}-igiddeck-v{schema_version}-{timestamp}"
        target = _next_backup_target(backups_dir, stem)
        sequence = (
            1 if target.name == f"{stem}.db" else int(target.name[len(stem) + 1 : -len(".db")])
        )
        while True:
            try:
                os.link(temp_path, target)
                break
            except FileExistsError:
                sequence += 1
                target = backups_dir / (f"{stem}.db" if sequence == 1 else f"{stem}-{sequence}.db")
        published_target = target
        _remove_if_exists(temp_path)
        temp_path = None

        manifest = {
            "schema_version": schema_version,
            "created_at": created_at,
            "repo_count": repo_count,
            "size_bytes": target.stat().st_size,
            "sha256": _sha256(target),
            "app_schema_version": SCHEMA_VERSION,
        }
        fd, manifest_temp_name = tempfile.mkstemp(
            dir=backups_dir, prefix=".tmp-manifest-", suffix=".json"
        )
        manifest_temp = Path(manifest_temp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        os.replace(manifest_temp, _manifest_path(target))
        manifest_temp = None
        manifest_published = True
        return target
    except BackupError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise BackupError(f"failed to create backup: {exc}") from exc
    finally:
        for connection in (destination, source):
            if connection is not None:
                connection.close()
        if manifest_temp is not None:
            _remove_if_exists(manifest_temp)
        if published_target is not None and not manifest_published:
            _remove_if_exists(_manifest_path(published_target))
            _remove_if_exists(published_target)
        if temp_path is not None:
            _remove_sidecars(temp_path)
            _remove_if_exists(temp_path)


def restore_backup(backup_path: Path, database_path: Path) -> int:
    """Restore a backup into ``database_path`` and return its schema version.

    The backup file is only ever opened read-only.
    """
    backup_path = Path(backup_path)
    database_path = Path(database_path)
    if not backup_path.is_file():
        raise BackupError(f"backup not found: {backup_path}")

    manifest_path = _manifest_path(backup_path)
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            expected_sha = manifest["sha256"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise BackupError(f"invalid backup manifest {manifest_path}: {exc}") from exc
        actual_sha = _sha256(backup_path)
        if not isinstance(expected_sha, str) or actual_sha != expected_sha:
            raise BackupError(
                f"backup checksum mismatch for {backup_path}: "
                f"expected {expected_sha!r}, got {actual_sha!r}"
            )

    source: sqlite3.Connection | None = None
    destination: sqlite3.Connection | None = None
    temp_path: Path | None = None
    try:
        source = sqlite3.connect(_read_only_uri(backup_path), uri=True)
        _integrity_check(source)
        schema_version = int(source.execute("PRAGMA user_version").fetchone()[0])
        if schema_version > SCHEMA_VERSION:
            raise BackupError(
                f"backup schema v{schema_version} is newer than this build's "
                f"v{SCHEMA_VERSION}; cannot restore"
            )
        if schema_version < 1:
            raise BackupError(f"backup has no schema version (user_version={schema_version})")

        database_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            dir=database_path.parent,
            prefix=f".{database_path.name}.restore-",
            suffix=".tmp",
        )
        os.close(fd)
        temp_path = Path(temp_name)

        destination = sqlite3.connect(str(temp_path))
        source.backup(destination)
        destination.commit()
        _integrity_check(destination)
        destination.close()
        destination = None
        source.close()
        source = None

        _remove_sidecars(temp_path)
        _remove_sidecars(database_path)
        os.replace(temp_path, database_path)
        temp_path = None
        return schema_version
    except BackupError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise BackupError(f"failed to restore backup: {exc}") from exc
    finally:
        for connection in (destination, source):
            if connection is not None:
                connection.close()
        if temp_path is not None:
            _remove_sidecars(temp_path)
            _remove_if_exists(temp_path)


def _backup_sort_key(path: Path) -> tuple[str, int, int, str]:
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        mtime = 0
    match = _BACKUP_NAME_RE.match(path.name)
    if match:
        timestamp = match.group("timestamp")
        sequence = int(match.group("seq") or 1)
    else:
        timestamp = ""
        sequence = 0
    return (timestamp, sequence, mtime, path.name)


def _prune_pre_migration_backups(backups_dir: Path) -> None:
    backups = [path for path in backups_dir.glob(f"{PRE_MIGRATE_PREFIX}-*.db") if path.is_file()]
    backups.sort(key=_backup_sort_key)
    for stale in backups[:-PRE_MIGRATE_KEEP] if len(backups) > PRE_MIGRATE_KEEP else ():
        _remove_if_exists(_manifest_path(stale))
        _remove_if_exists(stale)


def pre_migration_backup(database_path: Path, backups_dir: Path) -> Path | None:
    """Back up a database before migrating it; keep only recent pre-migration copies."""
    database_path = Path(database_path)
    if not database_path.is_file():
        return None

    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(str(database_path), timeout=10)
        connection.execute("PRAGMA busy_timeout = 10000")
        current = int(connection.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.Error as exc:
        raise BackupError(f"failed to read schema version of {database_path}: {exc}") from exc
    finally:
        if connection is not None:
            connection.close()

    if current == 0 or current >= SCHEMA_VERSION:
        return None

    backup = create_backup(database_path, Path(backups_dir), prefix=PRE_MIGRATE_PREFIX)
    _prune_pre_migration_backups(Path(backups_dir))
    return backup
