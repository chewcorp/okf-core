"""Exercise the CLI against a real local Git upstream."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import Result
from git_upstream import GitUpstream
from test_cli import _runner

from okf_core.cli import cli


@pytest.fixture
def upstream(git_upstream: GitUpstream, monkeypatch: pytest.MonkeyPatch) -> GitUpstream:
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    git_upstream.commit({"docs/note.md": "original", "other": "outside"}, "first")
    git_upstream._git("tag", "-a", "v1", "-m", "release", cwd=git_upstream.path)
    git_upstream._git("branch", "stable", cwd=git_upstream.path)
    git_upstream.commit({"docs/note.md": "next", "docs/data.bin": "\0"}, "second")
    return git_upstream


def _pull(repo: GitUpstream, ref: str = "", subpath: str = "") -> Result:
    config = repo.path.parent / "okf-core.toml"
    text = (
        '[bundles.gold]\nbundle_root = "memory/gold"\n'
        f'[bundles.gold.source]\nurl = "{repo.url}"\n'
    )
    if ref:
        text += f'ref = "{ref}"\n'
    if subpath:
        text += f'subpath = "{subpath}"\n'
    config.write_text(text, encoding="utf-8")
    return _runner().invoke(cli, ["pull", "--bundle", "gold", "--config", str(config)])


@pytest.mark.parametrize("ref", ["", "stable", "v1", "commit", "refs/heads/stable"])
def test_installs_declared_tree_and_pins_commit(
    upstream: GitUpstream, ref: str
) -> None:
    expected = upstream.resolve("HEAD^" if ref else "HEAD")
    result = _pull(upstream, expected if ref == "commit" else ref)
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    assert output["commit"] == expected
    assert json.loads(Path(output["lock"]).read_bytes())["commit"] == expected
    root = upstream.path.parent / "memory/gold"
    # Re-index the entire copy (including ignored files) in the fixture.
    upstream._git(f"--work-tree={root}", "add", "-f", "-A", cwd=upstream.path)
    assert upstream._git("write-tree", cwd=upstream.path) == upstream.resolve(
        f"{expected}^{{tree}}"
    )
    assert not (root / ".git").exists()


def _snapshot(folder: Path) -> dict[Path, tuple[int, int, bytes | None]]:
    return {
        p: (
            p.stat().st_ino,
            p.stat().st_mtime_ns,
            p.read_bytes() if p.is_file() else None,
        )
        for p in folder.rglob("*")
    }


@pytest.mark.parametrize("ref", ["", "v1"])
def test_unchanged_pull_skips_staging_and_writes(
    upstream: GitUpstream, ref: str
) -> None:
    assert _pull(upstream, ref).exit_code == 0
    folder = upstream.path.parent / "memory"
    before = _snapshot(folder)
    modified = folder.stat().st_mtime_ns
    result = _pull(upstream, ref)
    assert result.exit_code == 0, result.output
    assert not json.loads(result.stdout)["changed"]
    assert folder.stat().st_mtime_ns == modified
    assert _snapshot(folder) == before


def test_new_subpath_at_same_commit_replaces_whole_copy(upstream: GitUpstream) -> None:
    assert _pull(upstream, "main").exit_code == 0
    result = _pull(upstream, "main", "./docs/")
    assert result.exit_code == 0, result.output
    root = upstream.path.parent / "memory/gold"
    assert set(root.iterdir()) == {root / "note.md", root / "data.bin"}
    assert (root / "data.bin").read_bytes() == b"\0"


def test_moving_branch_replaces_tree_and_lock(upstream: GitUpstream) -> None:
    assert _pull(upstream, "stable", "docs").exit_code == 0
    upstream._git("branch", "-f", "stable", "main", cwd=upstream.path)
    result = _pull(upstream, "stable", "docs")
    assert result.exit_code == 0, result.output
    folder = upstream.path.parent / "memory"
    assert (folder / "gold/data.bin").read_bytes() == b"\0"
    assert (folder / "gold/note.md").read_bytes() == b"next"
    lock = json.loads((folder / "gold.okf.lock").read_bytes())
    assert lock["commit"] == upstream.resolve("main")


@pytest.mark.parametrize("ref,subpath", [("absent", ""), ("main", "missing")])
def test_source_failure_preserves_previous_pair(
    upstream: GitUpstream, ref: str, subpath: str
) -> None:
    assert _pull(upstream, "stable").exit_code == 0
    folder = upstream.path.parent / "memory"
    before = _snapshot(folder)
    result = _pull(upstream, ref, subpath)
    assert result.exit_code == 1
    assert "Error:" in result.stderr
    assert _snapshot(folder) == before


@pytest.mark.parametrize(
    "initial,failure",
    [
        (initial, failure)
        for initial in ("missing", "empty", "locked")
        for failure in ("previous", "tree", "lock", "")
        if (initial, failure) != ("missing", "previous")
    ],
)
def test_publication_order_and_interruption_before_each_rename(
    upstream: GitUpstream, monkeypatch: pytest.MonkeyPatch, initial: str, failure: str
) -> None:
    folder = upstream.path.parent / "memory"
    if initial == "locked":
        assert _pull(upstream, "stable").exit_code == 0
    elif initial == "empty":
        (folder / "gold").mkdir(parents=True)
    before = _snapshot(folder)
    replace = Path.replace
    events: list[str] = []

    def interrupt(src: Path, dst: Path) -> Path:
        step = "previous" if dst.name == "previous" else src.name
        events.append(step)
        if step == failure:
            raise KeyboardInterrupt
        return replace(src, dst)

    monkeypatch.setattr(Path, "replace", interrupt)
    result = _pull(upstream)
    order = ["tree", "lock"] if initial == "missing" else ["previous", "tree", "lock"]
    if failure:
        assert result.exit_code == 1, result.output
        count = order.index(failure) + 1
        assert events[:count] == order[:count]
        assert _snapshot(folder) == before
    else:
        assert result.exit_code == 0, result.output
        assert events == order
        assert (folder / "gold/docs/note.md").read_bytes() == b"next"
        lock = json.loads((folder / "gold.okf.lock").read_bytes())
        assert lock["commit"] == upstream.resolve("HEAD")


def test_local_bundle_never_invokes_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "okf-core.toml"
    config.write_text('[bundles.default]\nbundle_root = "local"\n', encoding="utf-8")
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: pytest.fail("ran Git")
    )
    result = _runner().invoke(cli, ["pull", "--config", str(config)])
    assert result.exit_code == 2
    assert "has no source" in result.stderr
    assert list(tmp_path.iterdir()) == [config]


def test_first_pull_keeps_existing_local_files(upstream: GitUpstream) -> None:
    folder = upstream.path.parent / "memory/gold"
    folder.mkdir(parents=True)
    (folder / "local.md").touch()
    before = _snapshot(folder)
    result = _pull(upstream)
    assert result.exit_code == 1
    assert "empty bundle root" in result.stderr
    assert _snapshot(folder) == before


def test_relative_url_uses_project_root_from_subdirectory(
    upstream: GitUpstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = upstream.path.parent
    (project / "okf-core.toml").write_text(
        '[bundles.gold]\nbundle_root = "gold"\n'
        '[bundles.gold.source]\nurl = "./upstream.git"\n',
        encoding="utf-8",
    )
    (project / "nested").mkdir()
    monkeypatch.chdir(project / "nested")
    result = _runner().invoke(cli, ["pull", "--bundle", "gold"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["commit"] == upstream.resolve("main")


@pytest.mark.parametrize("attributes", ["", "*.md text eol=crlf ident\n"])
def test_copy_matches_raw_blobs_despite_checkout_conversion(
    upstream: GitUpstream, monkeypatch: pytest.MonkeyPatch, attributes: str
) -> None:
    commit = upstream.commit(
        {".gitattributes": attributes, "note.md": "$Id$\nline\n"}, "LF note"
    )
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.autocrlf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    result = _pull(upstream)
    assert result.exit_code == 0, result.output
    blob = subprocess.check_output(
        ["git", "cat-file", "blob", f"{commit}:note.md"],
        cwd=upstream.path,
        env=upstream.env,
    )
    assert (upstream.path.parent / "memory/gold/note.md").read_bytes() == blob


def test_staging_leaves_caller_index_and_objects_alone(
    upstream: GitUpstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller = upstream.path.parent / "caller"
    caller.mkdir()
    upstream._git("init", "-q", cwd=caller)
    (caller / "local").write_bytes(b"staged")
    upstream._git("add", "local", cwd=caller)
    before = _snapshot(caller / ".git")
    monkeypatch.setenv("GIT_INDEX_FILE", str(caller / ".git/index"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(caller / ".git/objects"))
    result = _pull(upstream)
    assert result.exit_code == 0, result.output
    assert (caller.parent / "memory/gold/docs/note.md").read_bytes() == b"next"
    assert _snapshot(caller / ".git") == before
