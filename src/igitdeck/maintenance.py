"""Operator-only maintenance commands, deliberately not exposed over HTTP.

The dashboard is shared on an intranet without authentication, so removing a
mirror must stay an operator action on the host, not a web endpoint.
"""

from __future__ import annotations

import argparse
import shutil
import sys

from igitdeck.config import load_settings
from igitdeck.git import GitCommandError
from igitdeck.logging_setup import configure_logging
from igitdeck.models.repo import RepoStatus
from igitdeck.services.container import Container, build_container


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

    args = parser.parse_args(argv)
    settings = load_settings()
    configure_logging(
        settings.log_level,
        log_path=settings.logs_dir / "maintenance.log",
        max_bytes=settings.log_max_bytes,
        backup_count=settings.log_backups,
    )

    container = build_container(settings)
    container.paths.ensure()
    container.db.migrate()

    if args.command == "compact":
        return _compact(container, args.repo_id)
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


def _compact(container: Container, repo_id: int | None) -> int:
    if repo_id is not None:
        record = container.repos.get(repo_id)
        if record is None:
            print(f"仓库 {repo_id} 不存在", file=sys.stderr)
            return 1
        records = [record]
    else:
        records = container.repos.all_records()

    compacted = failed = 0
    for record in records:
        bare = container.paths.bare_repo(record.platform, record.owner, record.name)
        if not bare.is_dir():
            continue
        try:
            removed = container.git.prune_extra_refs(bare)
            had_keep = container.git.clean_pack_garbage(bare)
            worktree = container.paths.worktree(record.platform, record.owner, record.name)
            had_worktree = worktree.exists()
            if had_worktree:
                shutil.rmtree(worktree, ignore_errors=True)
            container.git.pack_refs(bare)
            container.git.gc(bare)
        except GitCommandError as exc:
            failed += 1
            print(f"{record.full_name}: {exc}", file=sys.stderr, flush=True)
        else:
            compacted += 1
            print(
                f"{record.full_name}: refs-{removed} keep-{int(had_keep)} "
                f"worktree-{int(had_worktree)} compacted",
                flush=True,
            )
    print(f"已完成 {compacted} 个镜像，失败 {failed} 个", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
