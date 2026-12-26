from __future__ import annotations

import shutil
from datetime import UTC, datetime

from igitdeck.models.repo import (
    LanguageStat,
    Platform,
    RepoIdentity,
    RepoSource,
    RepoStats,
    RepoStatus,
)
from igitdeck.models.sync import SyncTrigger
from igitdeck.services.container import Container
from igitdeck.services.reconcile import reconcile_derived
from tests.conftest import FakeStatsCollector


def _add_repo(container: Container, name: str):
    return container.repos.add(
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


def _stats(commit: str, disk: int = 1234) -> RepoStats:
    return RepoStats.from_languages(
        captured_at=datetime.now(UTC),
        commit_sha=commit,
        disk_bytes=disk,
        languages=[
            LanguageStat(
                name="Python",
                code=10,
                comment=2,
                blank=3,
                files=1,
                bytes=100,
            )
        ],
    )


def test_reconcile_drops_stats_and_aggregates_for_a_missing_mirror(container: Container) -> None:
    record = _add_repo(container, "ghost")
    container.repos.mark_success(
        record.id,
        synced_at=datetime.now(UTC),
        default_branch="main",
        commit_sha="a" * 40,
        last_commit_at=datetime.now(UTC),
        readme_path=None,
        readme_text=None,
        description=None,
    )
    container.stats.add_snapshot(record.id, _stats("a" * 40))
    assert container.dashboard.overview().total_code_lines == 10
    assert container.dashboard.overview().total_disk_bytes == 1234

    result = reconcile_derived(container)

    assert result.cleared == 1
    assert container.stats.latest(record.id) is None
    overview = container.dashboard.overview()
    assert overview.total_code_lines == 0
    assert overview.total_disk_bytes == 0
    assert container.stats.language_totals() == []


def test_sync_fresh_attempt_clears_old_derived_data(
    container: Container,
    make_git_repo,
) -> None:
    source = make_git_repo({"app.py": "print('old')\n"})
    container.sync.collector = FakeStatsCollector()
    record = container.repos.add(
        RepoIdentity(
            platform=Platform.GITHUB,
            owner="local",
            name="reset",
            url=source.as_uri(),
        ),
        source=RepoSource.MANUAL,
        description=None,
        added_at=datetime.now(UTC),
    )
    container.sync.sync(record.id, SyncTrigger.MANUAL)
    bare = container.paths.bare_repo(record.platform, record.owner, record.name)
    assert container.stats.latest(record.id) is not None

    # Simulate the mirror disappearing (e.g. manual cleanup) and the next
    # fresh clone failing: old stats must not remain in dashboard totals.
    shutil.rmtree(bare)
    shutil.rmtree(source)
    container.sync.sync(record.id, SyncTrigger.MANUAL)

    failed = container.repos.get(record.id)
    assert failed is not None
    assert failed.status is RepoStatus.ERROR
    assert container.stats.latest(record.id) is None
    assert container.stats.language_totals() == []
    assert container.dashboard.overview().total_code_lines == 0
    assert container.dashboard.overview().total_disk_bytes == 0


def test_totals_only_include_ready_repositories(container: Container) -> None:
    record = _add_repo(container, "transitions")
    commit = "a" * 40
    container.repos.mark_success(
        record.id,
        synced_at=datetime.now(UTC),
        default_branch="main",
        commit_sha=commit,
        last_commit_at=datetime.now(UTC),
        readme_path=None,
        readme_text=None,
        description=None,
    )
    container.stats.add_snapshot(record.id, _stats(commit))
    assert container.dashboard.overview().total_code_lines == 10
    assert container.dashboard.overview().total_disk_bytes == 1234

    container.repos.mark_syncing(record.id, datetime.now(UTC))
    assert container.dashboard.overview().total_code_lines == 0
    assert container.dashboard.overview().total_disk_bytes == 0
    assert container.stats.language_totals() == []

    container.repos.mark_success(
        record.id,
        synced_at=datetime.now(UTC),
        default_branch="main",
        commit_sha=commit,
        last_commit_at=datetime.now(UTC),
        readme_path=None,
        readme_text=None,
        description=None,
    )
    assert container.dashboard.overview().total_code_lines == 10
    assert container.stats.language_totals()[0].code_lines == 10

    container.repos.mark_syncing(record.id, datetime.now(UTC))
    container.repos.mark_failure(record.id, "boom")
    assert container.dashboard.overview().total_code_lines == 0
    assert container.dashboard.overview().total_disk_bytes == 0
