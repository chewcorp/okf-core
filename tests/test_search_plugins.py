"""Search substitution through the real bundle plugin loader."""

import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from okf_core import SearchConfigError, load_config, scan_bundle, search_concepts
from okf_core.cli import cli


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "ranker", raising=False)
    monkeypatch.delitem(sys.modules, "backup_ranker", raising=False)
    monkeypatch.delenv("OKF_DISABLE_PLUGINS", raising=False)
    docs = tmp_path / "docs"
    docs.mkdir()
    for name in ("Alpha", "Beta"):
        (docs / f"{name}.md").write_text(f"---\ntype: note\ntitle: {name}\n---\n")
    (docs / "broken.md").write_text("---\ntitle: Missing type\n---\n")
    (tmp_path / "backup_ranker.py").write_text("""
from okf_core.hooks import hookimpl

@hookimpl
def okf_fetch_search_results(query):
    if query != "defer":
        raise AssertionError("first answer should stop dispatch")
""")
    (tmp_path / "ranker.py").write_text("""
from dataclasses import replace
from okf_core import SearchResult
from okf_core.hooks import hookimpl

@hookimpl
def okf_fetch_search_results(bundle, query, limit, listing, lexical):
    (bundle.bundle_root.parent / "called").touch()
    a, b = listing.concepts
    hit = SearchResult(b.concept_id, b.path, b.title, None, 0.5, (query,))
    if query == "blend":
        assert lexical() is lexical()
        return [hit, *lexical()]
    if query == "defer":
        return None
    if query == "raise":
        raise RuntimeError("ranker failed")
    return {
        "empty": [],
        "wrong": 1,
        "string": "",
        "item": [42],
        "unknown": [replace(hit, concept_id="missing")],
        "mismatch": [replace(hit, path=a.path)],
        "outside": [replace(hit, path=b.path.parent.parent / "Beta.md")],
        "score": [replace(hit, score=float("nan"))],
        "snippet": [replace(hit, snippets=(42,))],
    }.get(query, [hit, SearchResult(a.concept_id, a.path, a.title, None, limit)])
""")
    path = tmp_path / "okf-core.toml"
    path.write_text("""[bundles.default]
bundle_root = "docs"
okf_cache_dir = "cache"
plugins = ["backup_ranker", "ranker"]
""")
    return path


def test_configured_cli_search(config: Path) -> None:
    result = CliRunner().invoke(
        cli, ["search", "Alpha", "--limit", "1", "--config", str(config)]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert [r["concept_id"] for r in payload["results"]] == ["Beta"]
    assert payload["problems"][0]["kind"] == "missing-type"


@pytest.mark.parametrize(
    "query,expected", [("Alpha", ["Beta", "Alpha"]), ("empty", [])]
)
def test_substitution_skips_fts(config: Path, query: str, expected: list[str]) -> None:
    bundle = load_config(config).bundles["default"]
    result = search_concepts(bundle, query, manifest=scan_bundle(bundle))
    assert [r.concept_id for r in result.results] == expected
    assert result.problems[0].kind == "missing-type"
    assert search_concepts(bundle, "Alpha", refresh=False).results == ()


@pytest.mark.parametrize(
    "query,expected", [("blend", ["Beta", "Alpha"]), ("defer", ["Alpha"])]
)
def test_lexical_callback_and_fallback(
    config: Path, query: str, expected: list[str]
) -> None:
    bundle = load_config(config).bundles["default"]
    (bundle.bundle_root / "Alpha.md").write_text("---\ntype: note\n---\nblend defer")
    result = search_concepts(bundle, query)
    assert [r.concept_id for r in result.results] == expected


@pytest.mark.parametrize(
    "query",
    ["wrong", "string", "item", "unknown", "mismatch", "outside", "score", "snippet"],
)
def test_bad_answer_is_explicit(config: Path, query: str) -> None:
    with pytest.raises(SearchConfigError, match="okf_fetch_search_results"):
        search_concepts(load_config(config).bundles["default"], query)


def test_plugin_exception_propagates(config: Path) -> None:
    with pytest.raises(RuntimeError, match="ranker failed"):
        search_concepts(load_config(config).bundles["default"], "raise")


@pytest.mark.parametrize(
    "query,limit,refresh",
    [("", 1, True), ("!!!", 1, True), ("Alpha", 0, True), ("Alpha", 1, False)],
)
def test_fts_only_paths(config: Path, query: str, limit: int, refresh: bool) -> None:
    bundle = load_config(config).bundles["default"]
    assert not search_concepts(bundle, query, limit=limit, refresh=refresh).results
    assert not (bundle.bundle_root.parent / "called").exists()
    assert bool(search_concepts(bundle, "Alpha", refresh=False).results) == refresh


def test_disabled_plugin(config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OKF_DISABLE_PLUGINS", "1")
    bundle = load_config(config).bundles["default"]
    assert [r.concept_id for r in search_concepts(bundle, "Alpha").results] == ["Alpha"]


@pytest.mark.parametrize("redirect", [True, False])
def test_stale_manifest_path(config: Path, redirect: bool) -> None:
    bundle = load_config(config).bundles["default"]
    manifest = scan_bundle(bundle)
    path = bundle.bundle_root / "Beta.md"
    path.unlink()
    if redirect:
        path.symlink_to(config)
    with pytest.raises(SearchConfigError, match="invalid result"):
        search_concepts(bundle, "Alpha", manifest=manifest)


def test_negative_limit_precedes_cache_and_plugins(config: Path) -> None:
    bundle = (
        load_config(config)
        .bundles["default"]
        .model_copy(update={"okf_cache_dir": None})
    )
    with pytest.raises(ValueError, match="limit"):
        search_concepts(bundle, "raise", limit=-1)


def test_cache_required_before_dispatch(config: Path) -> None:
    bundle = (
        load_config(config)
        .bundles["default"]
        .model_copy(update={"okf_cache_dir": None})
    )
    with pytest.raises(SearchConfigError, match="okf_cache_dir"):
        search_concepts(bundle, "raise")


@pytest.mark.parametrize("disabled", [False, True])
def test_supplied_manifest_after_root_moves(
    config: Path, monkeypatch: pytest.MonkeyPatch, disabled: bool
) -> None:
    bundle = (
        load_config(config)
        .bundles["default"]
        .model_copy(update={"okf_cache_dir": config.parent / "external-cache"})
    )
    (bundle.bundle_root / "Alpha.md").write_text("---\ntype: note\n---\nempty")
    manifest = scan_bundle(bundle)
    assert "empty" in manifest.concepts[0].body
    bundle.bundle_root.rename(config.parent / "moved")
    if disabled:
        monkeypatch.setenv("OKF_DISABLE_PLUGINS", "1")
    hits = search_concepts(bundle, "empty", manifest=manifest).results
    assert [hit.concept_id for hit in hits] == (["Alpha"] if disabled else [])
