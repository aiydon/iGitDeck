"""Serve raw files straight from the mirrored commit (no worktree needed)."""

from __future__ import annotations

import mimetypes
from pathlib import PurePosixPath

from igitdeck.git import GitClient, GitCommandError
from igitdeck.models.errors import RepoFileNotFound, RepoNotFound
from igitdeck.paths import StoragePaths
from igitdeck.repositories.repos import RepoRepository

# A single raw file is held in memory for the response; keep it bounded.
MAX_RAW_BYTES = 32 * 1024 * 1024


class FileService:
    def __init__(self, repos: RepoRepository, paths: StoragePaths, git: GitClient) -> None:
        self.repos = repos
        self.paths = paths
        self.git = git

    def read(self, repo_id: int, relative_path: str) -> tuple[bytes, str]:
        repo = self.repos.get(repo_id)
        if repo is None:
            raise RepoNotFound(f"仓库 {repo_id} 不存在")
        path = _safe_path(relative_path)
        ref = repo.commit_sha or repo.default_branch
        if ref is None:
            raise RepoFileNotFound(relative_path)
        bare = self.paths.bare_repo(repo.platform, repo.owner, repo.name)
        if not bare.is_dir():
            raise RepoFileNotFound(relative_path)
        try:
            data = self.git.read_blob(bare, ref, path, max_bytes=MAX_RAW_BYTES)
        except GitCommandError as exc:
            raise RepoFileNotFound(relative_path) from exc
        return data, self.media_type(PurePosixPath(path))

    @staticmethod
    def media_type(path: str | PurePosixPath) -> str:
        pure = path if isinstance(path, PurePosixPath) else PurePosixPath(path)
        if pure.suffix.lower() in {".md", ".markdown", ".rst", ".txt"}:
            return "text/plain; charset=utf-8"
        guessed, _ = mimetypes.guess_type(pure.name)
        if guessed is None:
            return "application/octet-stream"
        if guessed.startswith("text/") and "charset" not in guessed:
            return f"{guessed}; charset=utf-8"
        return guessed


def _safe_path(relative_path: str) -> str:
    if not relative_path or "\x00" in relative_path or "\\" in relative_path:
        raise RepoFileNotFound(relative_path)
    pure = PurePosixPath(relative_path)
    if (
        pure.is_absolute()
        or not pure.parts
        or any(part in {"", ".", ".."} for part in pure.parts)
        or ".git" in pure.parts
    ):
        raise RepoFileNotFound(relative_path)
    return pure.as_posix()
