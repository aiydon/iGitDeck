"""Operator-only maintenance commands, deliberately not exposed over HTTP.

The dashboard is shared on an intranet without authentication, so removing a
mirror must stay an operator action on the host, not a web endpoint.
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from igitdeck.config import Settings, load_settings
from igitdeck.git import GitCommandError
from igitdeck.logging_setup import configure_logging
from igitdeck.models.repo import RepoStatus
from igitdeck.paths import StoragePaths
from igitdeck.services.container import Container, build_container
from igitdeck.services.reconcile import reconcile_derived
from igitdeck.services.stats_collector import directory_size


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="iGitDeck operator maintenance")
    subcommands = parser.add_subparsers(dest="command", required=True)

    remove = subcommands.add_parser("remove", help="delete a repository and its mirror")
    remove.add_argument("repo_id", type=int)
    remove.add_argument(
        "--force",
        action="store_true",
        help="also remove a repository that is currently syncing",
    )
    compact = subcommands.add_parser(
        "compact",
        help="prune extra refs and temp packs, then repack mirrors",
    )
    compact.add_argument("repo_id", nargs="?", type=int, help="only compact this repository")
    compact.add_argument(
        "--workers",
        type=int,
        default=1,
        help="number of mirrors to compact in parallel (default 1)",
    )
    compact.add_argument(
        "--keep-worktrees",
        action="store_true",
        help="do not delete temporary worktrees while compacting",
    )
    backup = subcommands.add_parser("backup", help="back up the SQLite database")
    backup.add_argument(
        "--output",
        type=Path,
        default=None,
        help="directory to write the backup into (default: data backups directory)",
    )
    restore = subcommands.add_parser("restore", help="restore the SQLite database from a backup")
    restore.add_argument("backup", type=Path, help="backup file to restore")
    subcommands.add_parser(
        "reconcile",
        help="drop stats whose mirror is gone and refresh mirror sizes",
    )

    args = parser.parse_args(argv)
    settings = load_settings()
    configure_logging(
        settings.log_level,
        log_path=settings.logs_dir / "maintenance.log",
        max_bytes=settings.log_max_bytes,
        backup_count=settings.log_backups,
    )

    if args.command == "backup":
        return _backup(settings, args.output)
    if args.command == "restore":
        return _restore(settings, args.backup)

    container = build_container(settings)
    container.paths.ensure()
    container.db.migrate(backups_dir=container.paths.backups_dir)

    if args.command == "compact":
        return _compact(container, args.repo_id, args.workers, args.keep_worktrees)
    if args.command == "reconcile":
        result = reconcile_derived(container)
        print(f"已清理 {result.cleared} 个失效统计，刷新 {result.refreshed} 个镜像大小")
        return 0
    return _remove(container, args.repo_id, args.force)


def _remove(container: Container, repo_id: int, force: bool) -> int:
    repo = container.repos.get(repo_id)
    if repo is None:
        print(f"仓库 {repo_id} 不存在", file=sys.stderr)
        return 1
    if repo.status is RepoStatus.SYNCING and not force:
        print(f"{repo.full_name} 正在同步；确认后使用 --force", file=sys.stderr)
        return 1

    container.catalog.delete(repo.id)
    print(f"已删除 {repo.full_name}（数据库记录与镜像）")
    return 0


def _backup(settings: Settings, output: Path | None) -> int:
    from igitdeck.db.backup import BackupError, create_backup

    paths = StoragePaths(root=settings.data_dir)
    target_dir = output if output is not None else paths.backups_dir
    try:
        destination = create_backup(paths.db_path, target_dir, prefix="manual")
    except BackupError as exc:
        print(f"备份失败: {exc}", file=sys.stderr)
        return 1
    version = _schema_version(destination)
    print(f"已备份数据库到 {destination}（schema v{version}）")
    return 0


def _restore(settings: Settings, backup_path: Path) -> int:
    from igitdeck.db.backup import BackupError, restore_backup
    from igitdeck.db.schema import SCHEMA_VERSION

    paths = StoragePaths(root=settings.data_dir)
    try:
        version = restore_backup(backup_path, paths.db_path)
    except BackupError as exc:
        print(f"恢复失败: {exc}", file=sys.stderr)
        return 1
    print(f"已从 {backup_path} 恢复数据库（schema v{version}）")
    if version < SCHEMA_VERSION:
        print(f"当前程序 schema 为 v{SCHEMA_VERSION}，旧版本数据库将在下次启动时自动迁移")
    return 0


def _schema_version(path: Path) -> int:
    connection = sqlite3.connect(path)
    try:
        row = connection.execute("PRAGMA user_version").fetchone()
    finally:
        connection.close()
    return int(row[0]) if row is not None else 0


def _compact(container: Container, repo_id: int | None, workers: int, keep_worktrees: bool) -> int:
    if repo_id is not None:
        record = container.repos.get(repo_id)
        if record is None:
            print(f"仓库 {repo_id} 不存在", file=sys.stderr)
            return 1
        records = [record]
    else:
        records = container.repos.all_records()

    targets = [
        record
        for record in records
        if container.paths.bare_repo(record.platform, record.owner, record.name).is_dir()
    ]
    workers = max(1, workers)
    if workers == 1 or len(targets) <= 1:
        results = [_compact_one(container, record, keep_worktrees) for record in targets]
    else:
        with ThreadPoolExecutor(max_workers=min(workers, len(targets))) as executor:
            futures = [
                executor.submit(_compact_one, container, record, keep_worktrees)
                for record in targets
            ]
            results = [future.result() for future in futures]

    compacted = failed = 0
    for message, is_error in results:
        if is_error:
            failed += 1
            print(message, file=sys.stderr, flush=True)
        else:
            compacted += 1
            print(message, flush=True)
    print(f"已完成 {compacted} 个镜像，失败 {failed} 个", flush=True)
    return 1 if failed else 0


def _compact_one(container: Container, record, keep_worktrees: bool) -> tuple[str, bool]:
    git = container.git
    paths = container.paths
    bare = paths.bare_repo(record.platform, record.owner, record.name)
    try:
        removed = git.prune_extra_refs(bare)
        had_keep = git.clean_pack_garbage(bare)
        worktree = paths.worktree(record.platform, record.owner, record.name)
        had_worktree = worktree.exists()
        removed_worktree = had_worktree and not keep_worktrees
        if removed_worktree:
            shutil.rmtree(worktree, ignore_errors=True)
        if removed or had_keep or _pack_count(bare) > 0:
            git.pack_refs(bare)
            git.gc(bare)
        if record.commit_sha:
            container.stats.update_disk_bytes(
                record.id, record.commit_sha, directory_size(bare / "objects")
            )
    except GitCommandError as exc:
        return f"{record.full_name}: {exc}", True
    return (
        f"{record.full_name}: refs-{removed} keep-{int(had_keep)} "
        f"worktree-{int(removed_worktree)} compacted",
        False,
    )


def _pack_count(bare: Path) -> int:
    pack_dir = bare / "objects" / "pack"
    if not pack_dir.is_dir():
        return 0
    return sum(
        1 for entry in pack_dir.iterdir() if entry.is_file() and entry.name.endswith(".pack")
    )


if __name__ == "__main__":
    sys.exit(main())
