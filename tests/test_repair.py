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
    @hookimpl
    def okf_fetch_moved_concept_path(self, dead_concept_id: str) -> Path | None:
        return Path("preferred.md") if dead_concept_id == "hit" else None


@pytest.fixture
def cached_move(tmp_path: Path) -> BundleConfig:
    root = tmp_path / "docs"
    bundle = _bundle(root).model_copy(
        update={"stable_id_field": "id", "okf_cache_dir": root / "cache"}
    )
    _write(root / "hit.md", "---\ntype: Note\nid: original\n---\n# Target\n")
    _write(
        root / "source.md",
        "---\ntype: Note\nid: source\n---\nSee [target](hit.md#target).\n",
    )
    assert not scan_bundle(bundle).problems
    (root / "archive").mkdir()
    (root / "hit.md").rename(root / "archive/target.md")
    return bundle


def test_graph_repair_cli_uses_stable_id_history(cached_move: BundleConfig) -> None:
    config_path = cached_move.bundle_root.parent / "okf-core.toml"
    _write(
        config_path,
        '[bundles.default]\nbundle_root = "docs"\nokf_cache_dir = "cache"\n'
        'stable_id_field = "id"\n',
    )
    result = CliRunner().invoke(cli, ["graph-repair", "--config", str(config_path)])

    assert result.exit_code == 0, result.output
    assert "Resolved 1 link(s), 0 unresolved" in result.output
    assert "[target](archive/target.md#target)" in (
        cached_move.bundle_root / "source.md"
    ).read_text(encoding="utf-8")


class _FirstConfiguredResolver(_ConfiguredResolver):
    @hookimpl(tryfirst=True)
    def okf_fetch_moved_concept_path(self, dead_concept_id: str) -> Path | None:
        return super().okf_fetch_moved_concept_path(dead_concept_id)


@pytest.mark.parametrize("case", ["history-hit", "history-miss", "opted-out"])
def test_stable_move_resolver_precedence(cached_move: BundleConfig, case: str) -> None:
    bundle = cached_move.model_copy(
        update={"plugins": (f"{__name__}:_FirstConfiguredResolver",)}
    )
    root = bundle.bundle_root
    if case == "history-miss":
        (root / "archive/target.md").unlink()
    scan_bundle(bundle)
    if case == "opted-out":
        bundle = bundle.model_copy(update={"stable_id_field": None})

    expected = Path("archive/target.md" if case == "history-hit" else "preferred.md")
    assert _resolve_move(bundle, "hit") == expected


def test_stable_move_resolver_is_absent_without_opt_in(
    cached_move: BundleConfig,
) -> None:
    scan_bundle(cached_move)
    bundle = cached_move.model_copy(update={"stable_id_field": None})
    assert _resolve_move(bundle, "hit") is None
    assert (
        plan_graph_repair(bundle).unresolved_links[0].reason == "no-plugin-registered"
    )


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        ("unknown", None),
        ("unmoved", None),
        ("unique", Path("archive/target.md")),
        ("reused", None),
        ("duplicate", None),
        ("deleted", None),
    ],
)
def test_stable_move_history_lookup(
    cached_move: BundleConfig, history: str, expected: Path | None
) -> None:
    root = cached_move.bundle_root
    old_id = "hit"
    scan_bundle(cached_move)
    if history == "unknown":
        old_id = "never-scanned"
    elif history == "unmoved":
        old_id = "archive/target"
    elif history == "reused":
        _write(root / "hit.md", "---\ntype: Note\nid: second-owner\n---\n")
        scan_bundle(cached_move)
        (root / "hit.md").unlink()
    elif history == "duplicate":
        _write(root / "copy.md", "---\ntype: Note\nid: original\n---\n")
    elif history == "deleted":
        # Reusing the last known destination must not link to a different ID.
        _write(root / "archive/target.md", "---\ntype: Note\nid: different\n---\n")
    scan_bundle(cached_move)

    assert _resolve_move(cached_move, old_id) == expected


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
            content = (
                "---\ntype: Note\nid: other\n---\n"
                if case == "legacy-conflict"
                else "Other"
            )
            _write(old, content)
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
        assert [item.link.target for item in result.unresolved_links] == (
            ["hit.md" if case == "frontmatter" else "hit.md#target"]
        )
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
