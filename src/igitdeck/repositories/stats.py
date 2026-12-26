"""Code statistics snapshots and cross-repository aggregates."""

from __future__ import annotations

from igitdeck.clock import from_epoch, to_epoch
from igitdeck.db.database import Database
from igitdeck.languages import decode_many, encode_many
from igitdeck.models.dashboard import LanguageTotal
from igitdeck.models.repo import RepoStats, SnapshotRecord
from igitdeck.repositories.aggregates import add_repo_languages, subtract_repo_languages
from igitdeck.repositories.sql import LATEST_SNAPSHOT_IDS


def _snapshot_record(row) -> SnapshotRecord:
    base = RepoStats.from_languages(
        captured_at=from_epoch(row["captured_at"]),
        commit_sha=row["commit_sha"],
        languages=decode_many(row["languages"]),
        disk_bytes=row["disk_bytes"],
    )
    return SnapshotRecord(id=row["id"], repo_id=row["repo_id"], **base.model_dump())


class StatsRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def add_snapshot(self, repo_id: int, stats: RepoStats) -> None:
        """Store the current statistics, replacing any previous snapshot.

        Snapshots describe the mirrored commit, not a time series; trends come
        from git history, so keeping older rows would only be stale weight.
        """
        languages = encode_many(stats.languages)
        with self.db.transaction() as connection:
            current = connection.execute(
                """
                SELECT r.commit_sha AS repo_commit,
                       r.status AS repo_status,
                       s.commit_sha AS snapshot_commit
                FROM repos r
                LEFT JOIN repo_snapshots s ON s.repo_id = r.id
                WHERE r.id = ?
                """,
                (repo_id,),
            ).fetchone()
            old_matched = (
                current is not None
                and current["repo_status"] == "ready"
                and current["snapshot_commit"] is not None
                and current["snapshot_commit"] == current["repo_commit"]
            )
            new_matched = (
                current is not None
                and current["repo_status"] == "ready"
                and stats.commit_sha == current["repo_commit"]
            )
            if old_matched:
                subtract_repo_languages(connection, repo_id)
            cursor = connection.execute(
                """
                INSERT INTO repo_snapshots (
                    repo_id, captured_at, commit_sha,
                    code_lines, comment_lines, blank_lines,
                    file_count, disk_bytes, languages
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    repo_id,
                    to_epoch(stats.captured_at),
                    stats.commit_sha,
                    stats.code_lines,
                    stats.comment_lines,
                    stats.blank_lines,
                    stats.file_count,
                    stats.disk_bytes,
                    languages,
                ),
            )
            connection.execute(
                "DELETE FROM repo_snapshots WHERE repo_id = ? AND id != ?",
                (repo_id, cursor.lastrowid),
            )
            connection.execute("DELETE FROM repo_languages WHERE repo_id = ?", (repo_id,))
            connection.executemany(
                """
                INSERT INTO repo_languages (repo_id, name, code, files, bytes)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(repo_id, name) DO UPDATE SET
                    code = excluded.code,
                    files = excluded.files,
                    bytes = excluded.bytes
                """,
                [
                    (
                        repo_id,
                        language.name,
                        language.code,
                        language.files,
                        language.bytes,
                    )
                    for language in stats.languages
                ],
            )
            if new_matched:
                add_repo_languages(connection, repo_id)

    def clear(self, repo_id: int) -> None:
        """Drop derived stats for a repository whose mirror is gone or reset."""
        with self.db.transaction() as connection:
            current = connection.execute(
                """
                SELECT r.commit_sha AS repo_commit,
                       r.status AS repo_status,
                       s.commit_sha AS snapshot_commit
                FROM repos r
                LEFT JOIN repo_snapshots s ON s.repo_id = r.id
                WHERE r.id = ?
                """,
                (repo_id,),
            ).fetchone()
            if (
                current is not None
                and current["repo_status"] == "ready"
                and current["snapshot_commit"] is not None
                and current["snapshot_commit"] == current["repo_commit"]
            ):
                subtract_repo_languages(connection, repo_id)
            connection.execute("DELETE FROM repo_languages WHERE repo_id = ?", (repo_id,))
            connection.execute("DELETE FROM repo_snapshots WHERE repo_id = ?", (repo_id,))

    def update_disk_bytes(self, repo_id: int, commit_sha: str, disk_bytes: int) -> None:
        with self.db.transaction() as connection:
            connection.execute(
                "UPDATE repo_snapshots SET disk_bytes = ? WHERE repo_id = ? AND commit_sha = ?",
                (disk_bytes, repo_id, commit_sha),
            )

    def latest(self, repo_id: int) -> SnapshotRecord | None:
        with self.db.connection() as connection:
            row = connection.execute(
                "SELECT * FROM repo_snapshots WHERE repo_id = ? ORDER BY id DESC LIMIT 1",
                (repo_id,),
            ).fetchone()
        return _snapshot_record(row) if row else None

    def disk_bytes(self) -> int:
        """Total mirror object size of the current snapshots."""
        with self.db.connection() as connection:
            row = connection.execute(
                f"""
                SELECT coalesce(sum(s.disk_bytes), 0) AS disk_bytes
                FROM repo_snapshots s
                JOIN repos r ON r.id = s.repo_id AND r.commit_sha = s.commit_sha
                JOIN ({LATEST_SNAPSHOT_IDS}) latest ON latest.id = s.id
                WHERE r.status = 'ready'
                """
            ).fetchone()
        return int(row["disk_bytes"])

    def language_totals(self) -> list[LanguageTotal]:
        with self.db.connection() as connection:
            rows = connection.execute(
                """
                SELECT
                    name AS language,
                    code_lines,
                    files,
                    bytes,
                    repos
                FROM language_totals
                ORDER BY code_lines DESC, language
                """
            ).fetchall()
        return [
            LanguageTotal(
                name=row["language"],
                code_lines=row["code_lines"],
                files=row["files"],
                bytes=row["bytes"],
                repos=row["repos"],
            )
            for row in rows
        ]
