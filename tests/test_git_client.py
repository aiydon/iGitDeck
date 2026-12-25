from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from igitdeck.git import GitClient


def test_prune_extra_refs_keeps_branches_and_tags(tmp_path: Path, make_git_repo, git) -> None:
    source = make_git_repo({"a.txt": "a\n"})
    bare = tmp_path / "mirror.git"
    git(source, "clone", "--bare", "-q", ".", str(bare))
    head = git(source, "rev-parse", "HEAD").strip()
    git(bare, "update-ref", "refs/pull/7/head", head)
    git(bare, "update-ref", "refs/merge-requests/9/head", head)
    git(bare, "tag", "v1", head)

    client = GitClient(timeout_seconds=30)
    assert client.prune_extra_refs(bare) == 2

    refs = git(bare, "for-each-ref", "--format=%(refname)").split()
    assert "refs/heads/main" in refs
    assert "refs/tags/v1" in refs
    assert not any(ref.startswith(("refs/pull/", "refs/merge-requests/")) for ref in refs)


def test_clean_pack_garbage_removes_temp_and_keep_files(tmp_path: Path) -> None:
    bare = tmp_path / "mirror.git"
    pack_dir = bare / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    (pack_dir / "tmp_pack_abc").write_bytes(b"x")
    (pack_dir / "pack-123.keep").write_text("x", encoding="utf-8")
    (pack_dir / "pack-123.pack").write_bytes(b"x")

    client = GitClient(timeout_seconds=30)
    assert client.clean_pack_garbage(bare) is True

    assert sorted(p.name for p in pack_dir.iterdir()) == ["pack-123.pack"]


def test_gc_uses_gc_timeout_and_low_priority(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["timeout"] = kwargs["timeout"]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("igitdeck.git.subprocess.run", fake_run)
    monkeypatch.setattr("igitdeck.git._low_priority_prefix", lambda: ["ionice", "-c", "3"])

    bare = tmp_path / "mirror.git"
    client = GitClient(timeout_seconds=30, gc_timeout_seconds=120)
    client.gc(bare)

    assert captured["timeout"] == 120
    assert captured["command"] == [
        "ionice",
        "-c",
        "3",
        "git",
        "--git-dir",
        str(bare),
        "gc",
        "--prune=now",
        "--quiet",
    ]


def test_gc_timeout_defaults_to_timeout_and_normal_commands_stay_prioritized(
    monkeypatch, tmp_path: Path
) -> None:
    captured: list[tuple[list[str], object]] = []

    def fake_run(command, **kwargs):
        captured.append((command, kwargs["timeout"]))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("igitdeck.git.subprocess.run", fake_run)
    monkeypatch.setattr("igitdeck.git._low_priority_prefix", lambda: ["PREFIX"])

    bare = tmp_path / "mirror.git"
    client = GitClient(timeout_seconds=30)
    assert client.gc_timeout_seconds == 30

    client.pack_refs(bare)
    client.gc(bare)

    pack_refs_command, pack_refs_timeout = captured[0]
    gc_command, gc_timeout = captured[1]
    assert pack_refs_command[0] == "git"
    assert pack_refs_timeout == 30
    assert gc_command[0] == "PREFIX"
    assert gc_timeout == 30
