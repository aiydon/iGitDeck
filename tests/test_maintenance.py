from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

import igitdeck.maintenance as maintenance
from igitdeck.db.database import Database
from igitdeck.db.schema import MIGRATIONS, SCHEMA_VERSION
from igitdeck.models.repo import Platform, RepoIdentity, RepoSource
from igitdeck.services.container import Container


@pytest.fixture
def wired(container: Container, monkeypatch: pytest.MonkeyPatch) -> Container:
    settings = container.settings
    monkeypatch.setattr(maintenance, "load_settings", lambda: settings)
    monkeypatch.setattr(maintenance, "build_container", lambda _settings: container)
    return container


def make_repo(container: Container, name: str = "removable") -> int:
    record = container.repos.add(
        RepoIdentity(
            platform=Platform.GITHUB,
            owner="local",
            name=name,
            url=f"https://github.com/local/{name}.git",
        ),
        source=RepoSource.MANUAL,
        description=None,
        added_at=datetime.now(UTC),
    )
    return record.id


def clone_bare(wired: Container, source: Path, git, name: str = "removable") -> Path:
    repo_id = make_repo(wired, name)
    bare = wired.paths.bare_repo(Platform.GITHUB, "local", name)
    bare.parent.mkdir(parents=True, exist_ok=True)
    git(source, "clone", "--bare", "-q", ".", str(bare))
    return repo_id


def schema_version(path: Path) -> int:
    connection = sqlite3.connect(path)
    try:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])
    finally:
        connection.close()


def copy_database(source: Path, target: Path, version: int) -> Path:
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
    connection = sqlite3.connect(target)
    try:
        connection.execute(f"PRAGMA user_version = {version}")
        connection.commit()
    finally:
        connection.close()
    return target


def make_v1_database(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        for statement in MIGRATIONS[1]:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO repos (platform, owner, name, url, source, status, added_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "github",
                "local",
                "older",
                "https://github.com/local/older.git",
                "manual",
                "pending",
                1,
            ),
        )
        connection.execute("PRAGMA user_version = 1")
        connection.commit()


def backup_database(wired: Container, target_dir: Path, name: str) -> tuple[int, Path]:
    from igitdeck.db.backup import create_backup

    repo_id = make_repo(wired, name)
    backup = create_backup(wired.paths.db_path, target_dir, prefix="manual")
    return repo_id, backup


def test_remove_deletes_repository_and_disk(wired: Container) -> None:
    repo_id = make_repo(wired)
    bare = wired.paths.bare_repo(Platform.GITHUB, "local", "removable")
    bare.mkdir(parents=True)
    (bare / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    assert maintenance.main(["remove", str(repo_id)]) == 0

    assert wired.repos.get(repo_id) is None
    assert not bare.exists()


def test_remove_refuses_while_syncing_without_force(
    wired: Container, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_id = make_repo(wired)
    wired.repos.mark_syncing(repo_id, datetime.now(UTC))

    assert maintenance.main(["remove", str(repo_id)]) == 1
    assert "--force" in capsys.readouterr().err
    assert wired.repos.get(repo_id) is not None

    assert maintenance.main(["remove", str(repo_id), "--force"]) == 0
    assert wired.repos.get(repo_id) is None


def test_remove_unknown_repository(wired: Container, capsys: pytest.CaptureFixture[str]) -> None:
    assert maintenance.main(["remove", "999"]) == 1
    assert "不存在" in capsys.readouterr().err


def test_compact_prunes_extra_refs(wired: Container, make_git_repo, git, capsys) -> None:
    repo_id = make_repo(wired)
    source = make_git_repo({"a.txt": "a\n"})
    bare = wired.paths.bare_repo(Platform.GITHUB, "local", "removable")
    bare.parent.mkdir(parents=True, exist_ok=True)
    git(source, "clone", "--bare", "-q", ".", str(bare))
    head = git(source, "rev-parse", "HEAD").strip()
    git(bare, "update-ref", "refs/pull/1/head", head)

    assert maintenance.main(["compact", str(repo_id)]) == 0

    assert "refs-1" in capsys.readouterr().out
    refs = git(bare, "for-each-ref", "--format=%(refname)").split()
    assert "refs/pull/1/head" not in refs
    assert "refs/heads/main" in refs


def test_compact_multiple_repos_parallel_with_keep_worktrees(
    wired: Container, make_git_repo, git, capsys
) -> None:
    source = make_git_repo({"a.txt": "a\n"})
    head = git(source, "rev-parse", "HEAD").strip()
    bare_repos = {}
    worktrees = {}
    for name in ("one", "two"):
        clone_bare(wired, source, git, name)
        bare = wired.paths.bare_repo(Platform.GITHUB, "local", name)
        bare_repos[name] = bare
        git(bare, "update-ref", "refs/pull/1/head", head)
        worktree = wired.paths.worktree(Platform.GITHUB, "local", name)
        worktree.parent.mkdir(parents=True, exist_ok=True)
        git(bare, "worktree", "add", "-q", str(worktree), "main")
        worktrees[name] = worktree

    assert maintenance.main(["compact", "--workers", "2", "--keep-worktrees"]) == 0
    out = capsys.readouterr().out
    assert out.count("compacted") == 2
    assert out.count("refs-1") == 2
    assert "worktree-1" not in out
    assert all(worktree.exists() for worktree in worktrees.values())
    for bare in bare_repos.values():
        refs = git(bare, "for-each-ref", "--format=%(refname)").split()
        assert "refs/pull/1/head" not in refs
        assert "refs/heads/main" in refs

    assert maintenance.main(["compact", "--workers", "2"]) == 0
    out = capsys.readouterr().out
    assert out.count("compacted") == 2
    assert out.count("worktree-1") == 2
    assert all(not worktree.exists() for worktree in worktrees.values())
    for bare in bare_repos.values():
        refs = git(bare, "for-each-ref", "--format=%(refname)").split()
        assert "refs/pull/1/head" not in refs
        assert "refs/heads/main" in refs


def test_compact_runs_pack_and_gc_when_pack_exists(
    wired: Container, make_git_repo, git, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_id = make_repo(wired)
    source = make_git_repo({"a.txt": "a\n"})
    bare = wired.paths.bare_repo(Platform.GITHUB, "local", "removable")
    bare.parent.mkdir(parents=True, exist_ok=True)
    git(source, "clone", "--bare", "-q", ".", str(bare))
    git(bare, "repack", "-a", "-d", "-q")
    calls: list[str] = []
    monkeypatch.setattr(wired.git, "pack_refs", lambda _bare: calls.append("pack_refs"))
    monkeypatch.setattr(wired.git, "gc", lambda _bare: calls.append("gc"))

    assert maintenance.main(["compact", str(repo_id)]) == 0
    assert calls == ["pack_refs", "gc"]


def test_compact_skips_gc_when_no_packs_or_refs(
    wired: Container, git, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_id = make_repo(wired)
    bare = wired.paths.bare_repo(Platform.GITHUB, "local", "removable")
    bare.mkdir(parents=True)
    git(bare, "init", "--bare", "-q")
    calls: list[str] = []
    monkeypatch.setattr(wired.git, "pack_refs", lambda _bare: calls.append("pack_refs"))
    monkeypatch.setattr(wired.git, "gc", lambda _bare: calls.append("gc"))

    assert maintenance.main(["compact", str(repo_id)]) == 0
    assert calls == []


def test_compact_counts_failures(
    wired: Container, make_git_repo, git, capsys: pytest.CaptureFixture[str]
) -> None:
    source = make_git_repo({"a.txt": "a\n"})
    clone_bare(wired, source, git, "good")
    make_repo(wired, "broken")
    broken = wired.paths.bare_repo(Platform.GITHUB, "local", "broken")
    broken.mkdir(parents=True)

    assert maintenance.main(["compact", "--workers", "2"]) == 1
    captured = capsys.readouterr()
    assert "compacted" in captured.out
    assert "broken" in captured.err


def test_backup_writes_to_default_dir(wired: Container, capsys) -> None:
    assert maintenance.main(["backup"]) == 0
    out = capsys.readouterr().out
    files = sorted(path for path in wired.paths.backups_dir.iterdir() if path.suffix == ".db")
    assert len(files) == 1
    assert str(files[0]) in out
    assert f"v{SCHEMA_VERSION}" in out


def test_backup_respects_output_dir(wired: Container, tmp_path: Path, capsys) -> None:
    target = tmp_path / "custom-backups"
    assert maintenance.main(["backup", "--output", str(target)]) == 0
    files = sorted(path for path in target.iterdir() if path.suffix == ".db")
    assert len(files) == 1
    out = capsys.readouterr().out
    assert str(files[0]) in out
    assert f"v{SCHEMA_VERSION}" in out


def test_backup_reports_backup_error(
    wired: Container, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    import igitdeck.db.backup as backup_module

    def fail(*_args, **_kwargs):
        raise backup_module.BackupError("磁盘已满")

    monkeypatch.setattr(backup_module, "create_backup", fail)

    assert maintenance.main(["backup", "--output", str(tmp_path / "out")]) == 1
    assert "磁盘已满" in capsys.readouterr().err


def test_restore_restores_database(wired: Container, tmp_path: Path, capsys) -> None:
    from igitdeck.db.backup import create_backup

    repo_id = make_repo(wired)
    backup = create_backup(wired.paths.db_path, tmp_path / "backups", prefix="manual")
    wired.catalog.delete(repo_id)

    assert maintenance.main(["restore", str(backup)]) == 0
    out = capsys.readouterr().out
    assert f"v{SCHEMA_VERSION}" in out
    assert wired.repos.get(repo_id) is not None


def test_restore_older_schema_prints_migration_note(
    wired: Container, tmp_path: Path, capsys
) -> None:
    older = tmp_path / "older.db"
    make_v1_database(older)

    assert maintenance.main(["restore", str(older)]) == 0
    out = capsys.readouterr().out
    assert "v1" in out
    assert "迁移" in out
    assert schema_version(wired.paths.db_path) == 1
    with closing(sqlite3.connect(wired.paths.db_path)) as connection:
        assert connection.execute("SELECT name FROM repos").fetchall() == [("older",)]

    Database(wired.paths.db_path).migrate()
    assert schema_version(wired.paths.db_path) == SCHEMA_VERSION
    with closing(sqlite3.connect(wired.paths.db_path)) as connection:
        assert connection.execute("SELECT name FROM repos").fetchall() == [("older",)]


def test_restore_rejects_newer_schema(wired: Container, tmp_path: Path, capsys) -> None:
    newer = copy_database(wired.paths.db_path, tmp_path / "newer.db", SCHEMA_VERSION + 1)

    assert maintenance.main(["restore", str(newer)]) == 1
    assert capsys.readouterr().err
    assert schema_version(wired.paths.db_path) == SCHEMA_VERSION


def test_restore_rejects_corrupt_or_missing_backup(
    wired: Container, tmp_path: Path, capsys
) -> None:
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database")

    assert maintenance.main(["restore", str(corrupt)]) == 1
    assert capsys.readouterr().err
    assert maintenance.main(["restore", str(tmp_path / "missing.db")]) == 1
    assert capsys.readouterr().err


def test_backup_does_not_migrate_older_schema_database(
    wired: Container, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = wired.paths.db_path
    make_v1_database(db_path)

    assert maintenance.main(["backup"]) == 0

    backup = next(path for path in wired.paths.backups_dir.iterdir() if path.suffix == ".db")
    assert schema_version(backup) == 1
    assert schema_version(db_path) == 1
    with closing(sqlite3.connect(backup)) as connection:
        assert connection.execute("SELECT name FROM repos").fetchall() == [("older",)]
    assert "v1" in capsys.readouterr().out


def test_restore_recovers_when_current_database_is_corrupt(
    wired: Container, tmp_path: Path, capsys
) -> None:
    repo_id, backup = backup_database(wired, tmp_path / "backups", "recoverable")
    db_path = wired.paths.db_path
    for suffix in ("", "-wal", "-shm"):
        db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
    db_path.write_bytes(b"not a sqlite database")

    assert maintenance.main(["restore", str(backup)]) == 0

    assert schema_version(db_path) == SCHEMA_VERSION
    assert wired.repos.get(repo_id) is not None
    assert capsys.readouterr().err == ""


def test_restore_recovers_when_current_database_has_newer_schema(
    wired: Container, tmp_path: Path, capsys
) -> None:
    repo_id, backup = backup_database(wired, tmp_path / "backups", "recoverable")
    db_path = wired.paths.db_path
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        connection.commit()

    assert maintenance.main(["restore", str(backup)]) == 0

    assert schema_version(db_path) == SCHEMA_VERSION
    assert wired.repos.get(repo_id) is not None
    assert capsys.readouterr().err == ""
