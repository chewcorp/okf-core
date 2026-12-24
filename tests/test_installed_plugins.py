"""Install a real distribution without fetching build tools during tests."""

import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from okf_core.cli import cli


@pytest.fixture(
    scope="module",
    params=["scan_probe", "scan_probe:Plugin", "broken_probe", "empty_probe"],
)
def installed(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, str]:
    root = tmp_path_factory.mktemp("distribution")
    target = request.param
    (root / "pyproject.toml").write_text(f"""
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"
[project]
name = "okf-probe"
version = "1.0"
[project.entry-points.okf]
probe = "{target}"
[tool.hatch.build.targets.wheel]
include = ["*.py"]
""")
    (root / "scan_probe.py").write_text("""
from okf_core.hooks import hookimpl

@hookimpl
def okf_start_scan(bundle):
    with (bundle.bundle_root / "calls").open("a") as stream:
        stream.write("x")

class Plugin:
    @hookimpl
    def okf_start_scan(self, bundle):
        okf_start_scan(bundle)
""")
    (root / "broken_probe.py").write_text(r'raise RuntimeError("broken\nimport")')
    (root / "empty_probe.py").touch()
    site = root / "site"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-index",
            "--no-build-isolation",
            "--target",
            str(site),
            str(root),
        ],
        check=True,
    )
    return site, target


@pytest.mark.parametrize("disabled", [False, True])
@pytest.mark.parametrize("configured", [False, True])
def test_installed_scan(
    tmp_path: Path,
    installed: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    disabled: bool,
    configured: bool,
) -> None:
    site, target = installed
    monkeypatch.syspath_prepend(site)
    monkeypatch.setenv("OKF_DISABLE_PLUGINS", "1" if disabled else "0")
    config = tmp_path / "okf-core.toml"
    config.write_text(
        f"[bundles.default]\nplugins = {[target] if configured else []}\n"
    )
    result = CliRunner().invoke(cli, ["scan", "--config", str(config)])
    calls = tmp_path / "calls"
    if disabled:
        assert result.exit_code == 0, result.output
        assert not calls.exists()
    elif target.startswith("scan_probe"):
        assert result.exit_code == 0, result.output
        assert calls.read_text() == "x"
    else:
        assert result.exit_code == 2
        assert len(result.stderr.splitlines()) == 1
        assert "okf-probe" in result.stderr
        assert (
            "broken import"
            if target == "broken_probe"
            else "no OKF hook implementations"
        ) in result.stderr


def test_disabled_skips_configured_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OKF_DISABLE_PLUGINS", "1")
    config = tmp_path / "okf-core.toml"
    config.write_text('[bundles.default]\nplugins = ["missing_okf_plugin"]\n')
    result = CliRunner().invoke(cli, ["scan", "--config", str(config)])
    assert result.exit_code == 0, result.output
