from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from igitdeck.models.repo import (
    LanguageStat,
    Platform,
    RepoIdentity,
    RepoQuery,
    RepoSource,
    RepoStatus,
)
from igitdeck.models.sync import SyncRunStatus, SyncTrigger
from igitdeck.services.container import Container
from igitdeck.services.policy import SyncPolicy
from tests.conftest import FakeStatsCollector


def add_local_repo(container: Container, source: Path, name: str = "demo"):
    identity = RepoIdentity(
        platform=Platform.GITHUB,
        owner="local",
        name=name,
        url=source.as_uri(),
    )
    return container.repos.add(
        identity,
        source=RepoSource.MANUAL,
        description="Local test repository",
        added_at=datetime.now(UTC),
    )


def test_sync_clones_updates_and_indexes(
    container: Container,
    fake_collector: FakeStatsCollector,
    make_git_repo,
    git,
    repo_runs,
) -> None:
    source = make_git_repo(
        {
            "README.md": "# Demo\n\nunique-index-token\n\n![logo](logo.png)\n",
            "logo.png": "not-really-a-png",
            "app.py": "print('one')\n",
        }
    )
    container.sync.collector = fake_collector
    record = add_local_repo(container, source)

    container.sync.sync(record.id, SyncTrigger.MANUAL)

    synced = container.repos.get(record.id)
    assert synced is not None
    assert synced.status is RepoStatus.READY
    assert synced.default_branch == "main"
    assert synced.readme_path == "README.md"
    assert synced.readme_text is not None
    assert "unique-index-token" in synced.readme_text
    assert synced.last_commit_at is not None
    assert synced.last_synced_at is not None
    assert synced.error_message is None

    bare = container.paths.bare_repo(synced.platform, synced.owner, synced.name)
    worktree = container.paths.worktree(synced.platform, synced.owner, synced.name)
    assert (bare / "HEAD").is_file()
    assert not worktree.exists()
    assert container.files.read(record.id, "app.py")[0] == b"print('one')\n"

    snapshot = container.stats.latest(record.id)
    assert snapshot is not None
    assert snapshot.code_lines == 10
    assert snapshot.comment_lines == 2
    assert snapshot.blank_lines == 3
    assert snapshot.file_count == 1
    assert snapshot.disk_bytes > 0
    assert snapshot.languages[0].name == "Python"

    runs = repo_runs(record.id, 10)
    assert len(runs) == 1
    assert runs[0].status is SyncRunStatus.SUCCESS
    assert runs[0].duration_seconds is not None

    search = container.catalog.list_repos(RepoQuery(q="unique-index-token"))
    assert search.total == 1
    detail = container.catalog.detail(record.id)
    assert detail.readme is not None
    assert f"/api/repos/{record.id}/raw/logo.png" in detail.readme.html
    assert "<h1>Demo</h1>" in detail.readme.html
    assert len(detail.trend) == 1

    first_commit = git(source, "rev-parse", "HEAD").strip()
    (source / "app.py").write_text("print('two')\nprint('three')\n", encoding="utf-8")
    (source / "new.txt").write_text("new file", encoding="utf-8")
    git(source, "add", ".")
    git(source, "commit", "-qm", "update")
    second_commit = git(source, "rev-parse", "HEAD").strip()

    container.sync.sync(record.id, SyncTrigger.SCHEDULED)

    updated = container.repos.get(record.id)
    assert updated is not None
    assert updated.status is RepoStatus.READY
    assert container.files.read(record.id, "app.py")[0].count(b"print") == 2
    assert container.files.read(record.id, "new.txt")[0] == b"new file"
    assert not worktree.exists()

    detail = container.catalog.detail(record.id)
    assert len(detail.trend) == 2
    assert detail.trend[0].commit_sha == first_commit
    assert detail.trend[1].commit_sha == second_commit
    assert "sync_runs" not in detail.model_dump()


def test_sync_failure_is_recorded_and_backoff_applies(
    container: Container,
    tmp_path: Path,
    fake_collector: FakeStatsCollector,
    repo_runs,
) -> None:
    container.sync.collector = fake_collector
    missing = tmp_path / "missing-source"
    identity = RepoIdentity(
        platform=Platform.GITHUB,
        owner="local",
        name="broken",
        url=missing.as_uri(),
    )
    record = container.repos.add(
        identity,
        source=RepoSource.MANUAL,
        description=None,
        added_at=datetime.now(UTC),
    )

    container.sync.sync(record.id, SyncTrigger.MANUAL)

    failed = container.repos.get(record.id)
    assert failed is not None
    assert failed.status is RepoStatus.ERROR
    assert failed.consecutive_failures == 1
    assert failed.error_message
    assert container.stats.latest(record.id) is None
    runs = repo_runs(record.id, 10)
    assert len(runs) == 1
    assert runs[0].status is SyncRunStatus.FAILED

    policy = SyncPolicy(
        interval_seconds=3600,
        retry_base_seconds=300,
        retry_max_seconds=1200,
    )
    assert failed.last_attempt_at is not None
    not_yet = failed.last_attempt_at + timedelta(seconds=60)
    later = failed.last_attempt_at + timedelta(seconds=301)
    assert not policy.is_due(failed, not_yet)
    assert policy.is_due(failed, later)


def test_pack_cleanup_removes_keep_and_tmp_packs_without_gc(
    container: Container, monkeypatch, tmp_path: Path
) -> None:
    bare = container.paths.root / "mirror.git"
    pack_dir = bare / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    (pack_dir / "tmp_pack_abc").write_bytes(b"x")
    (pack_dir / "tmp_idx_abc").write_bytes(b"x")
    (pack_dir / "pack-123.keep").write_text("x", encoding="utf-8")
    (pack_dir / "pack-123.pack").write_bytes(b"x")

    gc_calls: list[Path] = []
    monkeypatch.setattr(container.git, "gc", lambda path: gc_calls.append(path))

    container.sync._cleanup_before_fetch(bare)
    assert sorted(p.name for p in pack_dir.iterdir()) == ["pack-123.pack"]
    assert gc_calls == []


def test_pack_cleanup_never_raises(container: Container, monkeypatch, tmp_path: Path) -> None:
    bare = tmp_path / "mirror.git"

    def fail_cleanup(path: Path) -> bool:
        raise OSError("disk failure")

    monkeypatch.setattr(container.git, "clean_pack_garbage", fail_cleanup)

    container.sync._remove_pack_debris(bare)


def test_recovering_interrupted_sync_state(container: Container, repo_runs) -> None:
    source = container.paths.root / "never-cloned"
    identity = RepoIdentity(
        platform=Platform.GITHUB,
        owner="local",
        name="interrupted",
        url=source.as_uri(),
    )
    record = container.repos.add(
        identity,
        source=RepoSource.MANUAL,
        description=None,
        added_at=datetime.now(UTC),
    )
    container.repos.mark_syncing(record.id, datetime.now(UTC))
    run_id = container.sync_runs.start(
        record.id,
        trigger=SyncTrigger.SCHEDULED,
        started_at=datetime.now(UTC),
    )

    assert container.repos.recover_interrupted() == 1
    assert container.sync_runs.recover_interrupted(datetime.now(UTC)) == 1

    recovered = container.repos.get(record.id)
    assert recovered is not None
    assert recovered.status is RepoStatus.PENDING
    assert recovered.last_attempt_at is None
    runs = repo_runs(record.id, 10)
    assert len(runs) == 1
    assert runs[0].id == run_id
    assert runs[0].status is SyncRunStatus.FAILED
    assert runs[0].finished_at is not None


def test_fake_language_override(container: Container) -> None:
    collector = FakeStatsCollector(
        [LanguageStat(name="Rust", code=7, comment=1, blank=0, files=2, percent=100.0)]
    )
    collected = collector.collect(container.paths.root, disk_roots=[])
    assert [(item.name, item.code) for item in collected.languages] == [("Rust", 7)]


def test_interrupted_first_fetch_resumes_instead_of_recloning(
    container: Container, fake_collector, make_git_repo
) -> None:
    import subprocess

    container.sync.collector = fake_collector
    source = container.paths.root / "late-source"
    identity = RepoIdentity(
        platform=Platform.GITHUB,
        owner="local",
        name="resumable",
        url=source.as_uri(),
    )
    record = container.repos.add(
        identity,
        source=RepoSource.MANUAL,
        description=None,
        added_at=datetime.now(UTC),
    )

    container.sync.sync(record.id, SyncTrigger.MANUAL)

    failed = container.repos.get(record.id)
    assert failed is not None
    assert failed.status is RepoStatus.ERROR
    assert "/" not in (failed.error_message or "")

    bare = container.paths.bare_repo(Platform.GITHUB, "local", "resumable")
    assert (bare / "config").is_file()

    source.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "T"],
    ):
        subprocess.run(["git", *args], cwd=source, check=True, capture_output=True)
    (source / "README.md").write_text("# later\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=source, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=source, check=True, capture_output=True)

    container.sync.sync(record.id, SyncTrigger.MANUAL)

    ready = container.repos.get(record.id)
    assert ready is not None
    assert ready.status is RepoStatus.READY
    assert (bare / "refs").is_dir()


def test_sync_refuses_when_disk_space_is_low(
    container: Container,
    fake_collector: FakeStatsCollector,
    make_git_repo,
    repo_runs,
) -> None:
    source = make_git_repo({"README.md": "# demo\n"})
    container.sync.collector = fake_collector
    container.sync.min_free_disk_bytes = 10**18
    record = add_local_repo(container, source, name="lowdisk")

    container.sync.sync(record.id, SyncTrigger.MANUAL)

    failed = container.repos.get(record.id)
    assert failed is not None
    assert failed.status is RepoStatus.ERROR
    assert "磁盘空间不足" in (failed.error_message or "")
    bare = container.paths.bare_repo(failed.platform, failed.owner, failed.name)
    assert not bare.exists()
    runs = repo_runs(record.id, 10)
    assert len(runs) == 1
    assert runs[0].status is SyncRunStatus.FAILED


def test_unchanged_sync_skips_fetch_when_refs_match(
    container: Container,
    fake_collector: FakeStatsCollector,
    make_git_repo,
    monkeypatch,
) -> None:
    source = make_git_repo({"app.py": "print('one')\n"})
    container.sync.collector = fake_collector
    record = add_local_repo(container, source, name="refs-match")
    container.sync.sync(record.id, SyncTrigger.MANUAL)

    def fail_fetch(*args, **kwargs):
        raise AssertionError("--git-dir fetch should be skipped when refs match")

    monkeypatch.setattr(container.sync.git, "fetch", fail_fetch)
    container.sync.sync(record.id, SyncTrigger.SCHEDULED)

    assert container.repos.get(record.id).status is RepoStatus.READY  # type: ignore[union-attr]


def test_keep_worktrees_reuses_checkout_for_incremental_sync(
    container: Container,
    fake_collector: FakeStatsCollector,
    make_git_repo,
    git,
) -> None:
    source = make_git_repo({"app.py": "print('one')\n"})
    container.sync.collector = fake_collector
    container.sync.keep_worktrees = True
    record = add_local_repo(container, source, name="reuse-tree")

    container.sync.sync(record.id, SyncTrigger.MANUAL)
    synced = container.repos.get(record.id)
    assert synced is not None
    worktree = container.paths.worktree(synced.platform, synced.owner, synced.name)
    assert worktree.is_dir()

    (source / "app.py").write_text("print('two')\nprint('three')\n", encoding="utf-8")
    git(source, "add", ".")
    git(source, "commit", "-qm", "update")
    container.sync.sync(record.id, SyncTrigger.SCHEDULED)

    assert fake_collector.calls == 2
    assert worktree.is_dir()
    assert (worktree / "app.py").read_text(encoding="utf-8") == "print('two')\nprint('three')\n"


def test_unchanged_sync_skips_worktree_and_scc(
    container: Container,
    fake_collector: FakeStatsCollector,
    make_git_repo,
) -> None:
    source = make_git_repo({"app.py": "print('one')\n"})
    container.sync.collector = fake_collector
    record = add_local_repo(container, source, name="steady")

    container.sync.sync(record.id, SyncTrigger.MANUAL)
    assert fake_collector.calls == 1
    first = container.repos.get(record.id)
    assert first is not None and first.last_synced_at is not None

    container.sync.sync(record.id, SyncTrigger.SCHEDULED)

    assert fake_collector.calls == 1
    worktree = container.paths.worktree(first.platform, first.owner, first.name)
    assert not worktree.exists()
    again = container.repos.get(record.id)
    assert again is not None
    assert again.status is RepoStatus.READY
    assert again.commit_sha == first.commit_sha
