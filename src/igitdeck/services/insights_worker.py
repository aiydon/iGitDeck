"""Single-thread background queue for git-derived repository insights."""

from __future__ import annotations

import logging
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)


class InsightsRefresher(Protocol):
    def refresh(self, repo_id: int, *, bare: Path, branch: str, commit_sha: str) -> None: ...


@dataclass(frozen=True, slots=True)
class _InsightsJob:
    repo_id: int
    bare: Path
    branch: str
    commit_sha: str


class InsightsWorker:
    """Coalesces pending work per repository and never blocks a sync slot.

    The thread is a daemon: a restart may drop pending work, and the startup
    warmup (or the next detail view) rebuilds anything whose trend no longer
    matches the mirrored commit.
    """

    def __init__(self, trends: InsightsRefresher) -> None:
        self._trends = trends
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._queue: deque[int] = deque()
        self._jobs: dict[int, _InsightsJob] = {}
        self._stopping = False
        self._thread = threading.Thread(
            target=self._run,
            name="igitdeck-insights",
            daemon=True,
        )
        self._thread.start()

    def submit(self, repo_id: int, *, bare: Path, branch: str, commit_sha: str) -> None:
        job = _InsightsJob(repo_id=repo_id, bare=bare, branch=branch, commit_sha=commit_sha)
        with self._condition:
            if repo_id not in self._jobs:
                self._queue.append(repo_id)
            self._jobs[repo_id] = job
            self._condition.notify()

    def close(self) -> None:
        with self._condition:
            self._stopping = True
            self._queue.clear()
            self._jobs.clear()
            self._condition.notify_all()

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._queue and not self._stopping:
                    self._condition.wait()
                if self._stopping and not self._queue:
                    return
                repo_id = self._queue.popleft()
                job = self._jobs.pop(repo_id)
            try:
                self._trends.refresh(
                    job.repo_id,
                    bare=job.bare,
                    branch=job.branch,
                    commit_sha=job.commit_sha,
                )
            except Exception:
                logger.exception("background insights failed for repo %s", job.repo_id)
