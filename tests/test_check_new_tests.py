"""Tests for .github/scripts/check_new_tests.py."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).parent.parent / ".github" / "scripts" / "check_new_tests.py"
_spec = importlib.util.spec_from_file_location("check_new_tests", _SCRIPT)
assert _spec and _spec.loader
check_new_tests = importlib.util.module_from_spec(_spec)
sys.modules["check_new_tests"] = check_new_tests  # dataclasses looks it up
_spec.loader.exec_module(check_new_tests)

_OLD = "def double(n):\n    return n + 2\n"
_FIXED = "def double(n):\n    return n * 2\n"
_HEAD = "from calc import double\n\n\ndef test_double():\n"
_OLD_TEST = _HEAD + "    assert double(2) == 4\n"


def _git(repo: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(
        ["git", "-C", str(repo), *identity, *args], check=True, capture_output=True
    )


def _write(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "change")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-b", "main")
    _write(tmp_path, {"src/calc.py": _OLD, "tests/test_calc.py": _OLD_TEST})
    return tmp_path


def _merge(repo: Path, files: dict[str, str]) -> None:
    _git(repo, "checkout", "-b", "change")
    _write(repo, files)
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "-m", "merge", "change")


@pytest.mark.parametrize(
    ("files", "conclusion", "title"),
    [
        pytest.param(
            {
                "src/calc.py": _FIXED,
                "tests/test_calc.py": _HEAD + "    assert double(3) == 6\n",
            },
            "success",
            "1 tests fail without the change and pass with it",
            id="test-proves-the-fix",
        ),
        pytest.param(
            {
                "src/calc.py": _FIXED,
                "tests/test_calc.py": _OLD_TEST + "    assert double(2) > 0\n",
            },
            "neutral",
            "No changed test fails without the change",
            id="test-passes-either-way",
        ),
        pytest.param(
            {
                "src/new.py": "ONE = 1\n",
                "tests/test_new.py": (
                    "from new import ONE\n\n\ndef test_one():\n    assert ONE == 1\n"
                ),
            },
            "neutral",
            "Weak: tests fail without the change only because its code is new",
            id="code-is-new",
        ),
        pytest.param(
            {
                "src/calc.py": _FIXED,
                "tests/test_calc.py": _HEAD + "    assert double(3) == 7\n",
            },
            "failure",
            "1 changed tests fail with the change",
            id="test-fails-with-the-change",
        ),
        pytest.param(
            {"src/calc.py": _FIXED},
            "neutral",
            "Code changed, but no test did",
            id="no-test",
        ),
        pytest.param({"README.md": "hi\n"}, "neutral", "No code changed", id="docs"),
    ],
)
def test_check_judges_a_merge(
    repo: Path, files: dict[str, str], conclusion: str, title: str
) -> None:
    _merge(repo, files)

    result = check_new_tests.check(repo)

    assert (result.conclusion, result.title) == (conclusion, title)


def test_old_code_checkout_is_removed(repo: Path) -> None:
    _merge(repo, {"src/calc.py": _FIXED, "tests/test_calc.py": _OLD_TEST + "\n"})

    check_new_tests.check(repo)

    trees = subprocess.run(
        ["git", "-C", str(repo), "worktree", "list"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert len(trees.stdout.splitlines()) == 1


def test_a_crashed_test_run_is_an_error(repo: Path) -> None:
    broken = {"src/calc.py": _FIXED, "tests/test_calc.py": _OLD_TEST + "\n"}
    _merge(repo, {**broken, "tests/conftest.py": "raise RuntimeError('no')\n"})

    with pytest.raises(RuntimeError, match="pytest wrote no report"):
        check_new_tests.check(repo)
