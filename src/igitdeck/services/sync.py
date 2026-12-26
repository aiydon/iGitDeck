"""Clone/fetch a repository, refresh its worktree, snapshot code stats."""

from __future__ import annotations

import logging
import shutil
import time
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from igitdeck.clock import from_epoch, utcnow
from igitdeck.git import GitClient, GitCommandError, RemoteRefs
from igitdeck.models.repo import RepoIdentity, RepoRecord, RepoStats, RepoStatus
from igitdeck.models.sync import SyncPhase, SyncRunStatus, SyncTrigger
from igitdeck.paths import StoragePaths
from igitdeck.repositories.repos import RepoRepository
from igitdeck.repositories.stats import StatsRepository
from igitdeck.repositories.sync_runs import SyncRunRepository
from igitdeck.services.insights_worker import InsightsWorker
from igitdeck.services.metadata import MetadataClient
from igitdeck.services.progress import ProgressTracker
from igitdeck.services.readme import ReadmeService, ReadmeSource
from igitdeck.services.stats_collector import StatsCollector, directory_size
from igitdeck.services.sync_errors import describe_sync_error
from igitdeck.services.trends import TrendService

logger = logging.getLogger(__name__)

# Maps git's own progress phases onto the overall 0-100 sync bar.
_GIT_PHASE_SCALE: dict[str, tuple[int, int, str]] = {
    "enumerating objects": (2, 8, "枚举对象"),
    "counting objects": (8, 20, "统计对象"),
    "compressing objects": (20, 34, "压缩对象"),
    "receiving objects": (34, 86, "接收对象"),
    "resolving deltas": (86, 90, "解析增量"),
    "updating references": (90, 91, "更新引用"),
}


def scale_git_progress(git_phase: str, percent: int) -> tuple[int, str]:
    """Map a git phase percentage onto the overall bar and a UI label."""
    start, end, label = _GIT_PHASE_SCALE.get(git_phase.lower(), (5, 86, git_phase))
    return start + round((end - start) * min(percent, 100) / 100), label


class _Mirror(BaseModel):
    """The bare mirror and worktree after the remote has been fetched."""

    model_config = ConfigDict(frozen=True)

    bare: Path
    worktree: Path
    branch: str
    commit_sha: str


class _Capture(BaseModel):
    """Everything a successful sync publishes, before any database write."""

    model_config = ConfigDict(frozen=True)

    branch: str
    commit_sha: str
    last_commit_at: datetime
    stats: RepoStats
    readme: ReadmeSource
    description: str | None


class SyncService:
    def __init__(
        self,
        *,
        repos: RepoRepository,
        stats: StatsRepository,
        runs: SyncRunRepository,
        paths: StoragePaths,
        git: GitClient,
        collector: StatsCollector,
        readme: ReadmeService,
        metadata: MetadataClient,
        trends: TrendService,
        progress: ProgressTracker,
        min_free_disk_bytes: int = 0,
        keep_worktrees: bool = False,
        insights_worker: InsightsWorker | None = None,
    ) -> None:
        self.repos = repos
        self.stats = stats
        self.runs = runs
        self.paths = paths
        self.git = git
        self.collector = collector
        self.readme = readme
        self.metadata = metadata
        self.trends = trends
        self.progress = progress
        self.min_free_disk_bytes = min_free_disk_bytes
        self.keep_worktrees = keep_worktrees
        self.insights_worker = insights_worker

    def sync(self, repo_id: int, trigger: SyncTrigger) -> None:
        repo = self.repos.get(repo_id)
        if repo is None:
            logger.warning("skip sync: repository %s no longer exists", repo_id)
            return

        self.progress.update(repo_id, phase=SyncPhase.QUEUED, percent=0)
        started_at = utcnow()
        started = time.monotonic()
        run_id = self.runs.start(repo_id, trigger=trigger, started_at=started_at)
        self.repos.mark_syncing(repo_id, started_at)
        commit_sha: str | None = None
        mirror: _Mirror | None = None
        worktree_ready = False

        try:
            self._ensure_disk_space()
            mirror = self._update_bare(repo)
            commit_sha = mirror.commit_sha
            if self._unchanged(repo, mirror):
                self._record_unchanged(repo, mirror)
                self.runs.finish(
                    run_id,
                    status=SyncRunStatus.SUCCESS,
                    finished_at=utcnow(),
                    message=f"{mirror.branch} @ {mirror.commit_sha[:10]} (未变更)",
                    commit_sha=mirror.commit_sha,
                )
                self.progress.clear(repo_id)
                logger.info(
                    "unchanged %s/%s @ %s (%.1fs)",
                    repo.owner,
                    repo.name,
                    mirror.commit_sha[:10],
                    time.monotonic() - started,
                )
                return
            self.progress.update(repo_id, phase=SyncPhase.WORKTREE, percent=94)
            self._refresh_worktree(mirror)
            worktree_ready = not self.keep_worktrees
            self.progress.update(repo_id, phase=SyncPhase.ANALYZING, percent=96)
            capture = self._capture(repo, mirror)
            # README and scc need a checkout; keeping it lets the next sync
            # update incrementally instead of extracting and deleting the whole
            # tree on slow disks.
            if not self.keep_worktrees:
                self._discard_worktree(mirror)
            worktree_ready = False
            self.progress.update(repo_id, phase=SyncPhase.ANALYZING, percent=99)

            self._persist(repo_id, capture)
            self.runs.finish(
                run_id,
                status=SyncRunStatus.SUCCESS,
                finished_at=utcnow(),
                message=f"{capture.branch} @ {capture.commit_sha[:10]}",
                commit_sha=capture.commit_sha,
            )
            # The repository is ready; git insights are derived data and must
            # not keep the progress bar alive after the status flips.
            self.progress.clear(repo_id)
            if self.insights_worker is None:
                self.trends.refresh(
                    repo_id,
                    bare=mirror.bare,
                    branch=mirror.branch,
                    commit_sha=mirror.commit_sha,
                )
            else:
                self.insights_worker.submit(
                    repo_id,
                    bare=mirror.bare,
                    branch=mirror.branch,
                    commit_sha=mirror.commit_sha,
                )
            logger.info(
                "synced %s/%s @ %s in %.1fs (%s files, %s code lines)",
                repo.owner,
                repo.name,
                capture.commit_sha[:10],
                time.monotonic() - started,
                capture.stats.file_count,
                capture.stats.code_lines,
            )
        except Exception as exc:  # every failure belongs in the run log
            if mirror is not None and worktree_ready:
                self._discard_worktree(mirror)
            self._cleanup_after_failure(repo)
            self._record_failure(repo, run_id, commit_sha, exc)
        finally:
            if mirror is not None and worktree_ready:
                self._discard_worktree(mirror)
            self.progress.clear(repo_id)

    def _update_bare(self, repo: RepoRecord) -> _Mirror:
        bare = self.paths.bare_repo(repo.platform, repo.owner, repo.name)
        worktree = self.paths.worktree(repo.platform, repo.owner, repo.name)
        bare.parent.mkdir(parents=True, exist_ok=True)
        worktree.parent.mkdir(parents=True, exist_ok=True)
        # Legacy one-shot clones left staging directories behind when killed.
        for stale in bare.parent.glob(f"{bare.name}.tmp-*"):
            shutil.rmtree(stale, ignore_errors=True)

        # A mirror with an origin is resumed: fetch keeps already downloaded
        # objects, so an interrupted multi-GB clone continues where it stopped.
        first_attempt = not self.git.has_origin(bare)
        if first_attempt:
            # Wiping the mirror invalidates everything derived from it. Leaving
            # old snapshots behind would keep failed repositories' code lines
            # and disk size in the dashboard totals.
            self.stats.clear(repo.id)
            self.trends.clear(repo.id)
            shutil.rmtree(bare, ignore_errors=True)
            phase = SyncPhase.CLONING
            self.progress.update(repo.id, phase=phase, percent=1, detail="初始化镜像")
            self.git.init_mirror(repo.url, bare)
        else:
            # A previous attempt may have been interrupted after git finalized a
            # pack but before refs were updated; remove temp packs and stale
            # `.keep` markers before retrying. Full compaction stays in
            # `maintenance compact` so a sync worker never blocks on gc.
            self._cleanup_before_fetch(bare)
            phase = SyncPhase.FETCHING
            self.progress.update(repo.id, phase=phase, percent=1, detail="检查更新")

        callback = lambda raw, percent: self._report_git(  # noqa: E731
            repo.id, phase, raw, percent
        )
        remote = self.git.remote_refs(repo.url)
        branch = self._resolve_default_branch(repo, bare, remote)
        branch_ref = f"refs/heads/{branch}"
        fetch_needed = first_attempt or branch_ref not in remote.refs
        if not fetch_needed:
            # One ls-remote already tells whether any served ref moved; avoiding
            # a full fetch keeps unchanged repositories at network round-trip cost.
            fetch_needed = self.git.local_refs(bare) != remote.refs
        if fetch_needed:
            # Pull the default branch first on a fresh mirror: if the full fetch
            # is interrupted, this ref is kept and the retry negotiates from it.
            if not self.git.has_ref(bare, branch_ref):
                self.progress.update(repo.id, phase=phase, percent=1, detail="抓取默认分支")
                self.git.fetch_ref(bare, branch, on_progress=callback)
            self.git.fetch(bare, on_progress=callback)
        self.progress.update(repo.id, phase=phase, percent=92)

        self.git.set_default_branch(bare, branch)
        return _Mirror(
            bare=bare,
            worktree=worktree,
            branch=branch,
            commit_sha=self.git.rev_parse(bare, f"refs/heads/{branch}"),
        )

    def _unchanged(self, repo: RepoRecord, mirror: _Mirror) -> bool:
        """Stats and git insights only depend on the commit; reuse them if it did not move."""
        if repo.status is not RepoStatus.READY or repo.commit_sha != mirror.commit_sha:
            return False
        snapshot = self.stats.latest(repo.id)
        return snapshot is not None and snapshot.commit_sha == mirror.commit_sha

    def _record_unchanged(self, repo: RepoRecord, mirror: _Mirror) -> None:
        last_commit_at = repo.last_commit_at
        if last_commit_at is None:
            last_commit_at = from_epoch(self.git.commit_time(mirror.bare, mirror.commit_sha))
        self.repos.mark_success(
            repo.id,
            synced_at=utcnow(),
            default_branch=mirror.branch,
            commit_sha=mirror.commit_sha,
            last_commit_at=last_commit_at or utcnow(),
            readme_path=repo.readme_path,
            readme_text=repo.readme_text,
            description=repo.description,
        )
        self.stats.update_disk_bytes(
            repo.id,
            mirror.commit_sha,
            directory_size(mirror.bare / "objects"),
        )

    def _capture(self, repo: RepoRecord, mirror: _Mirror) -> _Capture:
        # Only the bare mirror persists; the temporary checkout is not disk usage.
        collected = self.collector.collect(mirror.worktree, disk_roots=[mirror.bare / "objects"])
        readme = self.readme.inspect(mirror.worktree)
        description = repo.description or self.metadata.fetch_description(
            RepoIdentity(
                platform=repo.platform,
                owner=repo.owner,
                name=repo.name,
                url=repo.url,
            )
        )
        commit_epoch = self.git.commit_time(mirror.bare, mirror.commit_sha)
        last_commit_at = from_epoch(commit_epoch)
        if last_commit_at is None:
            raise RuntimeError("git returned an invalid commit timestamp")

        return _Capture(
            branch=mirror.branch,
            commit_sha=mirror.commit_sha,
            last_commit_at=last_commit_at,
            stats=RepoStats.from_languages(
                captured_at=utcnow(),
                commit_sha=mirror.commit_sha,
                languages=collected.languages,
                disk_bytes=collected.disk_bytes,
            ),
            readme=readme,
            description=description,
        )

    def _persist(self, repo_id: int, capture: _Capture) -> None:
        self.stats.add_snapshot(repo_id, capture.stats)
        self.repos.mark_success(
            repo_id,
            synced_at=utcnow(),
            default_branch=capture.branch,
            commit_sha=capture.commit_sha,
            last_commit_at=capture.last_commit_at,
            readme_path=capture.readme.path,
            readme_text=capture.readme.text,
            description=capture.description,
        )

    def _record_failure(
        self,
        repo: RepoRecord,
        run_id: int,
        commit_sha: str | None,
        exc: BaseException,
    ) -> None:
        message = describe_sync_error(exc)
        logger.exception("sync failed for %s/%s", repo.owner, repo.name)
        try:
            self.repos.mark_failure(repo.id, message)
            self.runs.finish(
                run_id,
                status=SyncRunStatus.FAILED,
                finished_at=utcnow(),
                message=message,
                commit_sha=commit_sha,
            )
        except Exception:
            logger.exception("failed to record sync failure for repo %s", repo.id)

    def _report_git(self, repo_id: int, phase: SyncPhase, git_phase: str, percent: int) -> None:
        scaled, label = scale_git_progress(git_phase, percent)
        self.progress.update(repo_id, phase=phase, percent=scaled, detail=label)

    def _resolve_default_branch(self, repo: RepoRecord, bare: Path, remote: RemoteRefs) -> str:
        if remote.branch:
            return remote.branch
        if repo.default_branch:
            return repo.default_branch
        branch = self.git.local_default_branch(bare)
        if branch is None:
            raise RuntimeError("无法确定仓库默认分支")
        return branch

    def _ensure_disk_space(self) -> None:
        if self.min_free_disk_bytes and not self._disk_has_room():
            raise RuntimeError("磁盘剩余空间不足，已跳过同步")

    def _disk_has_room(self) -> bool:
        try:
            free = shutil.disk_usage(self.paths.root).free
        except OSError:
            return True
        return free >= self.min_free_disk_bytes

    def _cleanup_before_fetch(self, bare: Path) -> None:
        self._remove_pack_debris(bare)

    def _cleanup_after_failure(self, repo: RepoRecord) -> None:
        bare = self.paths.bare_repo(repo.platform, repo.owner, repo.name)
        if bare.is_dir():
            self._remove_pack_debris(bare)

    def _remove_pack_debris(self, bare: Path) -> None:
        try:
            had_keep = self.git.clean_pack_garbage(bare)
            if had_keep:
                # Full compaction is operator-driven (`maintenance compact`),
                # never part of normal sync cleanup.
                logger.info("removed stale .keep markers from packs in %s", bare)
        except Exception:
            logger.exception("failed to clean pack debris in %s", bare)

    def _discard_worktree(self, mirror: _Mirror) -> None:
        worktree = mirror.worktree
        if not worktree.exists():
            return
        try:
            self.git.remove_worktree(mirror.bare, worktree)
        except GitCommandError as exc:
            logger.debug("git worktree remove failed for %s: %s", worktree, exc)
            shutil.rmtree(worktree, ignore_errors=True)
            try:
                self.git.prune_worktrees(mirror.bare)
            except GitCommandError:
                logger.debug("worktree prune failed for %s", mirror.bare)

    def _refresh_worktree(self, mirror: _Mirror) -> None:
        worktree = mirror.worktree
        if worktree.exists() and (worktree / ".git").exists():
            try:
                self.git.update_worktree(worktree, mirror.commit_sha)
                return
            except GitCommandError as exc:
                logger.warning("worktree refresh failed, recreating: %s", exc)
                shutil.rmtree(worktree, ignore_errors=True)
        elif worktree.exists():
            shutil.rmtree(worktree, ignore_errors=True)

        self.git.prune_worktrees(mirror.bare)
        self.git.add_worktree(mirror.bare, worktree, mirror.commit_sha)
