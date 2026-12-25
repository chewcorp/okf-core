"""Bundle content stays upstream-owned, including through library apply calls."""

import json
from contextlib import nullcontext
from pathlib import Path

import pytest
from git_upstream import GitUpstream
from test_cli import _runner
from test_pull import _snapshot

import okf_core as okf
from okf_core.cli import cli
from okf_core.graph_report_run import clean_stale_graph_report_artifacts

_CONFIG = """[bundles.default]
bundle_root = "gold"
stable_id_field = "uid"
okf_cache_dir = "../cache"
enable_id_history = true
"""
_DRY_RUN = [
    "move a.md sub/new.md",
    "log-append hello",
    "source-add a.md --resource https://example.org",
    "stamp-generated a.md --by tool/1",
    "stamp-verified a.md --by tool/1",
    "stamp-status a.md --status stable",
    "stamp-stale-after a.md --stale-after 2030-01-01",
    "graph-repair",
]


@pytest.fixture
def pulled(git_upstream: GitUpstream, monkeypatch: pytest.MonkeyPatch) -> Path:
    project = git_upstream.path.parent
    monkeypatch.chdir(project)
    git_upstream.commit(
        {
            "a.md": "---\ntype: note\ntitle: Alpha Star\nuid: a\n---\nBeta Planet and [old](old.md).\n",
            "sub/b.md": "---\ntype: note\ntitle: Beta Planet\nuid: b\nid_history: [old]\n---\n[Alpha](../a.md)\n",
        },
        "first",
    )
    Path("okf-core.toml").write_text(
        _CONFIG + f'[bundles.default.source]\nurl = "{git_upstream.url}"\n'
    )
    result = _runner().invoke(cli, ["pull"])
    assert result.exit_code == 0, result.output
    return project / "gold"


@pytest.mark.parametrize(
    "command",
    _DRY_RUN
    + [
        "index --recurse",
        "index --quiet",
        "stable-id a --force --write",
        "unlinked-mentions --apply",
        "graph-report --output gold/out",
    ],
)
def test_cli_refuses_before_writing(pulled: Path, command: str) -> None:
    before = _snapshot(pulled.parent)
    result = _runner().invoke(cli, command.split())
    assert result.exit_code != 0
    assert "pulled bundle" in result.stderr and "upstream" in result.stderr
    assert _snapshot(pulled.parent) == before


@pytest.mark.parametrize(
    "command",
    [cmd + " --dry-run" for cmd in _DRY_RUN]
    + [
        "stable-id a",
        "stable-id a --write",
        "unlinked-mentions",
        "search Alpha",
        "scan",
        "validate",
        "graph-report --output out",
    ],
)
def test_preview_and_reads(pulled: Path, command: str) -> None:
    before = _snapshot(pulled)
    result = _runner().invoke(cli, command.split())
    assert result.exit_code == 0, result.output
    if command.startswith("stable-id"):
        assert result.stdout.strip() == "a"
    assert _snapshot(pulled) == before


@pytest.fixture(params=["source", "lock"])
def single_marker(pulled: Path, request: pytest.FixtureRequest) -> Path:
    if request.param == "source":
        Path("gold.okf.lock").unlink()
    else:
        Path("okf-core.toml").write_text(_CONFIG)
    return pulled


@pytest.mark.parametrize(
    "command",
    [
        "stamp-status gold/a.md --status draft",
        "move gold/a.md local.md",
        "move note.md gold/new.md",
        "move note.md renamed.md",
        "index --recurse",
        "index --directory gold/missing",
        "index --recurse --quiet",
        "graph-repair",
        "unlinked-mentions --apply",
    ],
)
def test_parent_checks_all_targets(single_marker: Path, command: str) -> None:
    pulled = single_marker
    config = Path("okf-core.toml")
    config.write_text(
        config.read_text()
        + f'[bundles.local]\nbundle_root = "."\nenable_id_history = true\nokf_cache_dir = "../{pulled.parent.name}-cache"\n'
    )
    for folder in [Path("."), pulled]:
        # Sort a writable note before gold so a late refusal exposes partial writes.
        (folder / "aaa.md").write_text(
            "---\ntype: note\n---\n[link](/note.md) Beta Planet [old](/lost.md)\n"
        )
    Path("note.md").write_text("---\ntype: note\nid_history: [lost]\n---\nHello\n")
    before = _snapshot(pulled.parent)
    result = _runner().invoke(cli, command.split() + ["--bundle", "local"])
    assert result.exit_code == 1 and "upstream" in result.stderr, result.output
    assert _snapshot(pulled.parent) == before
    if "--quiet" in command:
        assert not result.stdout
    elif command.startswith("index"):
        output = json.loads(result.stdout)
        status = output[0] if "--recurse" in command else output
        assert status["entries"] == 0 and "upstream" in status["problems"][0]["message"]


def test_default_report_hint(pulled: Path) -> None:
    (pulled.parent / "wiki-graph-out").symlink_to(pulled, target_is_directory=True)
    result = _runner().invoke(cli, ["graph-report"])
    assert result.exit_code == 2
    assert "upstream" in result.stderr and "Pass --output" in result.stderr


@pytest.mark.parametrize("source", [False, True])
@pytest.mark.parametrize("lock", [False, True])
@pytest.mark.parametrize("move", [False, True])
def test_apply_checks_current_ownership(
    tmp_path: Path, source: bool, lock: bool, move: bool
) -> None:
    root = tmp_path / "gold"
    root.mkdir()
    note = root / "a.md"
    note.write_text("original")
    config = tmp_path / "okf-core.toml"
    config.write_text(_CONFIG)
    local = okf.load_config(config).bundles["default"]
    change = okf.plan_document_change(local, note, "edited")
    relocation = okf.plan_file_move(local, note, "sub/new.md")
    if lock:
        (tmp_path / "gold.okf.lock").write_text("unreadable lock")
    if source:
        config.write_text(_CONFIG + '[bundles.default.source]\nurl = "upstream"\n')
    bundle = okf.load_config(config).bundles["default"]

    before = _snapshot(root)
    protected = source or lock
    assert (okf.check_bundle_write_safety(bundle) is not None) == protected
    refusal = pytest.raises(okf.DocumentChangeSafetyError, match="upstream")
    with refusal if protected else nullcontext():
        if move:
            okf.apply_file_move(bundle, relocation)
        else:
            okf.apply_document_change(bundle, change)
    assert (_snapshot(root) == before) == protected


@pytest.mark.parametrize("unlink", [False, True])
def test_report_file_respects_lock_without_config(pulled: Path, unlink: bool) -> None:
    before = _snapshot(pulled)
    with pytest.raises(okf.GraphReportError, match="upstream"):
        okf.apply_graph_report_output_file(
            pulled / "sub/b.md",
            output_dir=pulled,
            unlink=unlink,
            text=None if unlink else "overwrite",
        )
    assert _snapshot(pulled) == before


def test_report_pair_checks_second_path_before_first_write(pulled: Path) -> None:
    dest = pulled.parent / "out/default"
    dest.mkdir(parents=True)
    (dest / "graph.json").symlink_to(pulled / "a.md")
    with pytest.raises(okf.GraphReportError, match="upstream"):
        okf.write_bundle_graph_artifacts(
            dest.parent, "default", report_markdown="new", graph_json="{}"
        )
    assert not (dest / "GRAPH_REPORT.md").exists()


def test_cleanup_checks_all_files_before_unlink(pulled: Path) -> None:
    summary = pulled.parent / "SUMMARY.md"
    summary.write_text("keep")
    (pulled / "graph.json").write_text("{}")
    with pytest.raises(okf.GraphReportError, match="upstream"):
        clean_stale_graph_report_artifacts(pulled.parent)
    assert summary.read_text() == "keep"
    assert (pulled / "graph.json").read_text() == "{}"


def test_report_checks_future_destination_before_cleanup(single_marker: Path) -> None:
    output = Path("out")
    output.mkdir()
    summary = output / "SUMMARY.md"
    summary.write_text("keep")
    (output / "default").symlink_to(single_marker, target_is_directory=True)
    result = _runner().invoke(cli, ["graph-report", "--output", "out"])
    assert result.exit_code == 2
    assert "upstream" in result.stderr
    assert summary.read_text() == "keep"


@pytest.mark.parametrize("source", [False, True])
@pytest.mark.parametrize("lock", [False, True])
def test_preview_checks_version_independently(
    pulled: Path, source: bool, lock: bool
) -> None:
    if not source:
        Path("okf-core.toml").write_text(_CONFIG)
    if not lock:
        Path("gold.okf.lock").unlink()
    bundle = okf.load_config().bundles["default"]
    assert okf.check_bundle_write_safety(bundle, preview=True) is None
    (pulled / "index.md").write_text('---\nokf_version: "9.9"\n---\n')
    problem = okf.check_bundle_write_safety(bundle, preview=True)
    assert problem is not None and "unsupported" in problem.message
