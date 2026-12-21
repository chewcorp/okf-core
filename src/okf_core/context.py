"""Deterministic seed-based context pack assembly for OKF bundles."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal

from okf_core.cache_db import CacheProblem
from okf_core.config import BundleConfig
from okf_core.documents import DocumentParseError
from okf_core.graph import (
    BundleGraph,
    ConceptLink,
    build_bundle_graph,
    skipped_section_targets,
)
from okf_core.manifest import ConceptManifestEntry


@dataclass(frozen=True)
class ContextEntry:
    """A concept document entry in a context pack."""

    concept_id: str
    path: Path
    title: str | None
    content: str
    selection_reason: Literal["seed", "outbound-link", "backlink"]
    graph_distance: int
    char_count: int


@dataclass(frozen=True)
class ContextPackProblem:
    """A non-fatal problem encountered during context pack assembly."""

    kind: str  # "unknown-seed", "read-error", "parse-error"
    message: str
    concept_id: str = ""
    path: Path | None = None


@dataclass(frozen=True)
class ContextPack:
    """A deterministic seed-based context pack for one configured OKF bundle.

    ``cache_problems`` is the underlying graph's report that the bundle's
    SQLite cache was skipped (see ``BundleGraph.cache_problems``); it is not a
    pack problem because the pack itself was built completely from disk.

    ``filtered_concept_ids`` lists graph-expanded concepts dropped by the
    ``where``/``exclude`` frontmatter filters, in pack order.
    """

    bundle_name: str
    seeds: tuple[str, ...]
    entries: tuple[ContextEntry, ...]
    omitted_concept_ids: tuple[str, ...]
    problems: tuple[ContextPackProblem, ...]
    cache_problems: tuple[CacheProblem, ...] = ()
    filtered_concept_ids: tuple[str, ...] = ()


def build_context_pack(
    bundle: BundleConfig,
    seed_concept_ids: Sequence[str],
    *,
    graph: BundleGraph | None = None,
    depth: int = 1,
    direction: Literal["outbound", "inbound", "both"] = "both",
    budget_chars: int | None = None,
    where: Sequence[tuple[str, str]] = (),
    exclude: Sequence[tuple[str, str]] = (),
    skip_sections: Sequence[str] = (),
) -> ContextPack:
    """Build a deterministic context pack from seed concept IDs.

    Seeds appear first in the returned entries, in the order they were
    provided.  Graph-expanded concepts follow, ordered by distance then
    concept ID.  Budget trimming is a stable prefix: entries are added in
    order until adding the next would exceed ``budget_chars``, at which point
    all remaining concepts (including any that would individually fit) are
    omitted.  Character count is used as a proxy for token count.

    Problems are returned for unknown seeds and file-read errors.  Budget
    omissions and read errors are reported via ``omitted_concept_ids``;
    read errors are also reported in ``problems``.

    ``skip_sections`` excludes links under exactly matching level-2 headings
    from traversal in either direction, without changing document content.
    Names use the case-sensitive heading text without emphasis or code markup.
    Unreadable sources needed for traversal produce a problem and their links
    are not followed.

    ``where`` and ``exclude`` are ``(key, value)`` frontmatter filters applied
    to graph-expanded concepts before budget trimming; seeds are always kept.
    A concept stays only if it matches every ``where`` pair and no ``exclude``
    pair.  A pair matches when the frontmatter field equals ``value`` as text
    (booleans as ``true``/``false``, null as ``null``), or, for a list or set field, when any item
    does.  A missing field never matches.  Filtering does not change graph
    traversal: a filtered concept's neighbours are still discovered through
    it.  Dropped concepts are reported in ``filtered_concept_ids``.

    Concept content comes from ``ConceptManifestEntry.content`` so scanned
    entries reuse the manifest's raw Markdown snapshot instead of rereading.
    """
    if depth < 0:
        raise ValueError("depth must be greater than or equal to 0")
    if budget_chars is not None and budget_chars < 0:
        raise ValueError("budget_chars must be non-negative")
    if direction not in {"outbound", "inbound", "both"}:
        raise ValueError("direction must be 'outbound', 'inbound', or 'both'")
    if any(not key for key, _ in (*where, *exclude)):
        raise ValueError("frontmatter filter keys must be non-empty")

    resolved_graph = graph if graph is not None else build_bundle_graph(bundle)
    concept_index = {c.concept_id: c for c in resolved_graph.concepts}

    valid_seeds, seed_problems = _resolve_seeds(seed_concept_ids, concept_index)
    problems: list[ContextPackProblem] = list(seed_problems)

    outbound_adj, inbound_adj = _build_adjacency_maps(resolved_graph.links)
    section_names = set(skip_sections)
    section_problems: dict[str, ContextPackProblem] = {}

    @cache
    def skipped_targets(source: str) -> set[str] | None:
        """Classify a source only when traversal needs one of its edges."""
        entry = concept_index[source]
        try:
            return skipped_section_targets(entry, section_names)
        except (OSError, UnicodeDecodeError, DocumentParseError) as exc:
            kind = (
                "parse-error" if isinstance(exc, DocumentParseError) else "read-error"
            )
            section_problems[source] = ContextPackProblem(
                kind, str(exc), source, entry.path
            )
            return None

    def allowed(source: str, href: str) -> bool:
        if not section_names:
            return True
        skipped = skipped_targets(source)
        return skipped is not None and href not in skipped

    discovered, seed_order = _expand_from_seeds(
        valid_seeds,
        outbound_adj,
        inbound_adj,
        depth,
        direction,
        allowed,
    )

    ordered_ids = sorted(
        discovered.keys(), key=lambda cid: _sort_key(cid, discovered, seed_order)
    )

    ordered_ids, filtered = _filter_by_frontmatter(
        ordered_ids, discovered, concept_index, where, exclude
    )

    entries, omitted, read_error_problems = _assemble_entries(
        ordered_ids, discovered, concept_index, budget_chars
    )
    problems.extend(section_problems.values())
    problems.extend(
        p for p in read_error_problems if p.concept_id not in section_problems
    )

    return ContextPack(
        bundle_name=resolved_graph.bundle_name,
        seeds=tuple(valid_seeds),
        entries=tuple(entries),
        omitted_concept_ids=tuple(omitted),
        problems=tuple(problems),
        cache_problems=resolved_graph.cache_problems,
        filtered_concept_ids=tuple(filtered),
    )


def _resolve_seeds(
    seed_concept_ids: Sequence[str],
    concept_index: dict[str, ConceptManifestEntry],
) -> tuple[list[str], list[ContextPackProblem]]:
    """Deduplicate seed IDs, splitting them into valid seeds (present in
    concept_index, in first-occurrence order) and unknown-seed problems."""
    seen_seeds: set[str] = set()
    valid_seeds: list[str] = []
    problems: list[ContextPackProblem] = []
    for seed_id in seed_concept_ids:
        if seed_id in seen_seeds:
            continue
        seen_seeds.add(seed_id)
        if seed_id not in concept_index:
            problems.append(
                ContextPackProblem(
                    kind="unknown-seed",
                    message=f"Seed concept {seed_id!r} is not in the bundle",
                    concept_id=seed_id,
                )
            )
        else:
            valid_seeds.append(seed_id)
    return valid_seeds, problems


_Adjacency = dict[str, list[tuple[str, str]]]


def _build_adjacency_maps(
    links: Sequence[ConceptLink],
) -> tuple[_Adjacency, _Adjacency]:
    """Index each resolved neighbour with the href used to reach it."""
    outbound_adj: _Adjacency = {}
    inbound_adj: _Adjacency = {}
    for link in links:
        if link.target_concept_id is not None:
            outbound_adj.setdefault(link.source_concept_id, []).append(
                (link.target_concept_id, link.target)
            )
            inbound_adj.setdefault(link.target_concept_id, []).append(
                (link.source_concept_id, link.target)
            )
    return outbound_adj, inbound_adj


def _expand_from_seeds(
    valid_seeds: list[str],
    outbound_adj: _Adjacency,
    inbound_adj: _Adjacency,
    depth: int,
    direction: Literal["outbound", "inbound", "both"],
    allowed: Callable[[str, str], bool],
) -> tuple[
    dict[str, tuple[int, Literal["seed", "outbound-link", "backlink"]]],
    dict[str, int],
]:
    """Run BFS from valid_seeds up to `depth` hops per `direction`, returning the
    discovered map (concept_id -> (distance, selection_reason)) and the seed_order
    map (seed concept_id -> input position) used for stable sorting."""
    discovered: dict[str, tuple[int, Literal["seed", "outbound-link", "backlink"]]] = {}
    seed_order: dict[str, int] = {}
    for i, seed_id in enumerate(valid_seeds):
        if seed_id not in discovered:
            discovered[seed_id] = (0, "seed")
            seed_order[seed_id] = i

    frontier: list[str] = list(valid_seeds)
    for d in range(1, depth + 1):
        next_frontier: list[str] = []
        for current_id in frontier:
            if direction != "inbound":
                for nid, href in outbound_adj.get(current_id, []):
                    if nid not in discovered and allowed(current_id, href):
                        discovered[nid] = (d, "outbound-link")
                        next_frontier.append(nid)
            if direction != "outbound":
                for nid, href in inbound_adj.get(current_id, []):
                    if nid not in discovered and allowed(nid, href):
                        discovered[nid] = (d, "backlink")
                        next_frontier.append(nid)
        frontier = sorted(next_frontier)

    return discovered, seed_order


def _filter_by_frontmatter(
    ordered_ids: list[str],
    discovered: dict[str, tuple[int, Literal["seed", "outbound-link", "backlink"]]],
    concept_index: dict[str, ConceptManifestEntry],
    where: Sequence[tuple[str, str]],
    exclude: Sequence[tuple[str, str]],
) -> tuple[list[str], list[str]]:
    """Split ordered_ids into (kept, filtered); seeds are always kept."""
    kept: list[str] = []
    filtered: list[str] = []
    for concept_id in ordered_ids:
        frontmatter = concept_index[concept_id].frontmatter
        keep = discovered[concept_id][1] == "seed" or (
            all(_field_matches(frontmatter, k, v) for k, v in where)
            and not any(_field_matches(frontmatter, k, v) for k, v in exclude)
        )
        (kept if keep else filtered).append(concept_id)
    return kept, filtered


def _field_matches(frontmatter: Mapping[str, object], key: str, value: str) -> bool:
    if key not in frontmatter:
        return False
    raw = frontmatter[key]
    items = raw if isinstance(raw, (list, tuple, set, frozenset)) else (raw,)
    return any(_as_text(item) == value for item in items)


def _as_text(item: object) -> str:
    # Match YAML spelling: str(True) is "True" and str(None) is "None".
    if item is None:
        return "null"
    return str(item).lower() if isinstance(item, bool) else str(item)


def _assemble_entries(
    ordered_ids: list[str],
    discovered: dict[str, tuple[int, Literal["seed", "outbound-link", "backlink"]]],
    concept_index: dict[str, ConceptManifestEntry],
    budget_chars: int | None,
) -> tuple[list[ContextEntry], list[str], list[ContextPackProblem]]:
    """Build ContextEntry objects for ordered_ids under a stable-prefix budget
    cutoff: once a concept would push total_chars over budget_chars, that concept
    and all subsequent concepts are omitted (no knapsack repacking). Concepts whose
    content raises OSError/UnicodeDecodeError are also omitted and reported as
    read-error problems. Content is read via ConceptManifestEntry.content (never a
    fresh Path read) to preserve scan-time caching."""
    entries: list[ContextEntry] = []
    omitted: list[str] = []
    problems: list[ContextPackProblem] = []
    total_chars = 0
    budget_exhausted = False

    for concept_id in ordered_ids:
        distance, reason = discovered[concept_id]
        entry_meta = concept_index[concept_id]

        if budget_exhausted:
            omitted.append(concept_id)
            continue

        try:
            content = entry_meta.content
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(
                ContextPackProblem(
                    kind="read-error",
                    message=str(exc),
                    concept_id=concept_id,
                    path=entry_meta.path,
                )
            )
            omitted.append(concept_id)
            continue

        char_count = len(content)

        if budget_chars is not None and total_chars + char_count > budget_chars:
            omitted.append(concept_id)
            budget_exhausted = True
            continue

        entries.append(
            ContextEntry(
                concept_id=concept_id,
                path=entry_meta.path,
                title=_extract_title(entry_meta),
                content=content,
                selection_reason=reason,
                graph_distance=distance,
                char_count=char_count,
            )
        )
        total_chars += char_count

    return entries, omitted, problems


def _sort_key(
    concept_id: str,
    discovered: dict[str, tuple[int, Literal["seed", "outbound-link", "backlink"]]],
    seed_order: dict[str, int],
) -> tuple[int, int, str]:
    distance, reason = discovered[concept_id]
    if reason == "seed":
        # Seeds come first (group 0), ordered by input position
        return (0, seed_order[concept_id], "")
    # Graph-expanded come after (group = distance >= 1), then stable by concept_id
    return (distance, 0, concept_id)


def _extract_title(entry: ConceptManifestEntry) -> str | None:
    raw = entry.frontmatter.get("title")
    if raw is None:
        return None
    title = re.sub(r"[\r\n]+", " ", str(raw)).strip()
    return title if title else None
