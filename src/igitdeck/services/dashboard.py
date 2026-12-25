"""Global overview assembled from repository, snapshot and sync-run aggregates."""

from __future__ import annotations

import threading

from igitdeck.clock import utcnow
from igitdeck.languages import with_shares
from igitdeck.models.dashboard import (
    LanguageSlice,
    Overview,
    SidebarRepo,
    StatusSlice,
    SystemStatus,
)
from igitdeck.models.repo import (
    FacetField,
    RepoQuery,
    RepoStatus,
    SortField,
    SortOrder,
)
from igitdeck.repositories.repos import RepoRepository
from igitdeck.repositories.stats import StatsRepository
from igitdeck.repositories.sync_runs import SyncRunRepository
from igitdeck.services.catalog import CatalogService
from igitdeck.services.policy import SyncPolicy
from igitdeck.services.trends import TrendService

RECENT_SYNC_LIMIT = 6
RECENT_REPO_LIMIT = 5
UPCOMING_SYNC_LIMIT = 3


class DashboardService:
    def __init__(
        self,
        *,
        repos: RepoRepository,
        stats: StatsRepository,
        runs: SyncRunRepository,
        catalog: CatalogService,
        trends: TrendService,
        policy: SyncPolicy,
        auto_sync: bool,
    ) -> None:
        self.repos = repos
        self.stats = stats
        self.runs = runs
        self.catalog = catalog
        self.trends = trends
        self.policy = policy
        self.auto_sync = auto_sync
        self._cache_lock = threading.Lock()
        self._status_cache: tuple[int, SystemStatus] | None = None
        self._overview_cache: tuple[int, Overview] | None = None

    def status(self) -> SystemStatus:
        generation = self.repos.db.generation
        with self._cache_lock:
            cached = self._status_cache
        if cached is not None and cached[0] == generation:
            return cached[1]
        result = self._build_status()
        with self._cache_lock:
            self._status_cache = (generation, result)
        return result

    def _build_status(self) -> SystemStatus:
        counts = self.repos.counts_by(FacetField.STATUS)
        now = utcnow()
        candidates = self.repos.sync_candidates()
        due = sum(1 for repo in candidates if self.policy.is_due(repo, now))
        upcoming = [
            (moment, repo)
            for repo in candidates
            if (moment := self.policy.next_due_at(repo, now)) is not None
        ]
        upcoming.sort(key=lambda item: (item[0], item[1].id))
        next_pair = upcoming[0] if upcoming else None
        disk_bytes = self.stats.disk_bytes()
        language_totals = self.stats.language_totals()

        recent = self.repos.recently_active(12)

        return SystemStatus(
            repo_count=sum(counts.values()),
            ready=counts.get(RepoStatus.READY.value, 0),
            active=counts.get(RepoStatus.SYNCING.value, 0),
            failed=counts.get(RepoStatus.ERROR.value, 0),
            pending=counts.get(RepoStatus.PENDING.value, 0),
            auto_sync=self.auto_sync,
            sync_interval_minutes=self.policy.interval_seconds // 60,
            next_sync_at=next_pair[0] if self.auto_sync and next_pair else None,
            due_now=due,
            total_code_lines=sum(total.code_lines for total in language_totals),
            total_disk_bytes=disk_bytes,
            recent_activity=[
                SidebarRepo(
                    id=repo.id,
                    full_name=repo.full_name,
                    status=repo.status,
                    last_attempt_at=repo.last_attempt_at,
                )
                for repo in recent
            ],
            # Scheduling is off → nothing is "upcoming"; the sidebar says so.
            upcoming=(
                [
                    SidebarRepo(
                        id=repo.id,
                        full_name=repo.full_name,
                        status=repo.status,
                        last_attempt_at=repo.last_attempt_at,
                        next_sync_at=moment,
                    )
                    for moment, repo in upcoming[:UPCOMING_SYNC_LIMIT]
                ]
                if self.auto_sync
                else []
            ),
        )

    def overview(self) -> Overview:
        generation = self.repos.db.generation
        with self._cache_lock:
            cached = self._overview_cache
        if cached is not None and cached[0] == generation:
            return cached[1]
        result = self._build_overview()
        with self._cache_lock:
            self._overview_cache = (generation, result)
        return result

    def _build_overview(self) -> Overview:
        status_counts = self.repos.counts_by(FacetField.STATUS)
        language_totals = self.stats.language_totals()
        languages = with_shares([total.as_stat() for total in language_totals])
        repos_by_language = {total.name: total.repos for total in language_totals}

        recent_repos = self.catalog.list_repos(
            RepoQuery(
                page=1,
                page_size=RECENT_REPO_LIMIT,
                sort=SortField.ADDED_AT,
                order=SortOrder.DESC,
            )
        )

        return Overview(
            repo_count=sum(status_counts.values()),
            total_code_lines=sum(total.code_lines for total in language_totals),
            total_disk_bytes=self.stats.disk_bytes(),
            total_files=sum(total.files for total in language_totals),
            statuses=[
                StatusSlice(status=status, count=status_counts.get(status.value, 0))
                for status in RepoStatus
            ],
            activity=self.trends.aggregate_activity(),
            languages=[
                LanguageSlice(
                    name=language.name,
                    code_lines=language.code,
                    percent=language.percent,
                    repos=repos_by_language.get(language.name, 0),
                )
                for language in languages
            ],
            recent_syncs=self.runs.recent(RECENT_SYNC_LIMIT),
            recent_repos=recent_repos.items,
            generated_at=utcnow(),
        )
