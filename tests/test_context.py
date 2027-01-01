"""Tests for deterministic seed-based context pack assembly."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest

from okf_core import BundleConfig, BundleGraph, build_bundle_graph
from okf_core.context import ContextPack, build_context_pack
from okf_core.graph import GraphProblem, skipped_section_targets
from okf_core.manifest import ConceptManifestEntry


def test_seed_concept_context_pack(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="Alpha")
    bundle = _bundle(root)

    pack = build_context_pack(bundle, ["a"])

    assert pack.seeds == ("a",)
    assert len(pack.entries) == 1
    entry = pack.entries[0]
    assert entry.concept_id == "a"
    assert entry.title == "Alpha"
    assert entry.selection_reason == "seed"
    assert entry.graph_distance == 0
    assert entry.char_count == len(entry.content)
    assert pack.omitted_concept_ids == ()
    assert pack.problems == ()


def test_seed_content_matches_file(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="Alpha")
    expected = (root / "a.md").read_text(encoding="utf-8")

    pack = build_context_pack(_bundle(root), ["a"])

    assert pack.entries[0].content == expected


def test_outbound_graph_expansion(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="Alpha", body="See [B](b.md).\n")
    _write_concept(root / "b.md", title="Beta")

    pack = build_context_pack(_bundle(root), ["a"], depth=1, direction="outbound")

    ids = [e.concept_id for e in pack.entries]
    assert ids == ["a", "b"]
    assert pack.entries[0].selection_reason == "seed"
    assert pack.entries[1].selection_reason == "outbound-link"
    assert pack.entries[1].graph_distance == 1


def test_backlink_graph_expansion(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="Alpha", body="See [B](b.md).\n")
    _write_concept(root / "b.md", title="Beta")

    pack = build_context_pack(_bundle(root), ["b"], depth=1, direction="inbound")

    ids = [e.concept_id for e in pack.entries]
    assert ids == ["b", "a"]
    assert pack.entries[0].selection_reason == "seed"
    assert pack.entries[1].selection_reason == "backlink"
    assert pack.entries[1].graph_distance == 1


def test_direction_both_includes_outbound_and_backlink(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "center.md", title="Center", body="See [Out](out.md).\n")
    _write_concept(root / "out.md", title="Out")
    _write_concept(
        root / "incoming.md", title="Incoming", body="See [center](center.md).\n"
    )

    pack = build_context_pack(_bundle(root), ["center"], depth=1, direction="both")

    ids = [e.concept_id for e in pack.entries]
    assert "center" in ids
    assert "out" in ids
    assert "incoming" in ids
    assert pack.entries[0].concept_id == "center"


def test_direction_outbound_excludes_backlinks(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "center.md", title="Center", body="See [Out](out.md).\n")
    _write_concept(root / "out.md", title="Out")
    _write_concept(
        root / "incoming.md", title="Incoming", body="See [center](center.md).\n"
    )

    pack = build_context_pack(_bundle(root), ["center"], depth=1, direction="outbound")

    ids = [e.concept_id for e in pack.entries]
    assert "center" in ids
    assert "out" in ids
    assert "incoming" not in ids


def test_direction_inbound_excludes_outbound(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "center.md", title="Center", body="See [Out](out.md).\n")
    _write_concept(root / "out.md", title="Out")
    _write_concept(
        root / "incoming.md", title="Incoming", body="See [center](center.md).\n"
    )

    pack = build_context_pack(_bundle(root), ["center"], depth=1, direction="inbound")

    ids = [e.concept_id for e in pack.entries]
    assert "center" in ids
    assert "out" not in ids
    assert "incoming" in ids


def test_budget_enforcement_omits_entries_that_exceed_budget(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    # a.md links to b.md; both are seeds
    _write_concept(root / "a.md", title="Alpha", body="See [B](b.md).\n")
    _write_concept(root / "b.md", title="Beta")
    bundle = _bundle(root)

    a_size = len((root / "a.md").read_text(encoding="utf-8"))
    # Budget fits only a.md
    pack = build_context_pack(bundle, ["a", "b"], budget_chars=a_size)

    assert [e.concept_id for e in pack.entries] == ["a"]
    assert pack.omitted_concept_ids == ("b",)


def test_budget_zero_omits_all(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="Alpha")

    pack = build_context_pack(_bundle(root), ["a"], budget_chars=0)

    assert pack.entries == ()
    assert pack.omitted_concept_ids == ("a",)


def test_budget_none_includes_all(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="Alpha", body="See [B](b.md).\n")
    _write_concept(root / "b.md", title="Beta")

    pack = build_context_pack(_bundle(root), ["a"], depth=1, budget_chars=None)

    assert len(pack.entries) == 2
    assert pack.omitted_concept_ids == ()


def test_provenance_fields_selection_reason_and_distance(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "seed.md", title="Seed", body="[Hop1](hop1.md)\n")
    _write_concept(root / "hop1.md", title="Hop1", body="[Hop2](hop2.md)\n")
    _write_concept(root / "hop2.md", title="Hop2")

    pack = build_context_pack(_bundle(root), ["seed"], depth=2, direction="outbound")

    by_id = {e.concept_id: e for e in pack.entries}
    assert by_id["seed"].selection_reason == "seed"
    assert by_id["seed"].graph_distance == 0
    assert by_id["hop1"].selection_reason == "outbound-link"
    assert by_id["hop1"].graph_distance == 1
    assert by_id["hop2"].selection_reason == "outbound-link"
    assert by_id["hop2"].graph_distance == 2


def test_stable_ordering_seeds_before_expanded_same_result_on_repeat(
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "s1.md", title="S1", body="[A](a.md)\n")
    _write_concept(root / "s2.md", title="S2", body="[B](b.md)\n")
    _write_concept(root / "a.md", title="A")
    _write_concept(root / "b.md", title="B")
    bundle = _bundle(root)

    pack1 = build_context_pack(bundle, ["s1", "s2"], depth=1, direction="outbound")
    pack2 = build_context_pack(bundle, ["s1", "s2"], depth=1, direction="outbound")

    assert [e.concept_id for e in pack1.entries] == [
        e.concept_id for e in pack2.entries
    ]
    assert pack1.entries[0].concept_id == "s1"
    assert pack1.entries[1].concept_id == "s2"


def test_seeds_appear_before_graph_expanded_entries(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "seed.md", title="Seed", body="[Neighbor](neighbor.md)\n")
    _write_concept(root / "neighbor.md", title="Neighbor")

    pack = build_context_pack(_bundle(root), ["seed"], depth=1)

    assert pack.entries[0].concept_id == "seed"
    assert pack.entries[1].concept_id == "neighbor"
    assert pack.entries[0].selection_reason == "seed"


def test_unknown_seed_reported_as_problem(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="Alpha")

    pack = build_context_pack(_bundle(root), ["a", "missing"])

    assert len(pack.entries) == 1
    assert pack.entries[0].concept_id == "a"
    assert len(pack.problems) == 1
    assert pack.problems[0].kind == "unknown-seed"
    assert pack.problems[0].concept_id == "missing"


def test_broken_link_from_seed_is_reported(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="Alpha", body="See [Missing](missing.md).\n")
    _write_concept(root / "outside.md", title="Outside", body="[Gone](gone.md)\n")

    pack = build_context_pack(_bundle(root), ["a"], depth=1, direction="outbound")

    assert [(p.kind, p.concept_id) for p in pack.problems] == [("broken-link", "a")]
    assert pack.problems[0].path == root.resolve() / "a.md"
    assert "missing.md" in pack.problems[0].message


def test_broken_link_from_filtered_concept_is_not_reported(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A", body="[B](b.md)\n")
    _write_concept(
        root / "b.md",
        title="B",
        extra="status: archived\n",
        body="[Missing](missing.md)\n",
    )

    pack = build_context_pack(
        _bundle(root),
        ["a"],
        depth=2,
        direction="outbound",
        exclude=[("status", "archived")],
    )

    assert [e.concept_id for e in pack.entries] == ["a"]
    assert pack.filtered_concept_ids == ("b",)
    assert pack.problems == ()


def test_parse_error_through_filtered_concept_is_reported(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A", body="[B](b.md)\n")
    _write_concept(
        root / "b.md",
        title="B",
        extra="status: archived\n",
        body="[Bad](bad.md)\n",
    )
    _write_unparseable(root / "bad.md")

    pack = build_context_pack(
        _bundle(root),
        ["a"],
        depth=2,
        direction="outbound",
        exclude=[("status", "archived")],
    )

    assert [e.concept_id for e in pack.entries] == ["a"]
    assert pack.filtered_concept_ids == ("b",)
    assert [(p.kind, p.concept_id) for p in pack.problems] == [("parse-error", "bad")]
    assert pack.problems[0].path == root.resolve() / "bad.md"
    assert pack.problems[0].message


def test_broken_link_beyond_depth_is_not_reported(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A", body="[B](b.md)\n")
    _write_concept(root / "b.md", title="B", body="[Missing](missing.md)\n")

    shallow = build_context_pack(_bundle(root), ["a"], depth=1, direction="outbound")
    deep = build_context_pack(_bundle(root), ["a"], depth=2, direction="outbound")

    assert shallow.problems == ()
    assert [(p.kind, p.concept_id) for p in deep.problems] == [("broken-link", "b")]


@pytest.mark.parametrize(
    ("kwargs",),
    [
        ({"depth": 0, "direction": "outbound"},),
        ({"depth": 1, "direction": "inbound"},),
    ],
)
def test_broken_link_not_followed_is_not_reported(tmp_path: Path, kwargs: dict) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A", body="[Missing](missing.md)\n")

    pack = build_context_pack(_bundle(root), ["a"], **kwargs)  # type: ignore[arg-type]

    assert pack.problems == ()


def test_broken_link_under_skipped_section_is_not_reported(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(
        root / "a.md",
        title="A",
        body="## Deep Dive\n[Missing](missing.md)\n## Related\n[Gone](gone.md)\n",
    )

    pack = build_context_pack(
        _bundle(root), ["a"], depth=1, skip_sections=["Deep Dive"]
    )

    assert [(p.kind, p.concept_id) for p in pack.problems] == [("broken-link", "a")]
    assert "gone.md" in pack.problems[0].message


def test_unparseable_seed_is_parse_error_not_unknown(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A")
    _write_unparseable(root / "bad.md")

    pack = build_context_pack(_bundle(root), ["bad"])

    assert pack.entries == ()
    assert [(p.kind, p.concept_id, p.path) for p in pack.problems] == [
        ("parse-error", "bad", root.resolve() / "bad.md")
    ]
    assert pack.problems[0].message


def test_unparseable_linked_file_is_parse_error_not_broken_link(
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A", body="[Bad](bad.md)\n")
    _write_unparseable(root / "bad.md")

    pack = build_context_pack(_bundle(root), ["a"], depth=1, direction="outbound")

    assert [e.concept_id for e in pack.entries] == ["a"]
    assert [(p.kind, p.concept_id) for p in pack.problems] == [("parse-error", "bad")]
    assert pack.problems[0].path == root.resolve() / "bad.md"
    assert pack.problems[0].message


def test_unparseable_linked_file_not_followed_is_not_reported(
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A", body="[Bad](bad.md)\n")
    _write_unparseable(root / "bad.md")

    pack = build_context_pack(_bundle(root), ["a"], depth=0, direction="outbound")

    assert pack.problems == ()


def test_graph_parse_problems_for_discovered_and_seed_by_path(
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A")
    _write_concept(root / "bad.md", title="Bad")
    bundle = _bundle(root)
    graph = build_bundle_graph(bundle)
    crafted = replace(
        graph,
        problems=(
            GraphProblem("a", root.resolve() / "a.md", "read-error", "ignored"),
            GraphProblem("a", root.resolve() / "a.md", "parse-error", "bad a"),
            GraphProblem("", tmp_path / "outside.md", "parse-error", "outside"),
            GraphProblem("other", root.resolve() / "bad.md", "parse-error", "bad file"),
        ),
    )

    pack = build_context_pack(bundle, ["a", "bad", "../evil"], graph=crafted)

    assert [(p.kind, p.concept_id, p.message) for p in pack.problems] == [
        (
            "unknown-seed",
            "../evil",
            "Seed concept '../evil' is not in the bundle",
        ),
        ("parse-error", "a", "bad a"),
    ]


def test_unparseable_seed_found_by_path_when_graph_id_differs(
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    root.mkdir(parents=True, exist_ok=True)
    bad_path = root.resolve() / "bad.md"
    bad_path.write_text("x", encoding="utf-8")
    graph = BundleGraph(
        bundle_name="docs",
        concepts=(),
        problems=(GraphProblem("other", bad_path, "parse-error", "bad file"),),
    )

    pack = build_context_pack(_bundle(root), ["bad", "../evil"], graph=graph)

    assert [(p.kind, p.concept_id, p.message) for p in pack.problems] == [
        ("parse-error", "bad", "bad file"),
        ("unknown-seed", "../evil", "Seed concept '../evil' is not in the bundle"),
    ]


def _write_unparseable(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n- not\n- a mapping\n---\nBody\n", encoding="utf-8", newline="\n"
    )


def test_all_unknown_seeds_returns_empty_pack(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    root.mkdir(parents=True, exist_ok=True)

    pack = build_context_pack(_bundle(root), ["missing"])

    assert pack.entries == ()
    assert pack.seeds == ()
    assert len(pack.problems) == 1
    assert pack.problems[0].kind == "unknown-seed"


def test_duplicate_seeds_are_deduplicated(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="Alpha")

    pack = build_context_pack(_bundle(root), ["a", "a"])

    assert pack.seeds == ("a",)
    assert len(pack.entries) == 1


def test_graph_expanded_concept_already_in_seeds_not_duplicated(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="Alpha", body="[B](b.md)\n")
    _write_concept(root / "b.md", title="Beta")

    # Both a and b are seeds; b is also reachable from a
    pack = build_context_pack(_bundle(root), ["a", "b"], depth=1, direction="outbound")

    ids = [e.concept_id for e in pack.entries]
    assert ids.count("a") == 1
    assert ids.count("b") == 1
    # b remains a seed (distance=0)
    by_id = {e.concept_id: e for e in pack.entries}
    assert by_id["b"].selection_reason == "seed"
    assert by_id["b"].graph_distance == 0


def test_depth_zero_returns_only_seeds(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="Alpha", body="[B](b.md)\n")
    _write_concept(root / "b.md", title="Beta")

    pack = build_context_pack(_bundle(root), ["a"], depth=0)

    assert [e.concept_id for e in pack.entries] == ["a"]


def test_negative_depth_raises_value_error(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    root.mkdir(parents=True, exist_ok=True)

    with pytest.raises(ValueError, match="depth"):
        build_context_pack(_bundle(root), [], depth=-1)


def test_invalid_direction_raises_value_error(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    root.mkdir(parents=True, exist_ok=True)

    with pytest.raises(ValueError, match="direction"):
        build_context_pack(_bundle(root), [], direction="sideways")  # type: ignore[arg-type]


def test_accepts_prebuilt_graph(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="Alpha")
    bundle = _bundle(root)
    graph = build_bundle_graph(bundle)

    pack = build_context_pack(bundle, ["a"], graph=graph)

    assert len(pack.entries) == 1
    assert pack.entries[0].concept_id == "a"


def test_context_pack_pipeline_uses_cached_content_without_rereading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="Alpha", body="See [B](b.md).\n")
    _write_concept(root / "b.md", title="Beta")
    bundle = _bundle(root)
    graph = build_bundle_graph(bundle)

    def fail_read_bytes(*args: object, **kwargs: object) -> bytes:
        raise AssertionError("context pack should use scan-cached content")

    monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)

    pack = build_context_pack(bundle, ["a"], depth=1, direction="outbound", graph=graph)

    assert [entry.concept_id for entry in pack.entries] == ["a", "b"]


def test_bundle_name_propagated(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="Alpha")

    pack = build_context_pack(_bundle(root), ["a"])

    assert pack.bundle_name == "docs"


def test_multiline_title_normalized_to_single_line(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    root.mkdir(parents=True, exist_ok=True)
    path = root / "a.md"
    path.write_text(
        "---\ntype: concept\ntitle: |\n  Foo\n  Bar\n---\nBody.\n", encoding="utf-8"
    )

    pack = build_context_pack(_bundle(root), ["a"])

    assert pack.entries[0].title == "Foo Bar"


def test_cached_graph_content_is_used_after_file_becomes_invalid(
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "seed.md", title="Seed", body="[Bad](bad.md)\n")
    _write_concept(root / "bad.md", title="Bad")
    bundle = _bundle(root)
    graph = build_bundle_graph(bundle)
    # Overwrite with non-UTF-8 bytes after graph is built
    (root / "bad.md").write_bytes(b"\xff\xfe invalid utf-8")

    pack = build_context_pack(
        bundle, ["seed"], depth=1, direction="outbound", graph=graph
    )

    assert "bad" not in pack.omitted_concept_ids
    assert pack.problems == ()
    assert any(entry.concept_id == "bad" for entry in pack.entries)


def test_cached_graph_content_is_used_after_file_is_deleted(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "seed.md", title="Seed", body="[Missing](missing.md)\n")
    _write_concept(root / "missing.md", title="Missing")
    bundle = _bundle(root)

    # Build graph while both files exist, then remove missing.md so the read fails
    graph = build_bundle_graph(bundle)
    (root / "missing.md").unlink()

    pack = build_context_pack(
        bundle, ["seed"], depth=1, direction="outbound", graph=graph
    )

    assert "missing" not in pack.omitted_concept_ids
    assert pack.problems == ()
    assert any(entry.concept_id == "missing" for entry in pack.entries)


def test_uncached_unicode_decode_error_concept_in_omitted_and_problems(
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    path = root / "bad.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfe invalid utf-8")
    graph = BundleGraph(
        bundle_name="docs",
        concepts=(_uncached_entry("bad", path, root),),
    )

    pack = build_context_pack(_bundle(root), ["bad"], graph=graph)

    assert "bad" in pack.omitted_concept_ids
    assert any(p.kind == "read-error" and p.concept_id == "bad" for p in pack.problems)


def test_section_skip_keeps_unicode_frontmatter_route(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "café.md", title="Café")
    (root / "a.md").write_text(
        "---\ntype: concept\nresource: café.md\n---\n## Deep Dive\n[Café](café.md)\n",
        encoding="utf-8",
    )
    bundle = _bundle(root)
    graph = build_bundle_graph(bundle)
    source = next(c for c in graph.concepts if c.concept_id == "a")
    assert skipped_section_targets(source, {"Deep Dive"}) == set()
    assert _ids(
        build_context_pack(bundle, ["a"], graph=graph, skip_sections=["Deep Dive"])
    ) == ["a", "café"]


@pytest.mark.parametrize(
    ("seed", "depth", "expected", "errors"),
    [
        ("target", 0, ["target"], []),
        ("other", 1, ["other"], []),
        ("target", 1, ["target"], ["source"]),
        ("source", 1, [], ["source"]),
    ],
)
def test_section_skip_uncached_source(
    tmp_path: Path, seed: str, depth: int, expected: list[str], errors: list[str]
) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "source.md", title="Source", body="[Target](target.md)\n")
    _write_concept(root / "target.md", title="Target")
    _write_concept(root / "other.md", title="Other")
    bundle = _bundle(root)
    graph = build_bundle_graph(bundle)
    graph = replace(
        graph,
        concepts=tuple(
            _uncached_entry(c.concept_id, c.path, root) for c in graph.concepts
        ),
    )
    (root / "source.md").unlink()
    pack = build_context_pack(
        bundle, [seed], graph=graph, depth=depth, skip_sections=["Deep Dive"]
    )
    assert _ids(pack) == expected
    assert [(p.kind, p.concept_id) for p in pack.problems] == [
        ("read-error", source) for source in errors
    ]


def test_uncached_read_error_concept_in_omitted_and_problems(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    path = root / "missing.md"
    graph = BundleGraph(
        bundle_name="docs",
        concepts=(_uncached_entry("missing", path, root),),
    )

    pack = build_context_pack(_bundle(root), ["missing"], graph=graph)

    assert "missing" in pack.omitted_concept_ids
    assert any(
        p.kind == "read-error" and p.concept_id == "missing" for p in pack.problems
    )


def test_budget_stops_at_first_over_budget_entry(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    # stable order: a (seed), b (dist=1), c (dist=1); b is large, c is small
    _write_concept(root / "a.md", title="Alpha", body="[B](b.md) [C](c.md)\n")
    _write_concept(root / "b.md", title="Beta", body="X" * 200 + "\n")
    _write_concept(root / "c.md", title="Gamma")
    bundle = _bundle(root)

    a_size = len((root / "a.md").read_text(encoding="utf-8"))
    b_size = len((root / "b.md").read_text(encoding="utf-8"))
    # Budget fits a but not b; c would fit individually (knapsack) but prefix stops at b
    pack = build_context_pack(
        bundle, ["a"], depth=1, direction="outbound", budget_chars=a_size + b_size - 1
    )

    assert [e.concept_id for e in pack.entries] == ["a"]
    assert "b" in pack.omitted_concept_ids
    assert "c" in pack.omitted_concept_ids


def _write_status_bundle(root: Path) -> None:
    """Seed `hub` links to active, archived, untagged and a tagged-list concept."""
    _write_concept(
        root / "hub.md",
        title="Hub",
        extra="status: archived\n",
        body="[A](active.md) [R](archived.md) [N](none.md) [T](tagged.md)\n",
    )
    _write_concept(root / "active.md", title="Active", extra="status: active\n")
    _write_concept(root / "archived.md", title="Old", extra="status: archived\n")
    _write_concept(root / "none.md", title="None")
    _write_concept(
        root / "tagged.md", title="Tagged", extra="status: active\ntags: [x, y]\n"
    )


def _ids(pack: ContextPack) -> list[str]:
    return [e.concept_id for e in pack.entries]


def test_exclude_drops_matching_neighbour(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_status_bundle(root)

    pack = build_context_pack(_bundle(root), ["hub"], exclude=[("status", "archived")])

    assert _ids(pack) == ["hub", "active", "none", "tagged"]
    assert pack.filtered_concept_ids == ("archived",)
    assert pack.omitted_concept_ids == ()


def test_where_keeps_only_matching_neighbours(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_status_bundle(root)

    pack = build_context_pack(_bundle(root), ["hub"], where=[("status", "active")])

    assert _ids(pack) == ["hub", "active", "tagged"]
    assert pack.filtered_concept_ids == ("archived", "none")


def test_seed_is_kept_even_when_filtered_out(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_status_bundle(root)

    pack = build_context_pack(
        _bundle(root), ["hub"], depth=0, exclude=[("status", "archived")]
    )

    assert _ids(pack) == ["hub"]
    assert pack.filtered_concept_ids == ()


@pytest.mark.parametrize(
    ("where", "expected"),
    [
        ([("tags", "y")], ["hub", "tagged"]),
        ([("status", "active"), ("tags", "x")], ["hub", "tagged"]),
        ([("status", "active"), ("tags", "z")], ["hub"]),
        ([("missing", "")], ["hub"]),
    ],
)
def test_where_list_items_and_all_pairs(
    tmp_path: Path, where: list[tuple[str, str]], expected: list[str]
) -> None:
    root = tmp_path / "docs"
    _write_status_bundle(root)

    pack = build_context_pack(_bundle(root), ["hub"], where=where)

    assert _ids(pack) == expected


def test_exclude_any_pair_drops(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_status_bundle(root)

    pack = build_context_pack(
        _bundle(root),
        ["hub"],
        exclude=[("status", "archived"), ("tags", "x")],
    )

    assert _ids(pack) == ["hub", "active", "none"]


def test_yaml_set_items_match_like_a_list(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A", body="[B](b.md)\n")
    _write_concept(root / "b.md", title="B", extra="tags: !!set {internal: null}\n")

    pack = build_context_pack(_bundle(root), ["a"], exclude=[("tags", "internal")])

    assert _ids(pack) == ["a"]
    assert pack.filtered_concept_ids == ("b",)


def test_boolean_frontmatter_matches_yaml_spelling(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A", body="[B](b.md)\n")
    _write_concept(root / "b.md", title="B", extra="draft: true\n")

    pack = build_context_pack(_bundle(root), ["a"], exclude=[("draft", "true")])

    assert _ids(pack) == ["a"]
    assert pack.filtered_concept_ids == ("b",)


def test_null_frontmatter_matches_yaml_spelling(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A", body="[B](b.md)\n")
    _write_concept(root / "b.md", title="B", extra="owner:\n")

    assert _ids(
        build_context_pack(_bundle(root), ["a"], where=[("owner", "None")])
    ) == ["a"]
    assert _ids(
        build_context_pack(_bundle(root), ["a"], where=[("owner", "null")])
    ) == ["a", "b"]


def test_filtered_concept_still_traversed(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A", body="[B](b.md)\n")
    _write_concept(
        root / "b.md", title="B", extra="status: archived\n", body="[C](c.md)\n"
    )
    _write_concept(root / "c.md", title="C")

    pack = build_context_pack(
        _bundle(root),
        ["a"],
        depth=2,
        direction="outbound",
        exclude=[("status", "archived")],
    )

    assert _ids(pack) == ["a", "c"]


def test_filter_runs_before_budget(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A", body="[B](b.md) [C](c.md)\n")
    _write_concept(root / "b.md", title="B", extra="status: archived\n", body="X" * 500)
    _write_concept(root / "c.md", title="C")
    budget = sum(len((root / n).read_text(encoding="utf-8")) for n in ("a.md", "c.md"))

    pack = build_context_pack(
        _bundle(root), ["a"], budget_chars=budget, exclude=[("status", "archived")]
    )

    assert _ids(pack) == ["a", "c"]
    assert pack.omitted_concept_ids == ()


def test_empty_where_key_raises_value_error(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A")

    with pytest.raises(ValueError, match="non-empty"):
        build_context_pack(_bundle(root), ["a"], where=[("", "x")])


def test_empty_exclude_key_raises_value_error(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", title="A")

    with pytest.raises(ValueError, match="non-empty"):
        build_context_pack(_bundle(root), ["a"], exclude=[("", "x")])


def _bundle(root: Path) -> BundleConfig:
    return BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
    )


def _write_concept(
    path: Path,
    *,
    title: str = "Concept",
    body: str = "Body.\n",
    extra: str = "",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\ntype: concept\ntitle: {title}\n{extra}---\n{body}",
        encoding="utf-8",
        newline="\n",
    )


def _uncached_entry(concept_id: str, path: Path, root: Path) -> ConceptManifestEntry:
    return ConceptManifestEntry(
        concept_id=concept_id,
        path=path,
        bundle_root=root,
        mtime_ns=0,
        size=0,
        sha256="",
        frontmatter=MappingProxyType({"type": "concept"}),
    )
