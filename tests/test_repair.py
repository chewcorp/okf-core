from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from click.testing import CliRunner

from okf_core import (
    BundleConfig,
    DocumentChangePlanningError,
    build_bundle_graph,
    log_concept_move,
    plan_graph_repair,
    repair_graph,
    scan_bundle,
)
from okf_core.cli import cli
from okf_core.hooks import get_hook_manager, hookimpl


def _bundle(root: Path) -> BundleConfig:
    return BundleConfig(
        name="test",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
    )


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class _ResolvingPlugin:
    """Test-only plugin resolving a fixed dead_concept_id -> Path mapping."""

    def __init__(self, mapping: dict[str, Path]) -> None:
        self._mapping = mapping
        self.calls: list[str] = []

    @hookimpl
    def okf_fetch_moved_concept_path(self, dead_concept_id: str) -> Path | None:
        self.calls.append(dead_concept_id)
        return self._mapping.get(dead_concept_id)


def _register_plugin(monkeypatch: pytest.MonkeyPatch, plugin: object) -> None:
    import okf_core.hooks as hooks_module

    original_get_hook_manager = hooks_module.get_hook_manager

    def patched(bundle: BundleConfig):  # type: ignore[no-untyped-def]
        pm = original_get_hook_manager(bundle)
        pm.register(plugin)
        return pm

    monkeypatch.setattr(hooks_module, "get_hook_manager", patched)


def test_plan_graph_repair_reports_broken_link_as_no_plugin_registered(
    tmp_path: Path,
) -> None:
    _write(tmp_path / "a.md", "See [dead](dead.md).\n")

    prep = plan_graph_repair(_bundle(tmp_path))

    assert prep.resolved_links == ()
    assert len(prep.unresolved_links) == 1
    assert prep.unresolved_links[0].reason == "no-plugin-registered"
    assert prep.unresolved_links[0].link.target == "dead.md"


def test_plan_graph_repair_reports_out_of_root_link_as_not_concept_shaped(
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    _write(root / "a.md", "See [outside](../outside.md).\n")

    prep = plan_graph_repair(_bundle(root))

    assert prep.resolved_links == ()
    assert len(prep.unresolved_links) == 1
    assert prep.unresolved_links[0].reason == "not-concept-shaped"
    assert prep.unresolved_links[0].link.target == "../outside.md"


def test_plan_graph_repair_reports_hook_returning_none_as_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "a.md", "See [dead](dead.md).\n")

    plugin = _ResolvingPlugin({})  # registered, but resolves nothing
    _register_plugin(monkeypatch, plugin)

    prep = plan_graph_repair(_bundle(tmp_path))

    assert prep.resolved_links == ()
    assert len(prep.unresolved_links) == 1
    assert prep.unresolved_links[0].reason == "unresolved"
    assert prep.unresolved_links[0].link.target == "dead.md"


def test_plan_graph_repair_downgrades_only_the_link_with_an_out_of_root_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "docs"
    _write(root / "a.md", "See [dead](/dead.md) and [dead2](dead2.md).\n")
    new2 = root / "new2.md"
    _write(new2, "Body.\n")
    # A misbehaving plugin resolves "dead" to a path outside the bundle
    # root -- _validate_hook_path rejects it via path_to_concept_id's
    # containment check before it ever reaches link_target_for_new_location.
    outside = tmp_path / "outside.md"
    _write(outside, "Body.\n")

    plugin = _ResolvingPlugin({"dead": outside, "dead2": new2})
    _register_plugin(monkeypatch, plugin)

    prep = plan_graph_repair(_bundle(root))

    assert len(prep.resolved_links) == 1
    assert prep.resolved_links[0].target == "dead2.md"

    assert len(prep.unresolved_links) == 1
    unresolved = prep.unresolved_links[0]
    assert unresolved.link.target == "/dead.md"
    assert "invalid-resolved-path" in unresolved.reason

    # The run must not raise despite the plugin's bad answer.
    result = repair_graph(_bundle(root))
    assert result.updated_files == (root / "a.md",)
    assert (root / "a.md").read_text(encoding="utf-8") == (
        "See [dead](/dead.md) and [dead2](new2.md).\n"
    )


def test_plan_graph_repair_resolves_link_via_registered_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "a.md", "See [dead](dead.md).\n")
    new = tmp_path / "new.md"
    _write(new, "Body.\n")

    plugin = _ResolvingPlugin({"dead": new})
    _register_plugin(monkeypatch, plugin)

    prep = plan_graph_repair(_bundle(tmp_path))

    assert prep.unresolved_links == ()
    assert len(prep.resolved_links) == 1
    assert prep.resolved_links[0].source_path == tmp_path / "a.md"
    assert (tmp_path / "a.md") in prep.link_rewrite_plans


def test_plan_graph_repair_preserves_fragment_and_rebases_across_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "sub1" / "a.md", "See [dead](../dead.md#section?x=1).\n")
    new = tmp_path / "sub2" / "new.md"
    _write(new, "Body.\n")

    plugin = _ResolvingPlugin({"dead": new})
    _register_plugin(monkeypatch, plugin)

    repair_graph(_bundle(tmp_path))

    assert (tmp_path / "sub1" / "a.md").read_text(encoding="utf-8") == (
        "See [dead](../sub2/new.md#section?x=1).\n"
    )


def test_plan_graph_repair_resolves_relative_hook_path_against_bundle_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "sub1" / "a.md", "See [dead](../dead.md).\n")
    new = tmp_path / "sub2" / "new.md"
    _write(new, "Body.\n")
    # Run from an unrelated cwd so a naive os.path.relpath/Path join against
    # cwd (rather than bundle.bundle_root) would resolve to the wrong place.
    unrelated_cwd = tmp_path.parent
    monkeypatch.chdir(unrelated_cwd)

    # The plugin returns a bundle-root-relative Path rather than an absolute
    # one (unlike concept_id_to_path(), which always returns absolute paths)
    # to exercise the non-absolute normalization branch specifically.
    plugin = _ResolvingPlugin({"dead": Path("sub2/new.md")})
    _register_plugin(monkeypatch, plugin)

    repair_graph(_bundle(tmp_path))

    assert (tmp_path / "sub1" / "a.md").read_text(encoding="utf-8") == (
        "See [dead](../sub2/new.md).\n"
    )


def test_plan_graph_repair_dedupes_hook_calls_by_dead_concept_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "a.md", "See [dead](dead.md).\n")
    _write(tmp_path / "b.md", "Also [dead](dead.md).\n")
    new = tmp_path / "new.md"
    _write(new, "Body.\n")

    plugin = _ResolvingPlugin({"dead": new})
    _register_plugin(monkeypatch, plugin)

    prep = plan_graph_repair(_bundle(tmp_path))

    assert plugin.calls == ["dead"]
    assert len(prep.resolved_links) == 2


def test_plan_graph_repair_dedupes_multiple_occurrences_in_one_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "a.md", "First [x](dead.md) and second [y](dead.md).\n")
    new = tmp_path / "new.md"
    _write(new, "Body.\n")

    plugin = _ResolvingPlugin({"dead": new})
    _register_plugin(monkeypatch, plugin)

    prep = plan_graph_repair(_bundle(tmp_path))
    # Both occurrences share one LinkRewrite (there's only one distinct href
    # to rewrite), but each is still a separate broken link and must be
    # separately accounted for, not overwritten in the reported count.
    assert len(prep.resolved_links) == 2

    result = repair_graph(_bundle(tmp_path))

    assert result.updated_files == (tmp_path / "a.md",)
    assert (tmp_path / "a.md").read_text(encoding="utf-8") == (
        "First [x](new.md) and second [y](new.md).\n"
    )
    assert len(result.resolved_links) == 2


def test_plan_graph_repair_downgrades_every_occurrence_on_planning_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(
        tmp_path / "a.md",
        "First [x](dead.md) and second [y](dead.md).\n\n[ref]: something.md\n",
    )
    new = tmp_path / "new.md"
    _write(new, "Body.\n")

    plugin = _ResolvingPlugin({"dead": new})
    _register_plugin(monkeypatch, plugin)

    prep = plan_graph_repair(_bundle(tmp_path))

    assert prep.resolved_links == ()
    assert len(prep.unresolved_links) == 2
    assert all("planning-failed" in u.reason for u in prep.unresolved_links)


def test_plan_graph_repair_reports_missing_resolved_file_as_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "a.md", "See [dead](dead.md) and [dead2](dead2.md).\n")
    new2 = tmp_path / "new2.md"
    _write(new2, "Body.\n")
    # A misbehaving (or stale-cache) plugin resolves "dead" to a path that's
    # a valid bundle-root-contained .md location but doesn't actually exist.
    missing = tmp_path / "does-not-exist.md"

    plugin = _ResolvingPlugin({"dead": missing, "dead2": new2})
    _register_plugin(monkeypatch, plugin)

    prep = plan_graph_repair(_bundle(tmp_path))

    assert len(prep.resolved_links) == 1
    assert prep.resolved_links[0].target == "dead2.md"

    assert len(prep.unresolved_links) == 1
    unresolved = prep.unresolved_links[0]
    assert unresolved.link.target == "dead.md"
    assert "invalid-resolved-path" in unresolved.reason
    assert "does not exist" in unresolved.reason

    result = repair_graph(_bundle(tmp_path))
    assert result.updated_files == (tmp_path / "a.md",)
    assert (tmp_path / "a.md").read_text(encoding="utf-8") == (
        "See [dead](dead.md) and [dead2](new2.md).\n"
    )


def test_plan_graph_repair_downgrades_only_the_file_with_a_planning_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # File A has a resolvable broken link AND an unrelated reference-style
    # link definition -- plan_markdown_link_rewrite raises for the whole
    # file, so its link(s) must be downgraded to unresolved, not abort the
    # run.
    _write(tmp_path / "a.md", "See [dead](dead.md).\n\n[ref]: something.md\n")
    # File B has a different resolvable broken link, no reference-style
    # links -- it must still be repaired.
    _write(tmp_path / "b.md", "Also [dead2](dead2.md).\n")
    new1 = tmp_path / "new1.md"
    _write(new1, "Body.\n")
    new2 = tmp_path / "new2.md"
    _write(new2, "Body.\n")

    plugin = _ResolvingPlugin({"dead": new1, "dead2": new2})
    _register_plugin(monkeypatch, plugin)

    prep = plan_graph_repair(_bundle(tmp_path))

    assert len(prep.resolved_links) == 1
    assert prep.resolved_links[0].source_path == tmp_path / "b.md"

    assert len(prep.unresolved_links) == 1
    unresolved = prep.unresolved_links[0]
    assert unresolved.link.source_path == tmp_path / "a.md"
    assert "planning-failed" in unresolved.reason

    result = repair_graph(_bundle(tmp_path))
    assert result.updated_files == (tmp_path / "b.md",)
    assert (tmp_path / "b.md").read_text(encoding="utf-8") == "Also [dead2](new2.md).\n"
    assert (tmp_path / "a.md").read_text(encoding="utf-8") == (
        "See [dead](dead.md).\n\n[ref]: something.md\n"
    )


def test_plan_graph_repair_raises_on_scan_failure(tmp_path: Path) -> None:
    _write(tmp_path / "a.md", "See [dead](dead.md).\n")
    _write(tmp_path / "bad.md", "---\ntype: concept\n")

    with pytest.raises(DocumentChangePlanningError):
        plan_graph_repair(_bundle(tmp_path))

    with pytest.raises(DocumentChangePlanningError):
        repair_graph(_bundle(tmp_path))


def test_repair_graph_applies_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "a.md", "See [dead](dead.md).\n")
    new = tmp_path / "new.md"
    _write(new, "Body.\n")

    plugin = _ResolvingPlugin({"dead": new})
    _register_plugin(monkeypatch, plugin)

    result = repair_graph(_bundle(tmp_path))

    assert result.updated_files == (tmp_path / "a.md",)
    assert (tmp_path / "a.md").read_text(encoding="utf-8") == "See [dead](new.md).\n"
    assert len(result.resolved_links) == 1
    assert result.unresolved_links == ()

    # Second run: the link now resolves to a real concept, so it's no
    # longer broken at all -- nothing left for graph.broken_links to report.
    result2 = repair_graph(_bundle(tmp_path))
    assert result2.updated_files == ()
    assert result2.resolved_links == ()
    assert result2.unresolved_links == ()


def _resolve_move(bundle: BundleConfig, old: str) -> Path | None:
    return get_hook_manager(bundle).hook.okf_fetch_moved_concept_path(
        bundle=bundle, dead_concept_id=old
    )


def test_log_move_single(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    target = tmp_path / "notes/new (copy.md"
    _write(target, "new")
    log_concept_move(bundle, "old[1]", target)
    assert _resolve_move(bundle, "old[1]") == target


def test_log_move_chain_repairs_link(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    source = tmp_path / "source.md"
    _write(source, "[a](a.md#intro)\n")
    middle = tmp_path / "sub/b.md"
    _write(middle, "b")
    log_concept_move(bundle, "a", middle, today=date(2001, 1, 1))
    middle.rename(tmp_path / "c.md")
    log_concept_move(bundle, "sub/b", "c.md", today=date(2026, 1, 1))
    repair_graph(bundle)
    assert source.read_text() == "[a](c.md#intro)\n"


def test_log_move_newest_record_wins(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    for name in ("first.md", "latest.md"):
        _write(tmp_path / name, "target")
        log_concept_move(bundle, "a", name, today=date(2026, 1, 1))
    assert _resolve_move(bundle, "a") == tmp_path / "latest.md"


def test_log_move_cycle(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    _write(tmp_path / "b.md", "b")
    log_concept_move(bundle, "a", "b.md")
    (tmp_path / "b.md").rename(tmp_path / "a.md")
    log_concept_move(bundle, "b", "a.md")
    assert _resolve_move(bundle, "a") is None


def test_log_move_missing_final(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    _write(tmp_path / "b.md", "b")
    log_concept_move(bundle, "a", "b.md")
    (tmp_path / "b.md").unlink()
    assert _resolve_move(bundle, "a") is None


@pytest.mark.parametrize(
    "entry",
    [
        '**Update**: [a](b.md "moved to")',
        "**Moved**: [a](b.md)",
        '**Moved**: see [a](b.md "moved to")',
        '**Moved**: [a](../b.md "moved to")',
        '**Moved**: [a](index.md "moved to")',
    ],
)
def test_log_move_no_valid_record(tmp_path: Path, entry: str) -> None:
    _write(tmp_path / "log.md", f"## 2026-01-01\n\n- {entry}\n")
    _write(tmp_path / "b.md", "b")
    _write(tmp_path / "index.md", "index")
    assert _resolve_move(_bundle(tmp_path), "a") is None


def test_log_move_unreadable(tmp_path: Path) -> None:
    (tmp_path / "log.md").write_bytes(b"\xff")
    with pytest.raises(DocumentChangePlanningError, match="Cannot read move log"):
        _resolve_move(_bundle(tmp_path), "a")


class _ConfiguredResolver:
    @hookimpl(tryfirst=True)
    def okf_fetch_moved_concept_path(self, dead_concept_id: str) -> Path | None:
        return Path("preferred.md") if dead_concept_id == "hit" else None


@pytest.fixture
def cached_move(tmp_path: Path) -> BundleConfig:
    root = tmp_path / "docs"
    bundle = _bundle(root).model_copy(
        update={"stable_id_field": "id", "okf_cache_dir": root / "cache"}
    )
    _write(root / "hit.md", "---\ntype: Note\nid: original\n---\n# Target\n")
    source = "---\ntype: Note\nid: source\n---\nSee [target](hit.md#target).\n"
    _write(root / "source.md", source)
    assert not scan_bundle(bundle).problems
    (root / "archive").mkdir()
    (root / "hit.md").rename(root / "archive/target.md")
    return bundle


@pytest.mark.parametrize("owner", ["missing", "duplicate", "unique", "none"])
def test_cli_path_reuse(cached_move: BundleConfig, owner: str) -> None:
    root = cached_move.bundle_root
    _write(root / "index.md", '---\nokf_version: "0.3"\n---\n')
    config = root.parent / "okf-core.toml"
    _write(
        config,
        '[bundles.default]\nbundle_root="docs"\nokf_cache_dir="cache"\nstable_id_field="id"\n',
    )
    runner = CliRunner()
    if owner != "none":
        old = root / "hit.md"
        note = "---\ntype: Note\nid: Z\n---\n"
        _write(old, "Other" if owner == "missing" else note)
        if owner == "duplicate":
            _write(root / "z.md", note)
        assert runner.invoke(cli, ["scan", "--config", str(config)]).exit_code == 0
        _write(old.rename(root / "reuser.md"), "---\ntype: Note\nid: Z2\n---\n")
    result = runner.invoke(cli, ["graph-repair", "--config", str(config)])
    assert result.exit_code == 0, result.output
    expected = "archive/target.md" if owner == "none" else "hit.md"
    assert f"[target]({expected}#target)" in (root / "source.md").read_text()
    assert f"{int(owner != 'none')} unresolved" in result.output


@pytest.mark.parametrize("case", ["history-hit", "history-miss", "opted-out"])
def test_stable_move_resolver_precedence(cached_move: BundleConfig, case: str) -> None:
    bundle = cached_move.model_copy(
        update={"plugins": (f"{__name__}:_ConfiguredResolver",)}
    )
    if case == "history-miss":
        (bundle.bundle_root / "archive/target.md").unlink()
    scan_bundle(bundle)
    if case == "opted-out":
        bundle = bundle.model_copy(update={"stable_id_field": None})

    expected = Path("archive/target.md" if case == "history-hit" else "preferred.md")
    assert _resolve_move(bundle, "hit") == expected


def test_no_history_without_opt_in(cached_move: BundleConfig) -> None:
    scan_bundle(cached_move)
    bundle = cached_move.model_copy(update={"stable_id_field": None})
    assert _resolve_move(bundle, "hit") is None
    (broken,) = plan_graph_repair(bundle).unresolved_links
    assert broken.reason == "no-plugin-registered"


@pytest.mark.parametrize("old", ["never-scanned", "archive/target", "hit"])
def test_history_miss(cached_move: BundleConfig, old: str) -> None:
    scan_bundle(cached_move)
    if old == "hit":
        _write(
            cached_move.bundle_root / "copy.md", "---\ntype: Note\nid: original\n---\n"
        )
        scan_bundle(cached_move)
    assert _resolve_move(cached_move, old) is None


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("field-change", None),
        ("legacy-root", "../archive/target.md"),
        ("legacy-conflict", None),
        ("legacy-untracked", None),
        ("legacy-existing", None),
        ("legacy-scan-only", None),
        ("frontmatter", None),
        ("empty-label", "archive/target.md"),
    ],
)
def test_graph_repair_limits_history_to_the_original_body_target(
    cached_move: BundleConfig, case: str, expected: str | None
) -> None:
    bundle = cached_move
    root = bundle.bundle_root
    source = root / "source.md"
    if case == "field-change":
        bundle = bundle.model_copy(update={"stable_id_field": "uid"})
        _write(root / "other.md", "---\ntype: Note\nuid: original\n---\n")
    elif case.startswith("legacy-"):
        root.joinpath("topics").mkdir()
        source = source.rename(root / "topics/source.md")
        old = root / "topics/hit.md"
        target = root / "archive/target.md"
        target.rename(root / "hit.md")
        if case in {"legacy-conflict", "legacy-untracked"}:
            tracked = "---\ntype: Note\nid: other\n---\n"
            _write(old, tracked if case == "legacy-conflict" else "Other")
            scan_bundle(bundle)
            old.rename(root / "other.md")
        if case in {"legacy-root", "legacy-existing"}:
            build_bundle_graph(bundle)
        (root / "hit.md").rename(target)
        if case == "legacy-existing":
            _write(old, "Excluded")
            bundle = bundle.model_copy(update={"exclude": ("topics/hit.md",)})
    elif case == "frontmatter":
        _write(source, "---\ntype: Note\nid: source\nsuperseded_by: hit.md\n---\n")
    else:
        _write(source, "---\ntype: Note\nid: source\n---\n[](hit.md)\n")
    original = source.read_text(encoding="utf-8")

    result = repair_graph(bundle)
    if expected is None:
        assert result.updated_files == ()
        assert len(result.unresolved_links) == 1
        assert source.read_text(encoding="utf-8") == original
    else:
        assert result.updated_files == (source,)
        assert not result.unresolved_links
        assert f"]({expected}" in source.read_text(encoding="utf-8")


@pytest.mark.parametrize("old", ["hit", "miss"])
@pytest.mark.parametrize("logged", [True, False])
def test_log_move_precedence(tmp_path: Path, old: str, logged: bool) -> None:
    bundle = _bundle(tmp_path).model_copy(
        update={"plugins": (f"{__name__}:_ConfiguredResolver",)}
    )
    _write(tmp_path / "log.md", "## 2026-01-01\n")
    if logged:
        _write(tmp_path / "fallback.md", "fallback")
        log_concept_move(bundle, old, "fallback.md", today=date(2026, 1, 1))
    expected = tmp_path / "fallback.md" if logged else None
    if old == "hit":
        expected = Path("preferred.md")
    assert _resolve_move(bundle, old) == expected


def test_log_move_reused_path(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    _write(tmp_path / "source.md", "[a](a.md)\n")
    _write(tmp_path / "c.md", "former b")
    log_concept_move(bundle, "b", "c.md", today=date(2026, 1, 5))
    _write(tmp_path / "b.md", "former a")
    log_concept_move(bundle, "a", "b.md", today=date(2026, 1, 6))
    repair_graph(bundle)
    assert (tmp_path / "source.md").read_text() == "[a](b.md)\n"


def test_log_move_literal_percent(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    _write(tmp_path / "source.md", "[old](old.md)\n")
    _write(tmp_path / "notes copy.md", "other")
    _write(tmp_path / "notes%20copy.md", "wanted")
    log_concept_move(bundle, "old", "notes%20copy.md")
    repair_graph(bundle)
    assert (tmp_path / "source.md").read_text() == "[old](notes%2520copy.md)\n"


def test_log_move_excluded_destination(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path).model_copy(update={"exclude": ("archive/*.md",)})
    _write(tmp_path / "source.md", "[old](old.md)\n")
    _write(tmp_path / "archive/new.md", "excluded")
    log_concept_move(bundle, "old", "archive/new.md")
    result = repair_graph(bundle)
    assert len(result.unresolved_links) == 1
    assert result.updated_files == ()


def test_log_move_reused_intermediate_moves_again(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    source = tmp_path / "source.md"
    _write(source, "[A](a.md)\n")
    _write(tmp_path / "a.md", "A")
    _write(tmp_path / "x.md", "X")
    moves = [("a", "b"), ("b", "c"), ("x", "b"), ("b", "d")]
    for day, (old, new) in enumerate(moves, start=1):
        target = tmp_path / f"{new}.md"
        (tmp_path / f"{old}.md").rename(target)
        log_concept_move(bundle, old, target, today=date(2026, 1, day))

    repair_graph(bundle)
    assert source.read_text() == "[A](c.md)\n"


def test_log_move_two_notes_take_the_same_route(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    source = tmp_path / "source.md"
    _write(source, "[X](x.md)\n")
    for name in ("a", "x", "y"):
        _write(tmp_path / f"{name}.md", name.upper())
    for old, new in ("ab", "bc", "cz", "xb", "bc", "ce", "yb"):
        target = tmp_path / f"{new}.md"
        (tmp_path / f"{old}.md").rename(target)
        log_concept_move(bundle, old, target, today=date(2026, 1, 1))

    repair_graph(bundle)
    assert source.read_text() == "[X](e.md)\n"


@pytest.mark.parametrize("priority", ["tryfirst", "trylast"])
@pytest.mark.parametrize("case", ["history", "plugin", "log", "disabled"])
def test_installed_resolver_order(
    cached_move: BundleConfig, monkeypatch: pytest.MonkeyPatch, priority: str, case: str
) -> None:
    root = cached_move.bundle_root
    site = root.parent
    info = site / "resolver-1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: resolver\nVersion: 1\n")
    (info / "entry_points.txt").write_text(f"[okf]\nmove = resolver_{priority}\n")
    (site / f"resolver_{priority}.py").write_text(f"""
from pathlib import Path
from okf_core.hooks import hookimpl

@hookimpl({priority}=True)
def okf_fetch_moved_concept_path(dead_concept_id):
    if dead_concept_id == "hit":
        return Path("plugin.md")
""")
    monkeypatch.syspath_prepend(site)
    monkeypatch.setenv("OKF_DISABLE_PLUGINS", "1" if case == "disabled" else "0")
    scan_bundle(cached_move)
    bundle = (
        cached_move
        if case == "history"
        else cached_move.model_copy(update={"stable_id_field": None})
    )
    old = "miss" if case == "log" else "hit"
    fallback = root / "fallback.md"
    _write(fallback, "fallback")
    log_concept_move(bundle, old, fallback)
    expected = {"history": Path("archive/target.md"), "plugin": Path("plugin.md")}
    assert _resolve_move(bundle, old) == expected.get(case, fallback)


@pytest.mark.parametrize(
    "setting", ["", "enable_id_history=false", "enable_id_history=true"]
)
def test_cli_id_history(tmp_path: Path, setting: str) -> None:
    root = tmp_path / "docs"
    source = root / "source.md"
    _write(source, "---\ntype: Note\n---\n[Old](a/old.md#topic)\n")
    _write(
        root / "new.md",
        "---\ntype: Note\nid_history: [a/old, new, a/old]\n---\n# Topic\n",
    )
    config = tmp_path / "okf-core.toml"
    base = '[bundles.default]\nbundle_root="docs"\n'
    runner = CliRunner()
    _write(config, base)
    before = runner.invoke(cli, ["validate", "--config", str(config)])
    assert before.exit_code == 0
    _write(config, base + setting)
    after = runner.invoke(cli, ["validate", "--config", str(config)])
    assert after.exit_code == 0
    assert before.output == after.output
    result = runner.invoke(cli, ["graph-repair", "--config", str(config)])
    assert result.exit_code == 0, result.output
    if setting == "enable_id_history=true":
        assert "[Old](new.md#topic)" in source.read_text()
    else:
        assert "[Old](a/old.md#topic)" in source.read_text()
        assert "no-plugin-registered" in result.output


@pytest.mark.parametrize(
    "table,value",
    [("defaults", "true"), ("bundles.default", '"true"'), ("bundles.default", "1")],
)
def test_id_history_requires_bundle_boolean(
    tmp_path: Path, table: str, value: str
) -> None:
    config = tmp_path / "okf-core.toml"
    _write(config, f"[{table}]\nenable_id_history={value}\n")
    result = CliRunner().invoke(cli, ["validate", "--config", str(config)])
    assert result.exit_code == 2
    assert "enable_id_history" in result.output


@pytest.mark.parametrize(
    "value",
    ["null", "old", "{old: true}", "[]", "[old, 1]", "[new]", "[Old]", "[old.md]"],
)
def test_id_history_ignores_invalid_or_unrelated_claims(
    tmp_path: Path, value: str
) -> None:
    bundle = _bundle(tmp_path).model_copy(update={"enable_id_history": True})
    _write(tmp_path / "new.md", f"---\ntype: Note\nid_history: {value}\n---\n")
    source = tmp_path / "source.md"
    _write(source, "[Old](old.md)\n")
    (broken,) = repair_graph(bundle).unresolved_links
    assert broken.reason == "unresolved"
    assert source.read_text() == "[Old](old.md)\n"


@pytest.mark.parametrize("stable", [False, True])
@pytest.mark.parametrize("claims", ["none", "unique", "conflict", "live"])
@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("log", [False, True])
def test_id_history_order(
    cached_move: BundleConfig, stable: bool, claims: str, external: bool, log: bool
) -> None:
    root = cached_move.bundle_root
    bundle = cached_move.model_copy(
        update={
            "enable_id_history": True,
            "stable_id_field": "id" if stable else None,
            "plugins": (f"{__name__}:_ConfiguredResolver",) if external else (),
        }
    )
    if external:
        _write(root / "preferred.md", "---\ntype: Note\nid: plugin\n---\n")
    if log:
        fallback = root / "fallback.md"
        _write(fallback, "---\ntype: Note\nid: log\n---\n")
        log_concept_move(bundle, "hit", fallback, today=date(2026, 1, 1))
    if claims != "none":
        _write(
            root / "claimed.md", "---\ntype: Note\nid: one\nid_history: [hit]\n---\n"
        )
    if claims == "conflict":
        _write(root / "other.md", "---\ntype: Note\nid: two\nid_history: [hit]\n---\n")
    if claims == "live":
        _write(root / "hit.md", "---\ntype: Note\nid: live\n---\n")
    result = repair_graph(bundle)
    if claims == "live":
        expected = "hit"
        assert not result.unresolved_links
    elif stable:
        expected = "archive/target"
    elif claims == "conflict":
        expected = "hit"
        assert len(result.unresolved_links) == 1
    elif claims == "unique":
        expected = "claimed"
    elif external:
        expected = "preferred"
    elif log:
        expected = "fallback"
    else:
        expected = "hit"
    assert f"[target]({expected}.md#target)" in (root / "source.md").read_text()


@pytest.mark.parametrize("args", [["orient"], ["graph-repair", "--help"]])
@pytest.mark.parametrize("setting", ["", "true", "false", "invalid"])
def test_id_history_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], setting: str
) -> None:
    monkeypatch.chdir(tmp_path)
    if setting:
        _write(
            tmp_path / "okf-core.toml",
            f"[bundles.default]\nenable_id_history={setting}\n",
        )
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0
    assert ("enable_id_history" in result.output) == (setting == "true")


def test_history_cannot_redirect_excluded_file(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path).model_copy(
        update={"enable_id_history": True, "exclude": ("old.md",)}
    )
    _write(tmp_path / "new.md", "---\ntype: Note\nid_history: [old]\n---\n")
    _write(tmp_path / "old.md", "Live")
    _write(tmp_path / "source.md", "[Old](old.md)\n")
    assert len(repair_graph(bundle).unresolved_links) == 1


@pytest.mark.parametrize("history", ["!!set {old: null}", "[old]"])
def test_cached_history_preserves_list_requirement(
    tmp_path: Path, history: str
) -> None:
    bundle = _bundle(tmp_path).model_copy(update={"okf_cache_dir": tmp_path / "cache"})
    _write(tmp_path / "new.md", f"---\ntype: Note\nid_history: {history}\n---\n")
    _write(tmp_path / "source.md", "[Old](old.md)\n")
    assert not scan_bundle(bundle).problems
    enabled = bundle.model_copy(update={"enable_id_history": True})
    assert bool(plan_graph_repair(enabled).resolved_links) == (history == "[old]")


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize(
    "value,valid",
    [("2026-12-25", False), ('"2026-12-25"', True), ("2026-12-25T01:00:00Z", False)],
)
def test_history_checks_types_before_freezing(
    tmp_path: Path, cached: bool, value: str, valid: bool
) -> None:
    bundle = _bundle(tmp_path).model_copy(
        update={
            "enable_id_history": True,
            "okf_cache_dir": tmp_path / "cache" if cached else None,
        }
    )
    _write(tmp_path / "new.md", f"---\ntype: Note\nid_history: [old, {value}]\n---\n")
    source = tmp_path / "source.md"
    _write(source, "[Old](old.md)\n")
    if cached:
        assert not scan_bundle(bundle).problems
    assert bool(repair_graph(bundle).resolved_links) == valid
    assert source.read_text() == ("[Old](new.md)\n" if valid else "[Old](old.md)\n")


@pytest.mark.parametrize("field_first", [True, False])
def test_history_only_repairs_body_occurrences(
    tmp_path: Path, field_first: bool
) -> None:
    bundle = _bundle(tmp_path).model_copy(update={"enable_id_history": True})
    _write(tmp_path / "new.md", "---\ntype: Note\nid_history: [old]\n---\n")
    field, body = tmp_path / "a.md", tmp_path / "b.md"
    if not field_first:
        field, body = body, field
    original = "---\ntype: Note\nsuperseded_by: old.md\n---\n"
    _write(field, original)
    _write(body, "[](old.md)\n")
    result = repair_graph(bundle)
    assert result.updated_files == (body,)
    assert [item.link.source_path for item in result.unresolved_links] == [field]
    assert field.read_text() == original
    assert body.read_text() == "[](new.md)\n"


@pytest.mark.parametrize("version", [None, "0.2", "0.3"])
@pytest.mark.parametrize("root_claim", ["none", "same", "different"])
def test_history_legacy_conflict(
    tmp_path: Path, version: str | None, root_claim: str
) -> None:
    bundle = _bundle(tmp_path).model_copy(update={"enable_id_history": True})
    if version:
        _write(tmp_path / "index.md", f'---\nokf_version: "{version}"\n---\n')
    history = "topics/old, old" if root_claim == "same" else "topics/old"
    _write(
        tmp_path / "topics/new.md", f"---\ntype: Note\nid_history: [{history}]\n---\n"
    )
    if root_claim == "different":
        _write(tmp_path / "other.md", "---\ntype: Note\nid_history: [old]\n---\n")
    source = tmp_path / "topics/source.md"
    _write(source, "[Old](old.md)\n")
    result = repair_graph(bundle)
    conflict = version != "0.3" and root_claim == "different"
    assert bool(result.unresolved_links) == conflict
    assert source.read_text() == ("[Old](old.md)\n" if conflict else "[Old](new.md)\n")


@pytest.mark.parametrize("enabled", [True, False])
def test_repair_help_selected_config_and_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    _write(
        tmp_path / "okf-core.toml",
        f"[bundles.default]\nenable_id_history={str(not enabled).lower()}\n",
    )
    _write(
        tmp_path / "other.toml",
        f"[bundles.default]\nenable_id_history=true\n[bundles.selected]\nenable_id_history={str(enabled).lower()}\n",
    )
    result = CliRunner().invoke(
        cli,
        ["graph-repair", "--config", "other.toml", "--bundle", "selected", "--help"],
    )
    assert result.exit_code == 0
    assert ("enable_id_history" in result.output) == enabled
