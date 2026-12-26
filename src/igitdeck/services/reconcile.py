"""Reconcile derived stats with the mirrors that are actually ready.

Statistics and dashboard totals describe ready mirrors only. A repository that
failed mid-sync, was reset to pending, or whose mirror was deleted outside the
normal flow must not keep contributing old line counts or disk sizes. This pass
is DB-first and fast: it drops derived data for non-ready rows and for ready
rows whose mirror directory no longer exists.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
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

        if record.status is not RepoStatus.READY:
            container.stats.clear(record.id)
            container.trends.clear(record.id)
            result.cleared += 1
            continue

        bare = container.paths.bare_repo(record.platform, record.owner, record.name)
        stale_snapshot = snapshot is not None and snapshot.commit_sha != record.commit_sha
        if not bare.is_dir() or stale_snapshot:
            container.stats.clear(record.id)
            container.trends.clear(record.id)
            result.cleared += 1

    if result.cleared:
        logger.info("reconciled derived data: cleared=%s", result.cleared)
    return result
