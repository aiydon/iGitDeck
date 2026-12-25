"""Dashboard aggregates maintained from normalised per-repository rows.

`dashboard_activity` and `language_totals` hold the sums for repositories whose
current snapshot/trend matches the mirrored commit. Updating them by one
repository's rows keeps overview/status/filter reads O(languages + days)
instead of scanning every snapshot and trend on each poll.
"""

from __future__ import annotations

import sqlite3


def subtract_repo_activity(connection: sqlite3.Connection, repo_id: int) -> None:
    """Remove this repository's current `repo_activity` rows from the aggregate."""
    connection.execute(
        """
        UPDATE dashboard_activity
        SET commits = commits - (
            SELECT coalesce(sum(a.commits), 0)
            FROM repo_activity a
            WHERE a.repo_id = ? AND a.day = dashboard_activity.day
        )
        WHERE day IN (SELECT day FROM repo_activity WHERE repo_id = ?)
        """,
        (repo_id, repo_id),
    )
    connection.execute("DELETE FROM dashboard_activity WHERE commits <= 0")


def add_repo_activity(connection: sqlite3.Connection, repo_id: int) -> None:
    """Add this repository's current `repo_activity` rows to the aggregate."""
    connection.execute(
        """
        INSERT INTO dashboard_activity (day, commits)
        SELECT day, sum(commits)
        FROM repo_activity
        WHERE repo_id = ?
        GROUP BY day
        ON CONFLICT(day) DO UPDATE SET commits = commits + excluded.commits
        """,
        (repo_id,),
    )


def subtract_repo_languages(connection: sqlite3.Connection, repo_id: int) -> None:
    """Remove this repository's current `repo_languages` rows from the totals."""
    connection.execute(
        """
        UPDATE language_totals
        SET code_lines = code_lines - (
                SELECT coalesce(sum(l.code), 0)
                FROM repo_languages l
                WHERE l.repo_id = ? AND l.name = language_totals.name
            ),
            files = files - (
                SELECT coalesce(sum(l.files), 0)
                FROM repo_languages l
                WHERE l.repo_id = ? AND l.name = language_totals.name
            ),
            bytes = bytes - (
                SELECT coalesce(sum(l.bytes), 0)
                FROM repo_languages l
                WHERE l.repo_id = ? AND l.name = language_totals.name
            ),
            repos = repos - 1
        WHERE name IN (SELECT name FROM repo_languages WHERE repo_id = ?)
        """,
        (repo_id, repo_id, repo_id, repo_id),
    )
    connection.execute("DELETE FROM language_totals WHERE repos <= 0")


def add_repo_languages(connection: sqlite3.Connection, repo_id: int) -> None:
    """Add this repository's current `repo_languages` rows to the totals."""
    connection.execute(
        """
        INSERT INTO language_totals (name, code_lines, files, bytes, repos)
        SELECT name, sum(code), sum(files), sum(bytes), 1
        FROM repo_languages
        WHERE repo_id = ?
        GROUP BY name
        ON CONFLICT(name) DO UPDATE SET
            code_lines = code_lines + excluded.code_lines,
            files = files + excluded.files,
            bytes = bytes + excluded.bytes,
            repos = repos + excluded.repos
        """,
        (repo_id,),
    )
