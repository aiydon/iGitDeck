from __future__ import annotations

import threading
import time
from pathlib import Path

from igitdeck.services.insights_worker import InsightsWorker


class ControlledTrends:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.started = threading.Event()
        self.release = threading.Event()

    def refresh(self, repo_id: int, *, bare: Path, branch: str, commit_sha: str) -> None:
        del repo_id, bare, branch
        self.calls.append(commit_sha)
        self.started.set()
        self.release.wait(2)


def test_insights_worker_coalesces_pending_work() -> None:
    trends = ControlledTrends()
    worker = InsightsWorker(trends)
    try:
        worker.submit(1, bare=Path("/tmp/a"), branch="main", commit_sha="first")
        assert trends.started.wait(2)
        worker.submit(1, bare=Path("/tmp/a"), branch="main", commit_sha="second")
        worker.submit(1, bare=Path("/tmp/a"), branch="main", commit_sha="third")
        trends.release.set()

        deadline = time.monotonic() + 2
        while len(trends.calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert trends.calls == ["first", "third"]
    finally:
        worker.close()
