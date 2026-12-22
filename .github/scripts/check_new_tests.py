"""Run a pull request's changed tests against the code without the change.

A test that also passes on the old code doesn't show that the change works.
Run it on a merge commit: the first parent is the code without the change, so
the result covers the change combined with the branch it merges into.

shortcut: "the code didn't exist" is read from the failure's message, so a failure
is occasionally counted on the wrong side. Compare tracebacks if that matters.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

TEST_FILE = re.compile(r"^tests/(.*/)?test_[^/]*\.py$")
CODE_FILE = re.compile(r"^(src/|\.github/scripts/)")
# The old code lacks the thing under test, so the failure says little.
ABSENT = re.compile(
    r"ImportError|ModuleNotFoundError|FileNotFoundError|has no attribute"
    r"|unexpected keyword argument|No such (command|option)"
)


@dataclass(frozen=True)
class Result:
    """A GitHub check conclusion, its one-line title, and the tests behind it."""

    conclusion: str
    title: str
    proving: tuple[str, ...] = ()
    absent: tuple[str, ...] = ()
    broken: tuple[str, ...] = ()


def git(repo: Path, *args: str) -> str:
    """Return the output of a git command, raising if it fails."""
    done = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def run_tests(tree: Path, files: list[str]) -> dict[str, tuple[str, str]]:
    """Return each test's outcome (pass, fail or skip) and failure message.

    Empty when pytest couldn't start, for example on a broken conftest.
    """
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / "report.xml"
        command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
        done = subprocess.run(
            [*command, "--continue-on-collection-errors", f"--junitxml={report}"]
            + files,
            check=False,
            cwd=tree,
            env={**os.environ, "PYTHONPATH": str(tree / "src")},
            capture_output=True,
            text=True,
        )
        if not report.exists():
            print(done.stdout, done.stderr)
            return {}
        cases = list(ElementTree.parse(report).getroot().iter("testcase"))
    outcomes = {}
    for case in cases:
        problem = case.find("failure")
        if problem is None:
            problem = case.find("error")
        if problem is not None:
            outcome = ("fail", problem.get("message") or "")
        else:
            outcome = ("skip" if case.find("skipped") is not None else "pass", "")
        outcomes[f"{case.get('classname')}::{case.get('name')}"] = outcome
    return outcomes


def compare(new: dict[str, tuple[str, str]], old: dict[str, tuple[str, str]]) -> Result:
    """Judge the outcomes with the change against those without it."""
    if not new:
        return Result("failure", "The changed tests didn't run with the change")
    broken = sorted(name for name, (state, _) in new.items() if state == "fail")
    if broken:
        title = f"{len(broken)} changed tests fail with the change"
        return Result("failure", title, broken=tuple(broken))
    proving: list[str] = []
    absent: list[str] = []
    for name, (state, _) in sorted(new.items()):
        # A test the old run doesn't list is in a file that couldn't load there.
        old_state, message = old.get(name, ("fail", "ImportError"))
        if state == "pass" and old_state == "fail":
            (absent if ABSENT.search(message) else proving).append(name)
    if proving:
        title = f"{len(proving)} tests fail without the change and pass with it"
        return Result("success", title, tuple(proving), tuple(absent))
    if absent:
        title = "Weak: tests fail without the change only because its code is new"
        return Result("neutral", title, (), tuple(absent))
    return Result("neutral", "No changed test fails without the change")


def check(repo: Path) -> Result:
    """Judge the merge commit checked out in ``repo``."""
    changed = git(repo, "diff", "--name-only", "HEAD^1", "HEAD").splitlines()
    if not any(CODE_FILE.match(name) for name in changed):
        return Result("neutral", "No code changed")
    files = [n for n in changed if TEST_FILE.match(n) and (repo / n).exists()]
    if not files:
        return Result("neutral", "Code changed, but no test did")
    new = run_tests(repo, files)
    with tempfile.TemporaryDirectory() as folder:
        old_tree = Path(folder) / "old"
        git(repo, "worktree", "add", "--detach", str(old_tree), "HEAD^1")
        try:
            git(
                old_tree,
                "checkout",
                "--no-overlay",
                git(repo, "rev-parse", "HEAD"),
                "--",
                "tests",
            )
            old = run_tests(old_tree, files)
        finally:
            git(repo, "worktree", "remove", "--force", str(old_tree))
    return compare(new, old)


def summary(result: Result, repo: Path) -> str:
    """Return the Markdown shown on the check."""
    change = git(repo, "rev-parse", "--short", "HEAD^2")
    base = git(repo, "rev-parse", "--short", "HEAD^1")
    lines = [f"Ran on {change} combined with {base}, against {base} alone."]
    for heading, names in (
        ("Fail with the change", result.broken),
        ("Fail without the change", result.proving),
        ("Fail only because the code is new", result.absent),
    ):
        if names:
            lines += ["", f"**{heading}: {len(names)}**", ""]
            lines += [f"- `{name}`" for name in names[:20]]
            if len(names) > 20:
                lines.append(f"- and {len(names) - 20} more")
    return "\n".join(lines) + "\n"


def main() -> int:
    """Write the result where the workflow's next job can publish it."""
    repo = Path.cwd()
    result = check(repo)
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    (out / "conclusion").write_text(result.conclusion, encoding="utf-8")
    (out / "title").write_text(result.title, encoding="utf-8")
    (out / "summary").write_text(summary(result, repo), encoding="utf-8")
    print(f"{result.conclusion}: {result.title}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
