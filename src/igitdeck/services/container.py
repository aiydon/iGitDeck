"""Explicit composition root for services. No module-level singletons."""

from __future__ import annotations

from igitdeck.config import Settings
from igitdeck.db.database import Database
from igitdeck.git import GitClient
from igitdeck.paths import StoragePaths
from igitdeck.repositories.repos import RepoRepository
from igitdeck.repositories.stats import StatsRepository
from igitdeck.repositories.sync_runs import SyncRunRepository
from igitdeck.repositories.trends import TrendRepository
from igitdeck.services.catalog import CatalogService
from igitdeck.services.coordinator import SyncCoordinator
from igitdeck.services.dashboard import DashboardService
from igitdeck.services.files import FileService
from igitdeck.services.git_http import GitHttpService
from igitdeck.services.history import CommitService
from igitdeck.services.insights_worker import InsightsWorker
from igitdeck.services.metadata import MetadataClient
from igitdeck.services.policy import SyncPolicy
from igitdeck.services.progress import ProgressTracker
from igitdeck.services.readme import ReadmeService
from igitdeck.services.scheduler import SyncScheduler
from igitdeck.services.stats_collector import SccStatsCollector
from igitdeck.services.sync import SyncService
from igitdeck.services.tree import TreeService
from igitdeck.services.trends import TrendService


class Container:
    def __init__(
        self,
        *,
        settings: Settings,
        paths: StoragePaths,
        db: Database,
        git: GitClient,
        repos: RepoRepository,
        stats: StatsRepository,
        sync_runs: SyncRunRepository,
        trends: TrendService,
        progress: ProgressTracker,
        history: CommitService,
        tree: TreeService,
        policy: SyncPolicy,
        readme: ReadmeService,
        files: FileService,
        metadata: MetadataClient,
        sync: SyncService,
        insights: InsightsWorker | None,
        coordinator: SyncCoordinator,
        scheduler: SyncScheduler,
        catalog: CatalogService,
        dashboard: DashboardService,
        git_http: GitHttpService,
    ) -> None:
        self.settings = settings
        self.paths = paths
        self.db = db
        self.git = git
        self.repos = repos
        self.stats = stats
        self.sync_runs = sync_runs
        self.trends = trends
        self.progress = progress
        self.history = history
        self.tree = tree
        self.policy = policy
        self.readme = readme
        self.files = files
        self.metadata = metadata
        self.sync = sync
        self.insights = insights
        self.coordinator = coordinator
        self.scheduler = scheduler
        self.catalog = catalog
        self.dashboard = dashboard
        self.git_http = git_http


def build_container(settings: Settings) -> Container:
    paths = StoragePaths(root=settings.data_dir)
    db = Database(paths.db_path)
    repos = RepoRepository(db)
    stats = StatsRepository(db)
    sync_runs = SyncRunRepository(db)
    trend_repository = TrendRepository(db)
    readme = ReadmeService(
        max_bytes=settings.readme_max_bytes,
        index_max_chars=settings.readme_index_max_chars,
    )
    metadata = MetadataClient(
        enabled=settings.fetch_metadata,
        timeout_seconds=settings.metadata_timeout_seconds,
    )
    min_free_bytes = settings.min_free_disk_mb * 1024 * 1024
    git = GitClient(
        settings.git_timeout_seconds,
        idle_timeout_seconds=settings.git_idle_timeout_seconds,
        min_free_bytes=min_free_bytes,
        gc_timeout_seconds=settings.git_timeout_seconds * 4,
    )
    files = FileService(repos, paths, git)
    policy = SyncPolicy(
        interval_seconds=settings.sync_interval_minutes * 60,
        retry_base_seconds=settings.sync_retry_base_minutes * 60,
        retry_max_seconds=settings.sync_retry_max_minutes * 60,
    )
    trends = TrendService(git, trend_repository, max_commits=settings.git_insights_max_commits)
    progress = ProgressTracker()
    insights = InsightsWorker(trends) if settings.background_insights else None
    history = CommitService(git, paths)
    tree = TreeService(git, paths)
    collector = SccStatsCollector(settings.scc_binary, settings.scc_timeout_seconds)
    sync = SyncService(
        repos=repos,
        stats=stats,
        runs=sync_runs,
        paths=paths,
        git=git,
        collector=collector,
        readme=readme,
        metadata=metadata,
        trends=trends,
        progress=progress,
        min_free_disk_bytes=min_free_bytes,
        keep_worktrees=settings.keep_worktrees,
        insights_worker=insights,
    )
    coordinator = SyncCoordinator(sync, settings.sync_concurrency, progress)
    scheduler = SyncScheduler(
        coordinator=coordinator,
        repos=repos,
        runs=sync_runs,
        policy=policy,
        poll_seconds=settings.scheduler_poll_seconds,
        batch_size=settings.sync_batch_size,
        stale_after_seconds=settings.sync_stale_after_seconds,
    )
    catalog = CatalogService(
        repos=repos,
        stats=stats,
        readme=readme,
        paths=paths,
        git=git,
        metadata=metadata,
        trends=trends,
        progress=progress,
        history=history,
        policy=policy,
        auto_sync=settings.auto_sync,
    )
    dashboard = DashboardService(
        repos=repos,
        stats=stats,
        runs=sync_runs,
        catalog=catalog,
        trends=trends,
        policy=policy,
        auto_sync=settings.auto_sync,
    )
    git_http = GitHttpService(
        repos=repos,
        paths=paths,
        concurrency=settings.git_http_concurrency,
        timeout_seconds=settings.git_http_timeout_seconds,
        max_request_bytes=settings.git_http_max_request_bytes,
    )
    return Container(
        settings=settings,
        paths=paths,
        db=db,
        git=git,
        repos=repos,
        stats=stats,
        sync_runs=sync_runs,
        trends=trends,
        progress=progress,
        history=history,
        tree=tree,
        policy=policy,
        readme=readme,
        files=files,
        metadata=metadata,
        sync=sync,
        insights=insights,
        coordinator=coordinator,
        scheduler=scheduler,
        catalog=catalog,
        dashboard=dashboard,
        git_http=git_http,
    )
