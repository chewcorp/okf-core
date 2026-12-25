"""Plugin and FTS5 search for OKF bundles.

The ``concept_fts`` table lives inside the bundle's ``okf-cache.db`` but is
not part of its versioned schema: it is a derived index, rebuilt from the
bundle on every refresh, so it is created lazily here (only when a refresh is
about to write it) rather than by a cache migration step.
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from okf_core.cache_db import (
    CacheDatabase,
    CacheSchemaError,
    _write_transaction,
    open_cache,
)
from okf_core.config import BundleConfig
from okf_core.graph import GraphProblem, build_bundle_graph
from okf_core.hooks import get_hook_manager
from okf_core.listing import (
    BundleListing,
    ConceptListing,
    ListingProblem,
    list_concepts,
)
from okf_core.manifest import BundleManifest, _scan_with_hooks, scan_bundle


class SearchConfigError(Exception):
    """Raised for invalid search plugin answers or unavailable search configuration.

    Covers a bundle without ``okf_cache_dir``, a SQLite build without FTS5,
    a cache file that cannot be opened, and a cache file whose schema
    version an ordinary command must not use (one that needs
    ``okf migrate-db``, or one newer than this okf-core).
    """


@dataclass(frozen=True)
class SearchResult:
    """One ranked search candidate with an absolute concept path."""

    concept_id: str
    path: Path
    title: str | None
    description: str | None
    score: float
    snippets: tuple[str, ...] = ()


@dataclass(frozen=True)
class BundleSearchResults:
    """Search results and non-fatal refresh/listing problems for a bundle."""

    bundle_name: str
    query: str
    results: tuple[SearchResult, ...] = ()
    problems: tuple[ListingProblem, ...] = ()


def search_concepts(
    bundle: BundleConfig,
    query: str,
    *,
    limit: int = 10,
    refresh: bool = True,
    manifest: BundleManifest | None = None,
) -> BundleSearchResults:
    """Search a bundle with plugins or the built-in SQLite FTS5 query.

    Refreshed searches with query terms and a positive limit offer the listing
    to okf_fetch_search_results. The first non-None sequence replaces FTS5,
    retaining listing problems. Invalid answers raise SearchConfigError.
    Cached-only searches always use FTS5.

    The cache is opened through :func:`okf_core.cache_db.open_cache`: a missing
    file is created at the current schema version, while a file that needs
    ``okf migrate-db`` (or is newer than this okf-core supports) raises
    :class:`SearchConfigError` before anything is scanned. With
    ``refresh=True`` the lexical path rebuilds the FTS index inside one
    write transaction; with ``refresh=False`` the existing ``concept_fts``
    rows are queried as-is and that persistent index is not created or
    rebuilt -- an index that was never built yields zero results rather than
    being created.
    """

    if limit < 0:
        raise ValueError("limit must be greater than or equal to 0")
    db = _open_search_cache(bundle, "search")
    fts_query = _build_fts_query(query)

    listing = None
    pm = None
    if refresh:
        root = bundle.bundle_root.resolve()
        if manifest is not None or root.is_dir():
            pm = get_hook_manager(bundle)
            if manifest is None:
                manifest = _scan_with_hooks(bundle, root, pm)
        listing = list_concepts(bundle, manifest=manifest, with_content=True)

    @cache
    def lexical() -> tuple[SearchResult, ...]:
        return _lexical_results(db, bundle, listing, fts_query, limit)

    hits = None
    if pm is not None and listing is not None and limit and fts_query:
        answer = pm.hook.okf_fetch_search_results(
            bundle=bundle, query=query, limit=limit, listing=listing, lexical=lexical
        )
        if answer is not None:
            hits = _checked_hits(answer, listing, root, limit)
    return BundleSearchResults(
        bundle.name,
        query,
        lexical() if hits is None else hits,
        listing.problems if listing is not None else (),
    )


def _checked_hits(
    answer: object, listing: BundleListing, root: Path, limit: int
) -> tuple[SearchResult, ...]:
    if not isinstance(answer, Sequence) or isinstance(answer, (str, bytes, bytearray)):
        raise SearchConfigError(
            "okf_fetch_search_results must return a sequence of SearchResult"
        )
    paths = {item.concept_id: item.path for item in listing.concepts}
    hits = []
    for hit in answer:
        if not _valid_hit(hit, paths, root):
            raise SearchConfigError(
                "okf_fetch_search_results returned an invalid result or unlisted concept path"
            )
        hits.append(hit)
        if len(hits) == limit:
            break
    return tuple(hits)


def _valid_hit(hit: SearchResult, paths: Mapping[str, Path], root: Path) -> bool:
    return (
        isinstance(hit, SearchResult)
        and isinstance(hit.concept_id, str)
        and isinstance(hit.path, Path)
        and paths.get(hit.concept_id) == hit.path
        and _listed_file(hit.path, root)
        and isinstance(hit.title, (str, type(None)))
        and isinstance(hit.description, (str, type(None)))
        and type(hit.score) in (int, float)
        and -sys.float_info.max <= hit.score <= sys.float_info.max
        and isinstance(hit.snippets, tuple)
        and all(isinstance(s, str) for s in hit.snippets)
    )


def _listed_file(path: Path, root: Path) -> bool:
    """A supplied manifest may predate a deletion or symlink substitution."""
    try:
        return path.resolve(strict=True).is_relative_to(root) and path.is_file()
    except (OSError, RuntimeError):
        return False


def _lexical_results(
    db: CacheDatabase,
    bundle: BundleConfig,
    listing: BundleListing | None,
    fts_query: str | None,
    limit: int,
) -> tuple[SearchResult, ...]:
    with contextlib.closing(db.connect()) as conn:
        indexed = _prepare_search_index(conn, bundle, listing)
        if not indexed or limit == 0 or fts_query is None:
            return ()

        rows = conn.execute(
            """
            SELECT
                concept_id,
                path,
                title,
                description,
                bm25(concept_fts) AS rank,
                snippet(concept_fts, -1, '[', ']', '...', 16) AS snippet
            FROM concept_fts
            WHERE concept_fts MATCH ?
            ORDER BY rank, concept_id
            LIMIT ?
            """,
            (fts_query, limit),
        ).fetchall()

    return tuple(_row_to_result(bundle, row) for row in rows)


@dataclass(frozen=True)
class SimilarNeighbour:
    """An unlinked lexical neighbour, with higher scores indicating closer matches."""

    concept_id: str
    path: Path
    score: float


@dataclass(frozen=True)
class SimilarConcept:
    """The nearest unlinked neighbours of one requested concept."""

    concept_id: str
    path: Path
    neighbours: tuple[SimilarNeighbour, ...]


@dataclass(frozen=True)
class SimilarConceptsResult:
    """Similarity results and non-fatal listing, graph, or unknown-ID problems."""

    results: tuple[SimilarConcept, ...]
    problems: tuple[ListingProblem | GraphProblem, ...]


def find_similar_concepts(
    bundle: BundleConfig, concept_ids: Sequence[str]
) -> SimilarConceptsResult:
    """Find up to three lexical neighbours per valid ID, excluding links either way.

    Refreshes the shared FTS5 cache without modifying concept documents. Requires
    bundle-level ``okf_cache_dir`` and raises ``SearchConfigError`` if unavailable.
    Unknown IDs are reported in ``problems`` rather than raised.
    """
    db = _open_search_cache(bundle, "search")
    manifest = scan_bundle(bundle)
    listing = list_concepts(bundle, manifest=manifest, with_content=True)
    graph = build_bundle_graph(bundle, manifest)
    linked = {(link.source_concept_id, link.target_concept_id) for link in graph.links}
    concepts = {concept.concept_id: concept for concept in listing.concepts}
    problems: list[ListingProblem | GraphProblem] = [*listing.problems, *graph.problems]
    results = []
    with contextlib.closing(db.connect()) as conn:
        _prepare_search_index(conn, bundle, listing)
        for concept_id in concept_ids:
            result, problem = _similar_concept(
                conn, bundle, concept_id, concepts, linked
            )
            if result is not None:
                results.append(result)
            if problem is not None:
                problems.append(problem)
    return SimilarConceptsResult(tuple(results), tuple(problems))


def _similar_concept(
    conn: sqlite3.Connection,
    bundle: BundleConfig,
    concept_id: str,
    concepts: Mapping[str, ConceptListing],
    linked: set[tuple[str, str | None]],
) -> tuple[SimilarConcept | None, ListingProblem | None]:
    concept = concepts.get(concept_id)
    if concept is None:
        return None, ListingProblem(
            path=bundle.bundle_root,
            kind="unknown-concept",
            message=f"Unknown concept ID: {concept_id}",
            concept_id=concept_id,
        )
    neighbours = _similar_neighbours(conn, bundle, concept, linked)
    return SimilarConcept(concept_id, concept.path, neighbours), None


def _similar_neighbours(
    conn: sqlite3.Connection,
    bundle: BundleConfig,
    concept: ConceptListing,
    linked: set[tuple[str, str | None]],
) -> tuple[SimilarNeighbour, ...]:
    text = "\n".join(
        (concept.title or "", concept.description or "", concept.content or "")
    )
    terms = sorted(set(re.findall(r"\w+", text, re.UNICODE)))
    if not terms:
        return ()
    query = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
    rows = conn.execute(
        """
        SELECT concept_id, path,
               bm25(concept_fts, 0, 0, 10.0, 5.0, 0, 1.0) AS rank
        FROM concept_fts
        WHERE concept_fts MATCH ? AND concept_id != ?
        ORDER BY rank, path
        """,
        (f"{{title description body}} : ({query})", concept.concept_id),
    )
    neighbours = []
    for row in rows:
        other_id, path, rank = row
        if (concept.concept_id, other_id) in linked or (
            other_id,
            concept.concept_id,
        ) in linked:
            continue
        neighbours.append(
            SimilarNeighbour(other_id, bundle.bundle_root / path, -float(rank))
        )
        if len(neighbours) == 3:
            break
    return tuple(neighbours)


def _open_search_cache(bundle: BundleConfig, feature: str) -> CacheDatabase:
    """Open the bundle's cache for FTS use, mapping every refusal to SearchConfigError."""
    if bundle.okf_cache_dir is None:
        raise SearchConfigError(
            "okf_cache_dir is not configured; enable bundle-level caching to use "
            f"{feature}"
        )
    try:
        return open_cache(bundle)
    except CacheSchemaError as exc:
        raise SearchConfigError(str(exc)) from exc
    except (sqlite3.Error, OSError) as exc:
        raise SearchConfigError(f"cache database could not be opened: {exc}") from exc


def _prepare_search_index(
    conn: sqlite3.Connection,
    bundle: BundleConfig,
    listing: BundleListing | None,
) -> bool:
    if listing is None:
        return _has_search_index(conn)
    with _write_transaction(conn):
        _ensure_search_schema(conn)
        _refresh_search_index(conn, bundle, listing)
    return True


def _has_search_index(conn: sqlite3.Connection) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'concept_fts';"
        ).fetchone()
        if row is None:
            return False
        conn.execute("SELECT 1 FROM concept_fts LIMIT 0;")
    except sqlite3.Error as exc:
        _translate_search_probe_error(exc)
    return True


def _translate_search_probe_error(exc: sqlite3.Error) -> None:
    if (
        isinstance(exc, sqlite3.OperationalError)
        and "no such module: fts5" in str(exc).lower()
    ):
        _translate_fts5_error(exc)
    raise SearchConfigError(f"search index could not be read: {exc}") from exc


def _translate_fts5_error(exc: sqlite3.OperationalError) -> None:
    if "no such module: fts5" not in str(exc).lower():
        raise exc
    raise SearchConfigError(
        "SQLite FTS5 is not available; install or use a Python SQLite build with FTS5 support"
    ) from exc


def _ensure_search_schema(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS concept_fts USING fts5(
                concept_id UNINDEXED,
                path UNINDEXED,
                title,
                description,
                fields,
                body,
                tokenize = 'unicode61'
            );
            """)
    except sqlite3.OperationalError as exc:
        _translate_fts5_error(exc)


def _refresh_search_index(
    conn: sqlite3.Connection,
    bundle: BundleConfig,
    listing: BundleListing,
) -> None:
    active_ids = {concept.concept_id for concept in listing.concepts}
    cached_ids = {row[0] for row in conn.execute("SELECT concept_id FROM concept_fts")}
    obsolete_ids = cached_ids - active_ids
    if obsolete_ids:
        conn.executemany(
            "DELETE FROM concept_fts WHERE concept_id = ?",
            [(concept_id,) for concept_id in sorted(obsolete_ids)],
        )

    for concept in listing.concepts:
        rel_path = concept.path.relative_to(bundle.bundle_root).as_posix()
        conn.execute(
            "DELETE FROM concept_fts WHERE concept_id = ?",
            (concept.concept_id,),
        )
        conn.execute(
            """
            INSERT INTO concept_fts (
                concept_id, path, title, description, fields, body
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                concept.concept_id,
                rel_path,
                concept.title or "",
                concept.description or "",
                _fields_text(concept.fields),
                concept.content or "",
            ),
        )


def _fields_text(fields: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for key in sorted(fields):
        parts.append(str(key))
        parts.extend(_flatten_field_value(fields[key]))
    return "\n".join(parts)


def _flatten_field_value(value: Any) -> list[str]:
    if isinstance(value, Mapping):
        parts: list[str] = []
        for key in sorted(value):
            parts.append(str(key))
            parts.extend(_flatten_field_value(value[key]))
        return parts
    if isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            parts.extend(_flatten_field_value(item))
        return parts
    if isinstance(value, (set, frozenset)):
        parts = []
        for item in sorted(value, key=str):
            parts.extend(_flatten_field_value(item))
        return parts
    if value is None:
        return []
    return [str(value)]


def _build_fts_query(query: str) -> str | None:
    terms = re.findall(r"\w+", query, flags=re.UNICODE)
    if not terms:
        return None
    return " AND ".join(f'"{term.replace(chr(34), chr(34) * 2)}"' for term in terms)


def _row_to_result(bundle: BundleConfig, row: tuple[Any, ...]) -> SearchResult:
    concept_id, rel_path, title, description, score, snippet = row
    return SearchResult(
        concept_id=concept_id,
        path=bundle.bundle_root / rel_path,
        title=title or None,
        description=description or None,
        score=float(score),
        snippets=(snippet,) if snippet else (),
    )
