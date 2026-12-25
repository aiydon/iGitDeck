from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from igitdeck.db.backup import (
    BackupError,
    create_backup,
    pre_migration_backup,
    restore_backup,
)
from igitdeck.db.database import Database
from igitdeck.db.schema import MIGRATIONS, SCHEMA_VERSION


def _seed_current_database(path: Path) -> Database:
    database = Database(path)
    database.migrate()
    with database.transaction() as connection:
        connection.execute(
            """
            INSERT INTO repos (platform, owner, name, url, source, status, added_at)
            VALUES ('github', 'owner', 'repo', 'https://example.invalid/owner/repo.git',
                    'manual', 'ready', 100)
            """
        )
        repo_id = connection.execute("SELECT last_insert_rowid()").fetchone()[0]
        connection.execute(
            """
            INSERT INTO repo_snapshots (
                repo_id, captured_at, commit_sha, code_lines,
                comment_lines, blank_lines, file_count, disk_bytes, languages
            ) VALUES (?, 100, 'abc123', 10, 2, 3, 4, 5, '[]')
            """,
            (repo_id,),
        )
    return database


def _make_v1_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        for statement in MIGRATIONS[1]:
            connection.execute(statement)
        connection.execute(
            """
            INSERT INTO repos (platform, owner, name, url, source, status, added_at)
            VALUES ('github', 'owner', 'repo', 'https://example.invalid/owner/repo.git',
                    'manual', 'ready', 100)
            """
        )
        connection.execute("PRAGMA user_version = 1")
        connection.commit()
    finally:
        connection.close()


def _manifest_for(backup: Path) -> dict[str, object]:
    return json.loads(Path(str(backup) + ".json").read_text(encoding="utf-8"))


def test_create_backup_is_self_contained_with_manifest(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "igiddeck.db"
    _seed_current_database(db_path)
    backups_dir = tmp_path / "backups"

    backup = create_backup(db_path, backups_dir)

    assert backup.parent == backups_dir
    assert backup.name.startswith(f"backup-igiddeck-v{SCHEMA_VERSION}-")
    assert backup.name.endswith(".db")
    assert not backup.with_name(backup.name + "-wal").exists()
    assert not backup.with_name(backup.name + "-shm").exists()

    manifest = _manifest_for(backup)
    assert manifest["schema_version"] == SCHEMA_VERSION
    assert manifest["app_schema_version"] == SCHEMA_VERSION
    assert isinstance(manifest["created_at"], int)
    assert manifest["repo_count"] == 1
    assert manifest["size_bytes"] == backup.stat().st_size
    assert manifest["sha256"] == hashlib.sha256(backup.read_bytes()).hexdigest()

    connection = sqlite3.connect(backup)
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("SELECT owner, name FROM repos").fetchall() == [("owner", "repo")]
        assert connection.execute("SELECT count(*) FROM repo_snapshots").fetchone()[0] == 1
    finally:
        connection.close()


def test_restore_backup_overwrites_and_removes_stale_wal_shm(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "igiddeck.db"
    _seed_current_database(db_path)
    backup = create_backup(db_path, tmp_path / "backups")
    backup_sha = hashlib.sha256(backup.read_bytes()).hexdigest()

    target = tmp_path / "restore" / "igiddeck.db"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"stale database that should be replaced")
    stale_wal = target.with_name(target.name + "-wal")
    stale_shm = target.with_name(target.name + "-shm")
    stale_journal = target.with_name(target.name + "-journal")
    stale_wal.write_bytes(b"stale wal")
    stale_shm.write_bytes(b"stale shm")
    stale_journal.write_bytes(b"stale journal")

    version = restore_backup(backup, target)

    assert version == SCHEMA_VERSION
    assert not stale_wal.exists()
    assert not stale_shm.exists()
    assert not stale_journal.exists()
    assert hashlib.sha256(backup.read_bytes()).hexdigest() == backup_sha

    connection = sqlite3.connect(target)
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("SELECT owner, name FROM repos").fetchall() == [("owner", "repo")]
    finally:
        connection.close()


def test_restore_backup_rejects_newer_schema(tmp_path: Path) -> None:
    future = tmp_path / "future.db"
    connection = sqlite3.connect(future)
    try:
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        connection.commit()
    finally:
        connection.close()

    target = tmp_path / "target.db"
    with pytest.raises(BackupError, match="newer"):
        restore_backup(future, target)
    assert not target.exists()


def test_restore_backup_rejects_bad_checksum_and_malformed_file(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "igiddeck.db"
    _seed_current_database(db_path)
    backup = create_backup(db_path, tmp_path / "backups")
    with backup.open("ab") as handle:
        handle.write(b"tampered bytes")

    with pytest.raises(BackupError, match="checksum"):
        restore_backup(backup, tmp_path / "target.db")

    malformed = tmp_path / "malformed.db"
    malformed.write_bytes(b"not a sqlite database at all")
    with pytest.raises(BackupError):
        restore_backup(malformed, tmp_path / "target2.db")


def test_restore_older_schema_backup_then_migrate_preserves_data(tmp_path: Path) -> None:
    v1_path = tmp_path / "v1.db"
    _make_v1_database(v1_path)
    backup = create_backup(v1_path, tmp_path / "backups")

    manifest = _manifest_for(backup)
    assert manifest["schema_version"] == 1
    assert manifest["repo_count"] == 1

    restored = tmp_path / "restored.db"
    assert restore_backup(backup, restored) == 1

    Database(restored).migrate()

    connection = sqlite3.connect(restored)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("SELECT owner, name FROM repos").fetchall() == [("owner", "repo")]
    finally:
        connection.close()

    connection = sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
    finally:
        connection.close()


def test_pre_migration_backup_skips_missing_fresh_and_current(tmp_path: Path) -> None:
    backups = tmp_path / "backups"

    assert pre_migration_backup(tmp_path / "missing.db", backups) is None
    assert not backups.exists()

    current = tmp_path / "current.db"
    _seed_current_database(current)
    assert pre_migration_backup(current, backups) is None
    assert not backups.exists()

    v1_path = tmp_path / "v1.db"
    _make_v1_database(v1_path)
    backup = pre_migration_backup(v1_path, backups)

    assert backup is not None
    assert backup.exists()
    assert backup.name.startswith("pre-migrate-igiddeck-v1-")
    assert Path(str(backup) + ".json").exists()


def test_pre_migration_backup_prunes_to_three_and_keeps_manual_backups(tmp_path: Path) -> None:
    v1_path = tmp_path / "v1.db"
    _make_v1_database(v1_path)
    backups = tmp_path / "backups"

    manual = create_backup(v1_path, backups)
    created: list[Path] = []
    for _ in range(5):
        backup = pre_migration_backup(v1_path, backups)
        assert backup is not None
        created.append(backup)

    remaining = sorted(backups.glob("pre-migrate-*.db"))
    manifests = sorted(backups.glob("pre-migrate-*.db.json"))
    assert len(remaining) == 3
    assert len(manifests) == 3
    assert set(remaining) == set(created[-3:])

    pruned = set(created) - set(remaining)
    assert len(pruned) == 2
    for path in pruned:
        assert not path.exists()
        assert not Path(str(path) + ".json").exists()

    assert manual.exists()
    assert Path(str(manual) + ".json").exists()
    for path in remaining:
        assert Path(str(path) + ".json").exists()


def test_database_migrate_creates_pre_migration_backup(tmp_path: Path) -> None:
    v1_path = tmp_path / "legacy.db"
    _make_v1_database(v1_path)
    backups = tmp_path / "backups"

    Database(v1_path).migrate(backups_dir=backups)

    connection = sqlite3.connect(v1_path)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("SELECT owner, name FROM repos").fetchall() == [("owner", "repo")]
    finally:
        connection.close()

    pre_migrate = list(backups.glob("pre-migrate-*.db"))
    assert len(pre_migrate) == 1
    manifest = _manifest_for(pre_migrate[0])
    assert manifest["schema_version"] == 1
    assert manifest["repo_count"] == 1

    connection = sqlite3.connect(pre_migrate[0].as_uri() + "?mode=ro", uri=True)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute("SELECT owner, name FROM repos").fetchall() == [("owner", "repo")]
    finally:
        connection.close()


def test_migrate_on_current_database_does_not_create_backup(tmp_path: Path) -> None:
    current = tmp_path / "current.db"
    _seed_current_database(current)
    backups = tmp_path / "backups"

    Database(current).migrate(backups_dir=backups)

    assert not backups.exists()


def test_create_backup_same_prefix_in_same_second_produces_distinct_files(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "igiddeck.db"
    _seed_current_database(db_path)
    backups = tmp_path / "backups"

    first = create_backup(db_path, backups, prefix="backup")
    second = create_backup(db_path, backups, prefix="backup")

    assert first != second
    assert first.exists()
    assert second.exists()
    assert _manifest_for(first)["sha256"] == hashlib.sha256(first.read_bytes()).hexdigest()
    assert _manifest_for(second)["sha256"] == hashlib.sha256(second.read_bytes()).hexdigest()


def test_concurrent_migrate_serializes_and_migrates_once(tmp_path: Path) -> None:
    v1_path = tmp_path / "concurrent.db"
    _make_v1_database(v1_path)
    backups = tmp_path / "backups"
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def run_migrate() -> None:
        barrier.wait()
        try:
            Database(v1_path).migrate(backups_dir=backups)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run_migrate) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []

    connection = sqlite3.connect(v1_path)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("SELECT owner, name FROM repos").fetchall() == [("owner", "repo")]
    finally:
        connection.close()

    pre_migrate = list(backups.glob("pre-migrate-*.db"))
    assert len(pre_migrate) == 1
    assert _manifest_for(pre_migrate[0])["schema_version"] == 1
