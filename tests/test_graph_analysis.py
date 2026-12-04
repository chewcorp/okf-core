"""Tests for deterministic structural analysis of a normalized graph."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from okf_core import (
    ArticulationPoint,
    BundleConfig,
    BundleGraphAnalysis,
    CandidateConceptsError,
    CandidateConceptsResult,
    GraphAnalysisError,
    GraphModelEdge,
    GraphModelExcludedLink,
    GraphModelNode,
    GraphModelSelfLink,
    NormalizedBundleGraph,
    RankedConcept,
    WeaklyConnectedComponents,
    analyze_normalized_graph,
    find_candidate_concepts,
)


def _model(
    *nodes: GraphModelNode,
    edges: tuple[GraphModelEdge, ...] = (),
    name: str = "docs",
    self_links: tuple[GraphModelSelfLink, ...] = (),
    excluded_links: tuple[GraphModelExcludedLink, ...] = (),
) -> NormalizedBundleGraph:
    return NormalizedBundleGraph(
        bundle_name=name,
        nodes=tuple(sorted(nodes, key=lambda node: node.concept_id)),
        edges=tuple(sorted(edges, key=lambda edge: (edge.source_id, edge.target_id))),
        self_links=self_links,
        excluded_links=excluded_links,
    )


def _node(
    concept_id: str,
    *,
    inbound: int = 0,
    outbound: int = 0,
    pagerank: float = 0.0,
    is_orphan: bool | None = None,
    unique_in: int | None = None,
    unique_out: int | None = None,
) -> GraphModelNode:
    orphan = inbound == 0 and outbound == 0 if is_orphan is None else is_orphan
    return GraphModelNode(
        concept_id=concept_id,
        path=f"{concept_id}.md",
        type="note",
        title=concept_id,
        description=None,
        inbound_link_count=inbound,
        outbound_link_count=outbound,
        pagerank=pagerank,
        is_orphan=orphan,
        unique_inbound_degree=inbound if unique_in is None else unique_in,
        unique_outbound_degree=outbound if unique_out is None else unique_out,
    )


def _edge(source: str, target: str, count: int = 1) -> GraphModelEdge:
    return GraphModelEdge(
        source_id=source,
        target_id=target,
        instance_count=count,
        texts=tuple(f"t{i}" for i in range(count)),
    )


def _path_abc() -> NormalizedBundleGraph:
    return _model(
        _node("a", outbound=1, unique_out=1, pagerank=0.1),
        _node("b", inbound=1, outbound=1, unique_in=1, unique_out=1, pagerank=0.8),
        _node("c", inbound=1, unique_in=1, pagerank=0.1),
        edges=(_edge("a", "b"), _edge("b", "c")),
    )


def _two_cliques_sharing_m() -> NormalizedBundleGraph:
    return _model(
        _node("a", inbound=2, outbound=2, unique_in=2, unique_out=2, pagerank=0.1),
        _node("b", inbound=2, outbound=2, unique_in=2, unique_out=2, pagerank=0.1),
        _node("m", inbound=4, outbound=4, unique_in=4, unique_out=4, pagerank=0.5),
        _node("x", inbound=2, outbound=2, unique_in=2, unique_out=2, pagerank=0.15),
        _node("y", inbound=2, outbound=2, unique_in=2, unique_out=2, pagerank=0.15),
        edges=(
            _edge("a", "b"),
            _edge("b", "a"),
            _edge("a", "m"),
            _edge("m", "a"),
            _edge("b", "m"),
            _edge("m", "b"),
            _edge("m", "x"),
            _edge("x", "m"),
            _edge("m", "y"),
            _edge("y", "m"),
            _edge("x", "y"),
            _edge("y", "x"),
        ),
    )


def test_empty_bundle_overview_is_zeroed() -> None:
    analysis = analyze_normalized_graph(_model())

    overview = analysis.overview
    assert analysis.bundle_name == "docs"
    assert overview.concept_count == 0
    assert overview.link_instance_count == 0
    assert overview.unique_directed_edge_count == 0
    assert overview.density == 0.0
    assert overview.reciprocal_edge_ratio == 0.0
    assert overview.mean_in_degree == 0.0
    assert overview.median_in_degree == 0.0
    assert overview.mean_out_degree == 0.0
    assert overview.median_out_degree == 0.0


def test_empty_bundle_has_no_components_rankings_or_diagnostics() -> None:
    analysis = analyze_normalized_graph(_model())

    assert analysis.components == WeaklyConnectedComponents(
        count=0, sizes=(), other_memberships=()
    )
    assert analysis.articulation_points == ()
    assert analysis.top_by_pagerank == ()
    assert analysis.top_by_inbound == ()
    assert analysis.diagnostics.orphans == ()
    assert analysis.diagnostics.zero_inbound == ()
    assert analysis.diagnostics.zero_outbound == ()


def test_single_isolate_density_and_degrees_are_zero() -> None:
    analysis = analyze_normalized_graph(_model(_node("solo")))

    overview = analysis.overview
    assert overview.concept_count == 1
    assert overview.density == 0.0
    assert overview.reciprocal_edge_ratio == 0.0
    assert overview.mean_in_degree == 0.0
    assert overview.median_in_degree == 0.0
    assert overview.mean_out_degree == 0.0
    assert overview.median_out_degree == 0.0


def test_single_isolate_is_largest_component_without_other_memberships() -> None:
    analysis = analyze_normalized_graph(_model(_node("solo")))

    assert analysis.components.count == 1
    assert analysis.components.sizes == (1,)
    assert analysis.components.other_memberships == ()
    assert analysis.articulation_points == ()
    assert analysis.diagnostics.orphans == ("solo",)
    assert analysis.diagnostics.zero_inbound == ("solo",)
    assert analysis.diagnostics.zero_outbound == ("solo",)


def test_two_isolates_other_membership_is_the_higher_slug() -> None:
    analysis = analyze_normalized_graph(_model(_node("a"), _node("z")))

    assert analysis.components.count == 2
    assert analysis.components.sizes == (1, 1)
    assert analysis.components.other_memberships == (("z",),)
    assert analysis.articulation_points == ()


@pytest.mark.parametrize(
    ("edges", "expected_density", "expected_ratio"),
    [
        ((_edge("a", "b"), _edge("b", "a")), 1.0, 1.0),
        ((_edge("a", "b"),), 0.5, 0.0),
    ],
    ids=["reciprocal", "one-way"],
)
def test_two_node_density_and_reciprocal_ratio(
    edges: tuple[GraphModelEdge, ...],
    expected_density: float,
    expected_ratio: float,
) -> None:
    unique_out = {"a": 0, "b": 0}
    unique_in = {"a": 0, "b": 0}
    for edge in edges:
        unique_out[edge.source_id] += 1
        unique_in[edge.target_id] += 1
    analysis = analyze_normalized_graph(
        _model(
            _node("a", outbound=unique_out["a"], unique_out=unique_out["a"]),
            _node("b", inbound=unique_in["b"], unique_in=unique_in["b"]),
            edges=edges,
        )
    )

    assert analysis.overview.unique_directed_edge_count == len(edges)
    assert analysis.overview.density == expected_density
    assert analysis.overview.reciprocal_edge_ratio == expected_ratio


def test_one_way_pair_even_n_median_is_midpoint() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("a", outbound=1, unique_out=1),
            _node("b", inbound=1, unique_in=1),
            edges=(_edge("a", "b"),),
        )
    )

    assert analysis.overview.mean_in_degree == 0.5
    assert analysis.overview.median_in_degree == 0.5
    assert analysis.overview.mean_out_degree == 0.5
    assert analysis.overview.median_out_degree == 0.5


def test_repeated_instances_sum_into_link_instance_count_not_unique_edges() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("a", outbound=3, unique_out=1),
            _node("b", inbound=3, unique_in=1),
            edges=(_edge("a", "b", count=3),),
        )
    )

    assert analysis.overview.link_instance_count == 3
    assert analysis.overview.unique_directed_edge_count == 1


def test_multi_component_omits_largest_membership() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("a", outbound=1, unique_out=1),
            _node("b", inbound=1, outbound=1, unique_in=1, unique_out=1),
            _node("c", inbound=1, unique_in=1),
            _node("d", outbound=1, unique_out=1),
            _node("e", inbound=1, unique_in=1),
            _node("f"),
            edges=(_edge("a", "b"), _edge("b", "c"), _edge("d", "e")),
        )
    )

    assert analysis.components.count == 3
    assert analysis.components.sizes == (3, 2, 1)
    assert analysis.components.other_memberships == (("d", "e"), ("f",))


def test_largest_component_tie_breaks_by_min_member_id() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("a", outbound=1, unique_out=1),
            _node("z", inbound=1, unique_in=1),
            _node("m", outbound=1, unique_out=1),
            _node("n", inbound=1, unique_in=1),
            edges=(_edge("a", "z"), _edge("m", "n")),
        )
    )

    assert analysis.components.sizes == (2, 2)
    assert analysis.components.other_memberships == (("m", "n"),)


def test_bridge_path_middle_node_is_articulation_point() -> None:
    analysis = analyze_normalized_graph(_path_abc())

    assert analysis.articulation_points == (
        ArticulationPoint(concept_id="b", regions=(("a",), ("c",))),
    )


def test_triangle_has_no_articulation_points() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("a", inbound=1, outbound=1, unique_in=1, unique_out=1),
            _node("b", inbound=1, outbound=1, unique_in=1, unique_out=1),
            _node("c", inbound=1, outbound=1, unique_in=1, unique_out=1),
            edges=(_edge("a", "b"), _edge("b", "c"), _edge("c", "a")),
        )
    )

    assert analysis.articulation_points == ()


def test_two_cliques_sharing_one_vertex_articulates_the_shared_node() -> None:
    analysis = analyze_normalized_graph(_two_cliques_sharing_m())

    assert analysis.articulation_points == (
        ArticulationPoint(concept_id="m", regions=(("a", "b"), ("x", "y"))),
    )


def test_star_center_is_root_articulation_point() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("a", outbound=2, unique_out=2),
            _node("b", inbound=1, unique_in=1),
            _node("c", inbound=1, unique_in=1),
            edges=(_edge("a", "b"), _edge("a", "c")),
        )
    )

    assert analysis.articulation_points == (
        ArticulationPoint(concept_id="a", regions=(("b",), ("c",))),
    )


def test_shared_higher_slug_hub_is_one_component_and_an_articulation_point() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("a", outbound=1, unique_out=1),
            _node("m", outbound=1, unique_out=1),
            _node("z", inbound=2, unique_in=2),
            edges=(_edge("a", "z"), _edge("m", "z")),
        )
    )

    assert analysis.components.count == 1
    assert analysis.components.sizes == (3,)
    assert analysis.articulation_points == (
        ArticulationPoint(concept_id="z", regions=(("a",), ("m",))),
    )


def test_size_two_component_has_no_articulation_point() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("a", outbound=1, unique_out=1),
            _node("b", inbound=1, unique_in=1),
            edges=(_edge("a", "b"),),
        )
    )

    assert analysis.articulation_points == ()


@pytest.mark.parametrize(
    "payload",
    [None, {}, [], "bundle", object()],
    ids=["none", "mapping", "list", "string", "object"],
)
def test_wrong_type_raises_graph_analysis_error(payload: object) -> None:
    with pytest.raises(GraphAnalysisError, match="NormalizedBundleGraph"):
        analyze_normalized_graph(payload)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "top_n",
    [-1, True, False, 1.5, "10", None],
    ids=["negative", "true", "false", "float", "string", "none"],
)
def test_invalid_top_n_raises_graph_analysis_error(top_n: object) -> None:
    with pytest.raises(GraphAnalysisError, match="top_n"):
        analyze_normalized_graph(_model(_node("a")), top_n=top_n)  # type: ignore[arg-type]


def test_equal_pagerank_tie_breaks_slug_asc() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("b", pagerank=0.4),
            _node("a", pagerank=0.4),
            _node("c", pagerank=0.2),
        )
    )

    assert analysis.top_by_pagerank == (
        RankedConcept(concept_id="a", value=0.4),
        RankedConcept(concept_id="b", value=0.4),
        RankedConcept(concept_id="c", value=0.2),
    )


def test_equal_inbound_tie_breaks_slug_asc() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("b", inbound=3, unique_in=1),
            _node("a", inbound=3, unique_in=0),
            _node("c", inbound=1, unique_in=2),
        )
    )

    assert analysis.top_by_inbound == (
        RankedConcept(concept_id="a", value=3.0),
        RankedConcept(concept_id="b", value=3.0),
        RankedConcept(concept_id="c", value=1.0),
    )


def test_inbound_ranking_uses_okf_count_not_unique_degree() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("heavy", inbound=5, unique_in=1, pagerank=0.1),
            _node("unique", inbound=2, unique_in=4, pagerank=0.9),
        )
    )

    assert [row.concept_id for row in analysis.top_by_inbound] == ["heavy", "unique"]
    assert [row.concept_id for row in analysis.top_by_pagerank] == ["unique", "heavy"]


@pytest.mark.parametrize("top_n", [1, 2])
def test_top_n_cut_is_stable_for_tied_pagerank(top_n: int) -> None:
    model = _model(
        _node("b", pagerank=0.5),
        _node("a", pagerank=0.5),
        _node("c", pagerank=0.5),
    )

    analysis = analyze_normalized_graph(model, top_n=top_n)

    assert [row.concept_id for row in analysis.top_by_pagerank] == ["a", "b", "c"][
        :top_n
    ]


def test_top_n_cannot_exceed_node_count() -> None:
    analysis = analyze_normalized_graph(_model(_node("a"), _node("b")), top_n=10)

    assert len(analysis.top_by_pagerank) == 2
    assert len(analysis.top_by_inbound) == 2


def test_self_link_only_node_is_not_orphan_or_zero_degree() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node(
                "loop",
                inbound=2,
                outbound=2,
                unique_in=0,
                unique_out=0,
                is_orphan=False,
                pagerank=1.0,
            ),
            self_links=(
                GraphModelSelfLink(
                    concept_id="loop", instance_count=2, texts=("a", "b")
                ),
            ),
        )
    )

    assert analysis.overview.unique_directed_edge_count == 0
    assert analysis.overview.mean_in_degree == 0.0
    assert analysis.overview.mean_out_degree == 0.0
    assert analysis.diagnostics.orphans == ()
    assert analysis.diagnostics.zero_inbound == ()
    assert analysis.diagnostics.zero_outbound == ()
    assert analysis.components.sizes == (1,)
    assert analysis.articulation_points == ()


def test_self_links_and_excluded_links_stay_off_undirected_projection() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("a", outbound=1, unique_out=0, is_orphan=False),
            _node("z"),
            self_links=(
                GraphModelSelfLink(concept_id="a", instance_count=1, texts=("self",)),
            ),
            excluded_links=(
                GraphModelExcludedLink(
                    source_id="a",
                    target_id="ghost",
                    text="x",
                    reason="unlisted-endpoint",
                    source_path="a.md",
                    target_path="ghost.md",
                ),
            ),
        )
    )

    assert analysis.components.count == 2
    assert analysis.components.sizes == (1, 1)
    assert analysis.components.other_memberships == (("z",),)
    assert analysis.articulation_points == ()


def test_self_loop_on_edges_does_not_join_the_undirected_projection() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("solo", outbound=1, inbound=1, unique_in=0, unique_out=0),
            edges=(_edge("solo", "solo"),),
        )
    )

    assert analysis.overview.unique_directed_edge_count == 1
    assert analysis.components.sizes == (1,)
    assert analysis.articulation_points == ()


def test_unlisted_edge_endpoint_stays_off_the_undirected_projection() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("a", outbound=1, unique_out=0),
            _node("b"),
            edges=(_edge("a", "ghost"),),
        )
    )

    assert analysis.components.count == 2
    assert analysis.components.sizes == (1, 1)


def test_diagnostics_follow_okf_orphan_and_zero_counts() -> None:
    analysis = analyze_normalized_graph(
        _model(
            _node("orphan"),
            _node("sink", inbound=2, unique_in=1),
            _node("source", outbound=2, unique_out=1),
            _node("both", inbound=1, outbound=1, unique_in=1, unique_out=1),
            edges=(_edge("source", "sink"), _edge("both", "both")),
        )
    )

    assert analysis.diagnostics.orphans == ("orphan",)
    assert analysis.diagnostics.zero_inbound == ("orphan", "source")
    assert analysis.diagnostics.zero_outbound == ("orphan", "sink")


def test_repeated_analysis_portable_dict_is_byte_identical() -> None:
    model = _two_cliques_sharing_m()
    first = analyze_normalized_graph(model, top_n=3)
    second = analyze_normalized_graph(model, top_n=3)

    dumped = json.dumps(first.to_portable_dict(), sort_keys=True, separators=(",", ":"))
    assert dumped == json.dumps(
        second.to_portable_dict(), sort_keys=True, separators=(",", ":")
    )
    assert isinstance(first, BundleGraphAnalysis)
    assert "timestamp" not in dumped
    assert "/tmp/" not in dumped
    assert first.to_portable_dict()["bundle_name"] == "docs"


def _candidate_bundle(root: Path, **overrides: object) -> BundleConfig:
    values: dict[str, object] = {
        "name": "docs",
        "bundle_root": root,
        "include": ("**/*.md",),
        "exclude": (),
        "reserved_filenames": ("index.md", "log.md"),
        "concept_path_strategy": "relative-path",
    }
    values.update(overrides)
    return BundleConfig(**values)  # type: ignore[arg-type]


def _write_note(
    path: Path, *, title: str | None, body: str, extra_frontmatter: str = ""
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    title_line = f"title: {title}\n" if title is not None else ""
    path.write_text(
        f"---\ntype: concept\n{title_line}{extra_frontmatter}---\n{body}",
        encoding="utf-8",
    )


def _write_recurring_phrase(root: Path) -> None:
    bodies = (
        "The graph centrality appears here.\n",
        "THE GRAPH CENTRALITY appears here.\n",
        "the graph centrality appears here.\n",
    )
    titles = ("Alpha", "Beta", "Gamma")
    for name, title, body in zip(("a", "b", "c"), titles, bodies, strict=True):
        _write_note(root / f"{name}.md", title=title, body=body)


def _recurring_phrases(root: Path) -> CandidateConceptsResult:
    return find_candidate_concepts(_candidate_bundle(root))


def test_phrase_in_three_concepts_without_that_title_is_reported(
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    _write_recurring_phrase(root)

    result = _recurring_phrases(root)

    assert isinstance(result, CandidateConceptsResult)
    match = next(
        candidate
        for candidate in result.candidates
        if candidate.phrase == "graph centrality"
    )
    assert match.concept_count == 3
    assert match.total_count == 3
    assert match.example_concept_ids == ("a", "b", "c")
    assert result.problems == ()


def test_phrase_is_not_reported_once_a_concept_title_matches(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_recurring_phrase(root)
    _write_note(
        root / "defined.md",
        title="Graph Centrality",
        body="Already written up.\n",
    )

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "graph centrality" not in phrases
    assert "appears" in phrases


def test_title_with_stopwords_suppresses_the_content_phrase(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_recurring_phrase(root)
    _write_note(
        root / "defined.md",
        title="The Graph Centrality",
        body="Already written up.\n",
    )

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "graph centrality" not in phrases
    assert "graph" in phrases
    assert "appears" in phrases


def test_alias_suppresses_the_same_phrase(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_recurring_phrase(root)
    _write_note(
        root / "defined.md",
        title="Defined",
        body="Already written up.\n",
        extra_frontmatter="aliases:\n  - Graph centrality\n",
    )

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "graph centrality" not in phrases


def test_singular_alias_string_suppresses_the_phrase(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_recurring_phrase(root)
    _write_note(
        root / "defined.md",
        title="Defined",
        body="Already written up.\n",
        extra_frontmatter='alias: "Graph centrality"\n',
    )

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "graph centrality" not in phrases


@pytest.mark.parametrize(
    "body",
    [
        "```\ngraph centrality\n```\nLocal wording.\n",
        "    graph centrality\n\nLocal wording.\n",
        "Use `graph centrality` today.\n",
        "See the [notes](https://example.test/graph-centrality) today.\n",
    ],
    ids=["fenced-code", "indented-code", "inline-code", "link-destination"],
)
def test_code_and_link_destinations_are_not_candidate_prose(
    tmp_path: Path, body: str
) -> None:
    root = tmp_path / "docs"
    for name, title in (("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")):
        _write_note(root / f"{name}.md", title=title, body=body)

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "graph centrality" not in phrases


def test_frontmatter_is_not_candidate_prose(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    for name, title in (("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")):
        _write_note(
            root / f"{name}.md",
            title=title,
            body="Local wording.\n",
            extra_frontmatter="description: graph centrality\n",
        )

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "graph centrality" not in phrases


def test_displayed_link_text_stays_eligible_prose(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    body = "See [graph centrality](https://example.test/docs) today.\n"
    for name, title in (("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")):
        _write_note(root / f"{name}.md", title=title, body=body)

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "graph centrality" in phrases


@pytest.mark.parametrize("mark", [".", "!", "?"])
def test_phrase_does_not_cross_a_sentence_boundary(tmp_path: Path, mark: str) -> None:
    root = tmp_path / "docs"
    body = f"The graph{mark} Centrality appears here.\n"
    for name, title in (("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")):
        _write_note(root / f"{name}.md", title=title, body=body)

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "graph centrality" not in phrases
    assert "centrality appears" in phrases


def test_heading_does_not_join_the_following_paragraph(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    body = "## Latency\n\nBudget allocation stays local.\n"
    for name, title in (("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")):
        _write_note(root / f"{name}.md", title=title, body=body)

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "latency budget" not in phrases
    assert "budget allocation" in phrases


def test_soft_wrapped_phrase_stays_together(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    body = "Graph\ncentrality appears here.\n"
    for name, title in (("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")):
        _write_note(root / f"{name}.md", title=title, body=body)

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "graph centrality" in phrases


def test_inline_code_breaks_the_surrounding_phrase(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    body = "Graph `hidden` centrality appears here.\n"
    for name, title in (("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")):
        _write_note(root / f"{name}.md", title=title, body=body)

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "graph centrality" not in phrases
    assert "centrality appears" in phrases


def test_decomposed_accent_matches_the_composed_title(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_note(
        root / "a.md",
        title="Alpha",
        body="Cafe\u0301 centrality appears here.\n",
    )
    _write_note(
        root / "b.md",
        title="Beta",
        body="Cafe\u0301 centrality appears here.\n",
    )
    _write_note(
        root / "c.md",
        title="Gamma",
        body="Cafe\u0301 centrality appears here.\n",
    )
    _write_note(
        root / "defined.md",
        title="Caf\u00e9 Centrality",
        body="Already written up.\n",
    )

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "caf\u00e9 centrality" not in phrases
    assert "appears" in phrases


def test_curly_quoted_title_is_not_a_separate_candidate(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_note(
        root / "defined.md",
        title="Graph Centrality",
        body="Already written up.\n",
    )
    quoted = "We call it \u2018Graph Centrality\u2019.\n"
    for name, title in (("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")):
        _write_note(root / f"{name}.md", title=title, body=quoted)

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "graph centrality'" not in phrases
    assert "graph centrality" not in phrases


def test_internal_apostrophe_stays_inside_the_word(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    body = "We don't invent a fresh phrase here.\n"
    for name, title in (("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")):
        _write_note(root / f"{name}.md", title=title, body=body)

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "don" not in phrases
    assert "fresh phrase" in phrases


def test_devanagari_word_stays_one_token(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    body = "\u0928\u092e\u0938\u094d\u0924\u0947 appears here.\n"
    for name, title in (("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")):
        _write_note(root / f"{name}.md", title=title, body=body)

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "\u0928\u092e\u0938\u094d\u0924\u0947" in phrases
    assert "\u0928\u092e\u0938" not in phrases


def test_unstatable_link_target_does_not_abort_discovery(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_recurring_phrase(root)
    long_name = ("\u65e5" * 86) + ".md"
    try:
        (root / long_name).exists()
    except OSError:
        pass
    else:
        pytest.skip("this filesystem accepts the oversized filename")
    _write_note(
        root / "linked.md",
        title="Linked",
        body=f"See the [notes]({long_name}) today.\n",
    )

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "graph centrality" in phrases


def test_stopword_breaks_a_phrase(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    body = "The graph of centrality appears.\n"
    for name, title in (("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")):
        _write_note(root / f"{name}.md", title=title, body=body)

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "graph centrality" not in phrases
    assert "graph" in phrases
    assert "centrality" in phrases


def test_candidate_concepts_are_deterministic(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_recurring_phrase(root)
    bundle = _candidate_bundle(root)

    first = find_candidate_concepts(bundle)
    second = find_candidate_concepts(bundle)

    assert first == second
    assert [candidate.phrase for candidate in first.candidates] == [
        "appears",
        "centrality",
        "centrality appears",
        "graph",
        "graph centrality",
        "graph centrality appears",
    ]


def test_higher_total_count_ranks_ahead_of_equal_concept_count(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_note(
        root / "a.md",
        title="Alpha",
        body="Graph centrality. Graph centrality. Latent topic.\n",
    )
    _write_note(root / "b.md", title="Beta", body="Graph centrality. Latent topic.\n")
    _write_note(root / "c.md", title="Gamma", body="Graph centrality. Latent topic.\n")

    result = _recurring_phrases(root)
    phrases = [candidate.phrase for candidate in result.candidates]
    repeated = next(
        candidate
        for candidate in result.candidates
        if candidate.phrase == "graph centrality"
    )

    assert repeated.total_count == 4
    assert repeated.concept_count == 3
    assert phrases.index("graph centrality") < phrases.index("latent topic")


def test_example_concept_ids_are_the_first_five_sorted_ids(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    for name in ("f", "a", "c", "e", "b", "d"):
        _write_note(
            root / f"{name}.md",
            title=name.upper(),
            body="Graph centrality appears here.\n",
        )

    match = next(
        candidate
        for candidate in _recurring_phrases(root).candidates
        if candidate.phrase == "graph centrality"
    )

    assert match.concept_count == 6
    assert match.example_concept_ids == ("a", "b", "c", "d", "e")


def test_phrase_below_min_concepts_is_not_reported(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_note(root / "a.md", title="Alpha", body="Graph centrality appears here.\n")
    _write_note(root / "b.md", title="Beta", body="Graph centrality appears here.\n")

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert phrases == []


def test_max_ngram_limits_phrase_length(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_recurring_phrase(root)

    result = find_candidate_concepts(_candidate_bundle(root), max_ngram=1)

    assert "graph centrality" not in [
        candidate.phrase for candidate in result.candidates
    ]
    assert "graph" in [candidate.phrase for candidate in result.candidates]


def test_limit_zero_returns_no_candidates(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_recurring_phrase(root)

    result = find_candidate_concepts(_candidate_bundle(root), limit=0)

    assert result.candidates == ()


def test_invalid_alias_is_a_problem_and_does_not_suppress(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_recurring_phrase(root)
    _write_note(
        root / "defined.md",
        title="Defined",
        body="Already written up.\n",
        extra_frontmatter="aliases: 4\n",
    )

    result = _recurring_phrases(root)

    assert "graph centrality" in [candidate.phrase for candidate in result.candidates]
    assert [problem.kind for problem in result.problems] == ["invalid-alias"]
    assert result.problems[0].concept_id == "defined"


def test_punctuation_only_title_does_not_exclude_body_phrases(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_recurring_phrase(root)
    _write_note(root / "marks.md", title='"???"', body="Marks only.\n")
    _write_note(root / "untitled.md", title=None, body="No title here.\n")

    phrases = [candidate.phrase for candidate in _recurring_phrases(root).candidates]

    assert "graph centrality" in phrases


def test_decode_error_is_reported_without_dropping_other_concepts(
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    _write_recurring_phrase(root)
    (root / "bad.md").write_bytes(b"\xff\xfe not utf-8")

    result = _recurring_phrases(root)

    assert "graph centrality" in [candidate.phrase for candidate in result.candidates]
    assert any(problem.kind == "decode-error" for problem in result.problems)


def test_candidate_concepts_does_not_create_a_cache_or_edit_notes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    _write_recurring_phrase(root)
    before = {path: path.read_bytes() for path in sorted(root.glob("*.md"))}
    cache = tmp_path / "cache"

    find_candidate_concepts(_candidate_bundle(root, okf_cache_dir=cache))

    after = {path: path.read_bytes() for path in sorted(root.glob("*.md"))}
    assert after == before
    assert not cache.exists()


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"min_concepts": True}, "min_concepts"),
        ({"min_concepts": 0}, "min_concepts"),
        ({"max_ngram": 1.5}, "max_ngram"),
        ({"max_ngram": 0}, "max_ngram"),
        ({"limit": -1}, "limit"),
        ({"limit": "50"}, "limit"),
    ],
)
def test_invalid_candidate_arguments_raise(
    tmp_path: Path, kwargs: dict[str, object], match: str
) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    bundle = _candidate_bundle(root)

    with pytest.raises(CandidateConceptsError, match=match):
        find_candidate_concepts(bundle, **kwargs)  # type: ignore[arg-type]


def test_non_bundle_raises_candidate_concepts_error() -> None:
    with pytest.raises(CandidateConceptsError, match="BundleConfig"):
        find_candidate_concepts(object())  # type: ignore[arg-type]
