"""Repository rows, filtering, search and sync-state transitions."""

from __future__ import annotations

import sqlite3
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from igitdeck.clock import from_epoch, to_epoch
from igitdeck.db.database import Database
from igitdeck.languages import decode_many
from igitdeck.models.errors import RepoAlreadyExists
from igitdeck.models.repo import (
    FacetField,
    Platform,
    RepoIdentity,
    RepoQuery,
    RepoRecord,
    RepoSource,
    RepoStats,
    RepoStatus,
    RepoWithStats,
    SortField,
    SortOrder,
)
from igitdeck.repositories.aggregates import (
    add_repo_activity,
    add_repo_languages,
    subtract_repo_activity,
    subtract_repo_languages,
)
from igitdeck.repositories.sql import latest_snapshot_join
from igitdeck.search import SNIPPET_ELLIPSIS, SNIPPET_TOKENS, parse_snippet

_REPO_COLUMNS = (
    "id",
    "platform",
    "owner",
    "name",
    "url",
    "source",
    "status",
    "description",
    "default_branch",
    "readme_path",
    "readme_text",
    "last_commit_at",
    "last_synced_at",
    "last_attempt_at",
    "consecutive_failures",
    "error_message",
    "added_at",
    "commit_sha",
)

_REPO_LIGHT_COLUMNS = tuple(column for column in _REPO_COLUMNS if column != "readme_text")

_SNAPSHOT_COLUMNS = (
    "id",
    "repo_id",
    "captured_at",
    "commit_sha",
    "code_lines",
    "comment_lines",
    "blank_lines",
    "file_count",
    "disk_bytes",
    "languages",
)

_SORT_EXPRESSIONS = {
    SortField.ADDED_AT: "r.added_at",
    SortField.LAST_SYNCED_AT: "r.last_synced_at",
    SortField.LAST_COMMIT_AT: "r.last_commit_at",
    SortField.CODE_LINES: "l.code_lines",
    SortField.DISK_BYTES: "l.disk_bytes",
    SortField.NAME: "r.name COLLATE NOCASE",
}


class _ListSource(BaseModel):
    """FROM clause, extra SELECT columns and their bind parameters."""

    model_config = ConfigDict(frozen=True)

    from_sql: str
    select_sql: str
    select_params: tuple[object, ...]
    where_params: tuple[object, ...]


def _repo_select(alias: str = "r", *, include_readme: bool = True) -> str:
    columns = _REPO_COLUMNS if include_readme else _REPO_LIGHT_COLUMNS
    return ", ".join(f"{alias}.{column}" for column in columns)


def _snapshot_select(alias: str = "l", prefix: str = "") -> str:
    return ", ".join(f"{alias}.{column} AS {prefix}{column}" for column in _SNAPSHOT_COLUMNS)


def _repo_record(row: sqlite3.Row) -> RepoRecord:
    columns = row.keys()
    return RepoRecord(
        id=row["id"],
        platform=row["platform"],
        owner=row["owner"],
        name=row["name"],
        url=row["url"],
        source=row["source"],
        status=row["status"],
        description=row["description"],
        default_branch=row["default_branch"],
        readme_path=row["readme_path"],
        readme_text=row["readme_text"] if "readme_text" in columns else None,
        last_commit_at=from_epoch(row["last_commit_at"]),
        last_synced_at=from_epoch(row["last_synced_at"]),
        last_attempt_at=from_epoch(row["last_attempt_at"]),
        consecutive_failures=row["consecutive_failures"],
        error_message=row["error_message"],
        added_at=from_epoch(row["added_at"]),
        commit_sha=row["commit_sha"],
    )


def _stats_from_prefixed_row(row: sqlite3.Row) -> RepoStats | None:
    """Build statistics from the joined snapshot languages.

    Totals are always derived from the languages, so a rescan is never needed
    when the counting rule changes.
    """
    if row["snapshot_id"] is None:
        return None
    return RepoStats.from_languages(
        captured_at=from_epoch(row["snapshot_captured_at"]),
        commit_sha=row["snapshot_commit_sha"],
        languages=decode_many(row["snapshot_languages"]),
        disk_bytes=row["snapshot_disk_bytes"],
    )


class RepoRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def add(
        self,
        identity: RepoIdentity,
        *,
        source: RepoSource,
        description: str | None,
        added_at: datetime,
    ) -> RepoRecord:
        with self.db.transaction() as connection:
            try:
                cursor = connection.execute(
                    """
                    INSERT INTO repos (
                        platform, owner, name, url, source, status, description, added_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        identity.platform.value,
                        identity.owner,
                        identity.name,
                        identity.url,
                        source.value,
                        RepoStatus.PENDING.value,
                        description,
                        to_epoch(added_at),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise RepoAlreadyExists(identity.full_name) from exc
            repo_id = cursor.lastrowid
        if repo_id is None:
            raise RuntimeError("insert did not return a repository id")
        record = self.get(repo_id)
        if record is None:
            raise RuntimeError("repository disappeared immediately after insert")
        return record

    def get(self, repo_id: int) -> RepoRecord | None:
        with self.db.connection() as connection:
            row = connection.execute(
                f"SELECT {_repo_select()} FROM repos r WHERE r.id = ?", (repo_id,)
            ).fetchone()
        return _repo_record(row) if row else None

    def get_by_identity(self, platform: Platform, owner: str, name: str) -> RepoRecord | None:
        with self.db.connection() as connection:
            row = connection.execute(
                f"""
                SELECT {_repo_select()}
                FROM repos r
                WHERE r.platform = ?
                  AND r.owner = ? COLLATE NOCASE
                  AND r.name = ? COLLATE NOCASE
                """,
                (platform.value, owner, name),
            ).fetchone()
        return _repo_record(row) if row else None

    def all_records(self) -> list[RepoRecord]:
        with self.db.connection() as connection:
            rows = connection.execute(
                f"SELECT {_repo_select(include_readme=False)} FROM repos r ORDER BY r.id"
            ).fetchall()
        return [_repo_record(row) for row in rows]

    def list_page(self, query: RepoQuery, fts_query: str | None) -> tuple[list[RepoWithStats], int]:
        source = _list_source(query, fts_query)
        order_sql = self._order_sql(query.sort, query.order)
        offset = (query.page - 1) * query.page_size

        with self.db.connection() as connection:
            total = connection.execute(
                f"SELECT count(*) {source.from_sql}", source.where_params
            ).fetchone()[0]
            rows = connection.execute(
                f"""
                SELECT {_repo_select(include_readme=False)}, {_snapshot_select(prefix="snapshot_")}
                       {source.select_sql}
                {source.from_sql}
                {order_sql}
                LIMIT ? OFFSET ?
                """,
                [*source.select_params, *source.where_params, query.page_size, offset],
            ).fetchall()

        items = [
            RepoWithStats(
                repo=_repo_record(row),
                stats=_stats_from_prefixed_row(row),
                snippet=parse_snippet(row["snippet"] if fts_query else None),
            )
            for row in rows
        ]
        return items, total

    @staticmethod
    def _order_sql(sort: SortField, order: SortOrder) -> str:
        expression = _SORT_EXPRESSIONS[sort]
        direction = "ASC" if order is SortOrder.ASC else "DESC"
        return f"ORDER BY ({expression} IS NULL) ASC, {expression} {direction}, r.id DESC"

    def delete(self, repo_id: int) -> RepoRecord | None:
        with self.db.transaction() as connection:
            row = connection.execute(
                f"SELECT {_repo_select()} FROM repos r WHERE r.id = ?", (repo_id,)
            ).fetchone()
            if row is None:
                return None
            trend = connection.execute(
                "SELECT commit_sha FROM repo_trends WHERE repo_id = ?", (repo_id,)
            ).fetchone()
            if (
                row["status"] == RepoStatus.READY.value
                and trend is not None
                and trend["commit_sha"] == row["commit_sha"]
            ):
                subtract_repo_activity(connection, repo_id)
            snapshot = connection.execute(
                "SELECT commit_sha FROM repo_snapshots WHERE repo_id = ?", (repo_id,)
            ).fetchone()
            if (
                row["status"] == RepoStatus.READY.value
                and snapshot is not None
                and snapshot["commit_sha"] == row["commit_sha"]
            ):
                subtract_repo_languages(connection, repo_id)
            connection.execute("DELETE FROM repos WHERE id = ?", (repo_id,))
        return _repo_record(row)

    def recently_active(self, limit: int) -> list[RepoRecord]:
        with self.db.connection() as connection:
            rows = connection.execute(
                f"""
                SELECT {_repo_select(include_readme=False)}
                FROM repos r
                WHERE r.last_attempt_at IS NOT NULL
                ORDER BY r.last_attempt_at DESC, r.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [_repo_record(row) for row in rows]

    def names_by_ids(self, repo_ids: list[int]) -> dict[int, str]:
        if not repo_ids:
            return {}
        placeholders = ", ".join("?" for _ in repo_ids)
        with self.db.connection() as connection:
            rows = connection.execute(
                f"SELECT id, owner, name FROM repos WHERE id IN ({placeholders})",
                repo_ids,
            ).fetchall()
        return {row["id"]: f"{row['owner']}/{row['name']}" for row in rows}

    def failed_repo_ids(self) -> list[int]:
        with self.db.connection() as connection:
            rows = connection.execute(
                "SELECT id FROM repos WHERE status = ? ORDER BY id",
                (RepoStatus.ERROR.value,),
            ).fetchall()
        return [row["id"] for row in rows]

    def ready_needing_insights(self, insights_version: int) -> list[RepoRecord]:
        """Ready repositories whose stored insights are missing or outdated.

        Outdated includes rows written by an older insights format, so an
        upgrade warms them in the background instead of on first page view.
        """
        with self.db.connection() as connection:
            rows = connection.execute(
                f"""
                SELECT {_repo_select(include_readme=False)}
                FROM repos r
                LEFT JOIN repo_trends t
                    ON t.repo_id = r.id AND t.commit_sha = r.commit_sha
                WHERE r.status = ?
                  AND r.commit_sha IS NOT NULL
                  AND r.default_branch IS NOT NULL
                  AND (t.repo_id IS NULL OR t.format_version < ?)
                ORDER BY r.id
                """,
                (RepoStatus.READY.value, insights_version),
            ).fetchall()
        return [_repo_record(row) for row in rows]

    def sync_candidates(self) -> list[RepoRecord]:
        with self.db.connection() as connection:
            rows = connection.execute(
                f"""
                SELECT {_repo_select(include_readme=False)}
                FROM repos r
                WHERE r.status != ?
                ORDER BY (r.last_attempt_at IS NOT NULL), r.last_attempt_at, r.id
                """,
                (RepoStatus.SYNCING.value,),
            ).fetchall()
        return [_repo_record(row) for row in rows]

    def mark_syncing(self, repo_id: int, started_at: datetime) -> None:
        with self.db.transaction() as connection:
            current = connection.execute(
                """
                SELECT r.status AS repo_status,
                       r.commit_sha AS repo_commit,
                       t.commit_sha AS trend_commit,
                       s.commit_sha AS snapshot_commit
                FROM repos r
                LEFT JOIN repo_trends t ON t.repo_id = r.id
                LEFT JOIN repo_snapshots s ON s.repo_id = r.id
                WHERE r.id = ?
                """,
                (repo_id,),
            ).fetchone()
            if current is not None and current["repo_status"] == RepoStatus.READY.value:
                if (
                    current["trend_commit"] is not None
                    and current["trend_commit"] == current["repo_commit"]
                ):
                    subtract_repo_activity(connection, repo_id)
                if (
                    current["snapshot_commit"] is not None
                    and current["snapshot_commit"] == current["repo_commit"]
                ):
                    subtract_repo_languages(connection, repo_id)
            connection.execute(
                "UPDATE repos SET status = ?, last_attempt_at = ?, "
                "error_message = NULL WHERE id = ?",
                (RepoStatus.SYNCING.value, to_epoch(started_at), repo_id),
            )

    def mark_success(
        self,
        repo_id: int,
        *,
        synced_at: datetime,
        default_branch: str,
        commit_sha: str,
        last_commit_at: datetime,
        readme_path: str | None,
        readme_text: str | None,
        description: str | None,
    ) -> None:
        with self.db.transaction() as connection:
            current = connection.execute(
                """
                SELECT r.commit_sha AS repo_commit,
                       r.status AS repo_status,
                       t.commit_sha AS trend_commit,
                       s.commit_sha AS snapshot_commit
                FROM repos r
                LEFT JOIN repo_trends t ON t.repo_id = r.id
                LEFT JOIN repo_snapshots s ON s.repo_id = r.id
                WHERE r.id = ?
                """,
                (repo_id,),
            ).fetchone()
            included = current is not None and current["repo_status"] == RepoStatus.READY.value
            old_trend_matched = (
                included
                and current["trend_commit"] is not None
                and current["trend_commit"] == current["repo_commit"]
            )
            new_trend_matched = current is not None and current["trend_commit"] == commit_sha
            old_lang_matched = (
                included
                and current["snapshot_commit"] is not None
                and current["snapshot_commit"] == current["repo_commit"]
            )
            new_lang_matched = current is not None and current["snapshot_commit"] == commit_sha
            if old_trend_matched and not new_trend_matched:
                subtract_repo_activity(connection, repo_id)
            if old_lang_matched and not new_lang_matched:
                subtract_repo_languages(connection, repo_id)
            connection.execute(
                """
                UPDATE repos
                SET status = ?,
                    default_branch = ?,
                    commit_sha = ?,
                    last_synced_at = ?,
                    last_commit_at = ?,
                    readme_path = ?,
                    readme_text = ?,
                    description = ?,
                    consecutive_failures = 0,
                    error_message = NULL
                WHERE id = ?
                """,
                (
                    RepoStatus.READY.value,
                    default_branch,
                    commit_sha,
                    to_epoch(synced_at),
                    to_epoch(last_commit_at),
                    readme_path,
                    readme_text,
                    description,
                    repo_id,
                ),
            )
            if new_trend_matched and not old_trend_matched:
                add_repo_activity(connection, repo_id)
            if new_lang_matched and not old_lang_matched:
                add_repo_languages(connection, repo_id)

    def mark_failure(self, repo_id: int, message: str) -> None:
        with self.db.transaction() as connection:
            connection.execute(
                """
                UPDATE repos
                SET status = ?,
                    error_message = ?,
                    consecutive_failures = consecutive_failures + 1
                WHERE id = ?
                """,
                (RepoStatus.ERROR.value, message, repo_id),
            )

    def recover_interrupted(self) -> int:
        with self.db.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE repos
                SET status = ?, error_message = ?, last_attempt_at = NULL
                WHERE status = ?
                """,
                (
                    RepoStatus.PENDING.value,
                    "上次同步被进程重启中断",
                    RepoStatus.SYNCING.value,
                ),
            )
        return cursor.rowcount

    def reset_stale_syncing(self, *, older_than: datetime, message: str) -> list[int]:
        """Fail syncs stuck in `syncing` past the longest legitimate run.

        Only a vanished task (cancelled thread, dead worker) reaches this; a live
        sync is bounded by the git/scc timeouts and finishes first. A row that
        entered `syncing` without ever recording an attempt looks the same as a
        dead worker, so a NULL `last_attempt_at` also counts as stale; skipping
        it would leave that row `syncing` forever.
        """
        with self.db.transaction() as connection:
            rows = connection.execute(
                """
                SELECT id FROM repos
                WHERE status = ?
                  AND (last_attempt_at IS NULL OR last_attempt_at <= ?)
                """,
                (RepoStatus.SYNCING.value, to_epoch(older_than)),
            ).fetchall()
            repo_ids = [row["id"] for row in rows]
            if repo_ids:
                placeholders = ", ".join("?" for _ in repo_ids)
                connection.execute(
                    f"""
                    UPDATE repos
                    SET status = ?,
                        error_message = ?,
                        consecutive_failures = consecutive_failures + 1
                    WHERE id IN ({placeholders})
                    """,
                    (RepoStatus.ERROR.value, message, *repo_ids),
                )
        return repo_ids

    def counts_by(self, column: FacetField) -> dict[str, int]:
        with self.db.connection() as connection:
            rows = connection.execute(
                f"SELECT {column.value} AS value, count(*) AS count "
                f"FROM repos GROUP BY {column.value}"
            ).fetchall()
        return {row["value"]: row["count"] for row in rows}


def _list_source(query: RepoQuery, fts_query: str | None) -> _ListSource:
    """Compose the filter/join plan once for both the count and page queries."""
    joins = [latest_snapshot_join()]
    clauses: list[str] = []
    where_params: list[object] = []
    select_sql = ""
    select_params: list[object] = []

    if fts_query:
        joins.append("JOIN repos_fts ON repos_fts.rowid = r.id")
        select_sql = ", snippet(repos_fts, -1, char(1), char(2), ?, ?) AS snippet"
        select_params = [SNIPPET_ELLIPSIS, SNIPPET_TOKENS]
        clauses.append("repos_fts MATCH ?")
        where_params.append(fts_query)
    if query.platform is not None:
        clauses.append("r.platform = ?")
        where_params.append(query.platform.value)
    if query.status is not None:
        clauses.append("r.status = ?")
        where_params.append(query.status.value)
    if query.source is not None:
        clauses.append("r.source = ?")
        where_params.append(query.source.value)
    if query.language is not None:
        clauses.append(
            "EXISTS (SELECT 1 FROM json_each(COALESCE(l.languages, '[]')) AS lang "
            "WHERE json_extract(lang.value, '$.name') = ?)"
        )
        where_params.append(query.language)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return _ListSource(
        from_sql=f"FROM repos r {' '.join(joins)} {where_sql}",
        select_sql=select_sql,
        select_params=tuple(select_params),
        where_params=tuple(where_params),
    )
