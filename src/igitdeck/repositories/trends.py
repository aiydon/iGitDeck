"""Persisted git-derived series: line trend, weekly activity, churn, authors."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date

from pydantic import BaseModel

from igitdeck.clock import from_epoch, to_epoch, utcnow
from igitdeck.db.database import Database
from igitdeck.models.repo import (
    Contributor,
    DayActivity,
    MonthChurn,
    RepoLineTrend,
    TrendPoint,
)
from igitdeck.repositories.aggregates import add_repo_activity, subtract_repo_activity


class TrendRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def save(
        self,
        repo_id: int,
        *,
        commit_sha: str,
        points: Sequence[TrendPoint],
        activity: Sequence[DayActivity] = (),
        churn: Sequence[MonthChurn] = (),
        contributors: Sequence[Contributor] = (),
        note: str | None = None,
        format_version: int = 0,
    ) -> None:
        def encode(items: Sequence[BaseModel]) -> str:
            return json.dumps(
                [item.model_dump(mode="json") for item in items],
                ensure_ascii=False,
                separators=(",", ":"),
            )

        with self.db.transaction() as connection:
            owner = connection.execute(
                """
                SELECT t.commit_sha AS trend_commit,
                       r.commit_sha AS repo_commit,
                       r.status AS repo_status
                FROM repos r
                LEFT JOIN repo_trends t ON t.repo_id = r.id
                WHERE r.id = ?
                """,
                (repo_id,),
            ).fetchone()
            old_matched = (
                owner is not None
                and owner["repo_status"] == "ready"
                and owner["trend_commit"] is not None
                and owner["trend_commit"] == owner["repo_commit"]
            )
            if old_matched:
                subtract_repo_activity(connection, repo_id)
            connection.execute(
                """
                INSERT INTO repo_trends (
                    repo_id, commit_sha, generated_at,
                    points, activity, churn, contributors, note, format_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo_id) DO UPDATE SET
                    commit_sha = excluded.commit_sha,
                    generated_at = excluded.generated_at,
                    points = excluded.points,
                    activity = excluded.activity,
                    churn = excluded.churn,
                    contributors = excluded.contributors,
                    note = excluded.note,
                    format_version = excluded.format_version
                """,
                (
                    repo_id,
                    commit_sha,
                    to_epoch(utcnow()),
                    encode(points),
                    encode(activity),
                    encode(churn),
                    encode(contributors),
                    note,
                    format_version,
                ),
            )
            connection.execute("DELETE FROM repo_activity WHERE repo_id = ?", (repo_id,))
            connection.executemany(
                """
                INSERT INTO repo_activity (repo_id, day, commits)
                VALUES (?, ?, ?)
                ON CONFLICT(repo_id, day) DO UPDATE SET commits = excluded.commits
                """,
                [(repo_id, day.day.isoformat(), day.commits) for day in activity],
            )
            if (
                owner is not None
                and owner["repo_status"] == "ready"
                and commit_sha == owner["repo_commit"]
            ):
                add_repo_activity(connection, repo_id)

    def exists(self, repo_id: int) -> bool:
        with self.db.connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM repo_trends WHERE repo_id = ?", (repo_id,)
            ).fetchone()
        return row is not None

    def clear(self, repo_id: int) -> None:
        """Drop insights for a repository whose mirror is gone or reset."""
        with self.db.transaction() as connection:
            current = connection.execute(
                """
                SELECT r.commit_sha AS repo_commit,
                       r.status AS repo_status,
                       t.commit_sha AS trend_commit
                FROM repos r
                LEFT JOIN repo_trends t ON t.repo_id = r.id
                WHERE r.id = ?
                """,
                (repo_id,),
            ).fetchone()
            if (
                current is not None
                and current["repo_status"] == "ready"
                and current["trend_commit"] is not None
                and current["trend_commit"] == current["repo_commit"]
            ):
                subtract_repo_activity(connection, repo_id)
            connection.execute("DELETE FROM repo_activity WHERE repo_id = ?", (repo_id,))
            connection.execute("DELETE FROM repo_trends WHERE repo_id = ?", (repo_id,))

    def get(self, repo_id: int) -> RepoLineTrend | None:
        with self.db.connection() as connection:
            row = connection.execute(
                """
                SELECT commit_sha, generated_at, points, activity, churn, contributors, note,
                       format_version
                FROM repo_trends
                WHERE repo_id = ?
                """,
                (repo_id,),
            ).fetchone()
        return self._record(row) if row else None

    def current_all(self) -> list[RepoLineTrend]:
        """Series for repositories whose stored commit is still the mirrored one."""
        with self.db.connection() as connection:
            rows = connection.execute(
                """
                SELECT t.commit_sha, t.generated_at, t.points, t.activity, t.churn,
                       t.contributors, t.note, t.format_version
                FROM repo_trends t
                JOIN repos r ON r.id = t.repo_id AND r.commit_sha = t.commit_sha
                """
            ).fetchall()
        return [self._record(row) for row in rows]

    def activity_totals(self, start_day: date, end_day: date) -> dict[date, int]:
        """Daily commits for the dashboard over the requested range."""
        with self.db.connection() as connection:
            rows = connection.execute(
                """
                SELECT day, commits
                FROM dashboard_activity
                WHERE day >= ? AND day <= ?
                """,
                (start_day.isoformat(), end_day.isoformat()),
            ).fetchall()
        return {date.fromisoformat(row["day"]): int(row["commits"]) for row in rows}

    @staticmethod
    def _record(row) -> RepoLineTrend:
        generated_at = from_epoch(row["generated_at"])
        if generated_at is None:
            raise RuntimeError("repo_trends row has an invalid generated_at")
        return RepoLineTrend(
            commit_sha=row["commit_sha"],
            generated_at=generated_at,
            points=[TrendPoint.model_validate(item) for item in json.loads(row["points"])],
            activity=[
                DayActivity.model_validate(item) for item in json.loads(row["activity"] or "[]")
            ],
            churn=[MonthChurn.model_validate(item) for item in json.loads(row["churn"] or "[]")],
            contributors=[
                Contributor.model_validate(item) for item in json.loads(row["contributors"] or "[]")
            ],
            note=row["note"],
            format_version=row["format_version"],
        )
