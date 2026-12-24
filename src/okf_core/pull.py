"""Fetch one Git bundle, keeping the commit lock outside its working tree."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from okf_core.config import _FULL_COMMIT_SHA, BundleConfig, BundleSource, ConfigError


class PullError(Exception):
    """The source could not be fetched or installed."""


@dataclass(frozen=True)
class PullResult:
    """Commit installed at the configured bundle root and its sibling lock."""

    commit: str
    lock: Path
    changed: bool


def _git(*args: str, cwd: Path | None = None) -> str:
    # A caller such as a Git hook may export paths outside our staging repo.
    env = os.environ.copy()
    env.pop("GIT_INDEX_FILE", None)
    env.pop("GIT_OBJECT_DIRECTORY", None)
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            check=True,
            encoding="utf-8",
            errors="replace",
        ).stdout.strip()
    except subprocess.CalledProcessError as exc:
        raise PullError(exc.stderr.strip() or "Git command failed") from exc


def _resolve(source: BundleSource, project_root: Path) -> tuple[str, str]:
    """Return the exact remote ref to fetch and its advertised commit."""
    ref = source.ref
    if ref is None:
        names = ["HEAD"]
    elif _FULL_COMMIT_SHA.fullmatch(ref):
        return ref.lower(), ref.lower()
    elif ref.startswith("refs/"):
        names = [ref]
    else:
        names = [f"refs/heads/{ref}", f"refs/tags/{ref}"]

    # Annotated tags advertise both a tag object and its peeled target.
    listing = _git(
        "ls-remote", "--", source.url, *names, names[-1] + "^{}", cwd=project_root
    )
    refs = {
        name: oid for oid, name in (line.split("\t") for line in listing.splitlines())
    }
    for name in names:
        if name in refs:
            return name, refs.get(name + "^{}", refs[name])
    raise PullError(f"Upstream ref {ref or 'HEAD'!r} was not found")


def _stage(
    stage: Path, source: BundleSource, ref: str, subpath: str, project_root: Path
) -> str:
    repo = f"--git-dir={stage / 'repo'}"
    tree = stage / "tree"
    _git("init", "--bare", "--quiet", str(stage / "repo"))
    _git(
        repo,
        "fetch",
        "--quiet",
        "--depth=1",
        "--no-tags",
        "--",
        source.url,
        ref,
        cwd=project_root,
    )
    # The branch may have moved since ls-remote. Pin what we actually fetched.
    commit = _git(repo, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
    # Git gives info/attributes precedence over both user and upstream
    # attributes. Keep the stored bytes, including LF and literal $Id$.
    info = stage / "repo/info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text(
        "* -text -crlf -ident !filter !working-tree-encoding !eol\n", encoding="utf-8"
    )
    tree.mkdir()
    _git(
        repo, f"--work-tree={tree}", "read-tree", "--reset", "-u", f"{commit}:{subpath}"
    )
    (stage / "lock").write_text(
        json.dumps({"commit": commit, "subpath": subpath}) + "\n", encoding="utf-8"
    )
    return commit


def _publish(stage: Path, root: Path, lock: Path) -> None:
    """Replace the lock last. Until then a failed install can be rolled back."""
    previous = stage / "previous"
    tree = stage / "tree"
    staged_lock = stage / "lock"
    try:
        if root.exists():
            root.replace(previous)
        tree.replace(root)
        staged_lock.replace(lock)
    except BaseException:
        # Also undo an interrupted rename sequence (Ctrl-C).
        if staged_lock.exists():
            if not tree.exists():
                root.replace(tree)
            if previous.exists():
                previous.replace(root)
        raise


def pull_bundle(bundle: BundleConfig, *, project_root: Path) -> PullResult:
    """Pull a sourced bundle, leaving the installed pair untouched on a match.

    Git resolves local source paths from project_root.
    The bundle root is dedicated to the copy. Start with an absent or empty
    directory. Later pulls replace its contents when the commit or subpath changes.
    """
    source = bundle.source
    if source is None:
        raise ConfigError(f"Bundle {bundle.name!r} has no source")
    root = bundle.bundle_root
    lock = root.with_name(root.name + ".okf.lock")
    subpath = PurePosixPath(source.subpath).as_posix() if source.subpath else ""
    try:
        ref, advertised = _resolve(source, project_root)
        if root.is_dir() and lock.is_file():
            if json.loads(lock.read_text(encoding="utf-8")) == {
                "commit": advertised,
                "subpath": subpath,
            }:
                return PullResult(advertised, lock, False)
        elif root.exists() and any(root.iterdir()):
            raise PullError(f"Use an empty bundle root for the first pull: {root}")

        root.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=root.parent) as directory:
            stage = Path(directory)
            commit = _stage(stage, source, ref, subpath, project_root)
            _publish(stage, root, lock)
        return PullResult(commit, lock, True)
    except (OSError, ValueError) as exc:
        raise PullError(str(exc)) from exc
