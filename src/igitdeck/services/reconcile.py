"""Reconcile derived stats with the mirrors that still exist on disk.

A mirror can disappear outside the normal sync flow (manual cleanup, disk
repair, an interrupted fresh clone). Statistics and git insights derived from
that mirror must not linger in the dashboard totals, and mirror sizes can be
stale after an operator compaction. This pass is cheap: it only stats mirror
paths and, for not-yet-ready repositories, verifies the mirrored commit.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from igitdeck.models.repo import RepoStatus

if TYPE_CHECKING:
    from igitdeck.services.container import Container

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ReconcileResult:
    cleared: int = 0
    refreshed: int = 0


def reconcile_derived(container: Container) -> ReconcileResult:
    result = ReconcileResult()
    for record in container.repos.all_records():
        snapshot = container.stats.latest(record.id)
        has_trend = container.trends.trends.exists(record.id)
        if snapshot is None and not has_trend:
            continue

        bare = container.paths.bare_repo(record.platform, record.owner, record.name)
        mirror_ok = bare.is_dir()
        if mirror_ok and record.status is not RepoStatus.READY and record.commit_sha:
            mirror_ok = container.git.has_commit(bare, record.commit_sha)

        stale_snapshot = snapshot is not None and snapshot.commit_sha != record.commit_sha
        if not mirror_ok or stale_snapshot:
            container.stats.clear(record.id)
            container.trends.clear(record.id)
            result.cleared += 1
            continue

        if (
            snapshot is not None
            and record.status is not RepoStatus.READY
            and record.commit_sha is not None
        ):
            size = _pack_bytes(bare)
            if size and size != snapshot.disk_bytes:
                container.stats.update_disk_bytes(record.id, record.commit_sha, size)
                result.refreshed += 1

    if result.cleared or result.refreshed:
        logger.info(
            "reconciled derived data: cleared=%s refreshed=%s",
            result.cleared,
            result.refreshed,
        )
    return result


def _pack_bytes(bare: Path) -> int:
    """Sum pack files without walking millions of loose object directories."""
    pack_dir = bare / "objects" / "pack"
    if not pack_dir.is_dir():
        return 0
    total = 0
    for entry in pack_dir.iterdir():
        if entry.is_file() and entry.name.endswith(".pack"):
            try:
                total += entry.stat().st_size
            except OSError:
                continue
    return total
