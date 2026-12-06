"""Pin the README install line to ``requires-python`` in ``pyproject.toml``."""

from __future__ import annotations

from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]


def test_readme_states_python_310_requirement() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    pyproject = (_ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert 'requires-python = ">=3.10"' in pyproject
    assert "`okf-core` requires Python 3.10 or newer" in readme
