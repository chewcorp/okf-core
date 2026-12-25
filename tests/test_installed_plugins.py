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


@pytest.mark.parametrize(
    "args", [["--help"], ["scan", "--help"], ["graph-repair", "--help"], ["orient"]]
)
def test_plugin_notice_follows_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    runner = CliRunner()
    monkeypatch.delenv("OKF_DISABLE_PLUGINS", raising=False)
    baseline = runner.invoke(cli, args)
    assert baseline.exit_code == 0
    info = tmp_path / "notice-1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: notice\nVersion: 1\n")
    (info / "entry_points.txt").write_text("[okf]\nnotice = missing_probe\n")
    monkeypatch.syspath_prepend(tmp_path)
    enabled = runner.invoke(cli, args)
    assert enabled.exit_code == 0
    assert "OKF_DISABLE_PLUGINS=1" in enabled.output
    disabled = runner.invoke(cli, args, env={"OKF_DISABLE_PLUGINS": "1"})
    assert disabled.exit_code == 0
    assert disabled.output == baseline.output
