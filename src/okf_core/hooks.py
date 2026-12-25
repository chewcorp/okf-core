"""Hook specifications and plugin manager for OKF operations.

Hook Naming Convention
----------------------
All hooks in this module follow the ``okf_verb_noun`` naming pattern:

* **Whole-phase lifecycle hooks** use ``start`` / ``end`` / ``abort`` as the verb.
  These are called once at the beginning, successful completion, or failure of an
  entire operation (e.g. a full bundle scan or graph build transaction)::

      okf_start_scan   -- transaction opens
      okf_end_scan     -- transaction commits
      okf_abort_scan   -- transaction rolls back on error

      okf_start_graph
      okf_end_graph
      okf_abort_graph

* **Substitution hooks** use ``fetch`` as the verb. These allow a plugin to
  substitute a result (e.g., from a cache) and bypass the core computation.
  They are defined with ``firstresult=True``::

      okf_fetch_search_results     -- substitute ranked bundle search hits
      okf_fetch_scan_concept       -- try to retrieve scanned concept (skip parsing)
      okf_fetch_resolve_links      -- try to retrieve resolved links (skip parsing)
      okf_fetch_moved_concept_path -- try to resolve a dead concept id's new path

* **Per-item observation hooks** use ``enter`` / ``exit`` as the verb. These are
  void hooks called symmetrically for observation, logging, or metrics. They
  always fire regardless of whether the result was fetched or parsed::

      okf_enter_scan_concept     -- before concept processing starts
      okf_exit_scan_concept      -- after concept processing ends

      okf_enter_resolve_links    -- before link resolution starts
      okf_exit_resolve_links     -- after link resolution ends

Plugin authors implementing ``@hookimpl`` methods must use the exact names above.
"""

from __future__ import annotations

import os
import pkgutil
import sqlite3
from collections.abc import Callable, Sequence
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path
from typing import TYPE_CHECKING

import pluggy

from okf_core.cache_db import (
    CacheDatabase,
    CacheProblem,
    CacheSchemaError,
    cache_db_path,
    open_cache,
)
from okf_core.config import BundleConfig, ConfigError

if TYPE_CHECKING:
    from okf_core.cache import StableIdMoveResolver
    from okf_core.graph import BundleGraph, ConceptLink, GraphProblem
    from okf_core.listing import BundleListing
    from okf_core.logs import LogMoveResolver
    from okf_core.manifest import BundleManifest, ConceptManifestEntry, ManifestProblem
    from okf_core.search import SearchResult

hookspec = pluggy.HookspecMarker("okf")
hookimpl = pluggy.HookimplMarker("okf")


class OkfSpec:
    """Hook specifications for OKF operations.

    See the module docstring for the hook naming convention.
    """

    @hookspec(firstresult=True)
    def okf_fetch_search_results(
        self,
        bundle: BundleConfig,
        query: str,
        limit: int,
        listing: BundleListing,
        lexical: Callable[[], tuple[SearchResult, ...]],
    ) -> Sequence[SearchResult] | None:
        """Return ranked hits for a refreshed search, or None to defer.

        An empty sequence wins. Use lexical() during this call for the same
        limited FTS5 query without hook recursion. Match listed IDs and paths.
        """

    @hookspec
    def okf_start_scan(
        self,
        bundle: BundleConfig,
    ) -> None:
        """Invoked at the beginning of a bundle scan, allowing plugins to open transactions/resources."""

    @hookspec
    def okf_enter_scan_concept(
        self,
        path: Path,
        root: Path,
        bundle: BundleConfig,
    ) -> None:
        """Invoked before processing a concept document. Always fires."""

    @hookspec(firstresult=True)
    def okf_fetch_scan_concept(
        self,
        path: Path,
        root: Path,
        bundle: BundleConfig,
    ) -> ConceptManifestEntry | None:
        """Invoked to substitute a scanned concept entry (e.g. from a cache).

        If a registered plugin returns a ``ConceptManifestEntry``, the scanner
        reuses it and skips reading and parsing the file.
        """

    @hookspec
    def okf_exit_scan_concept(
        self,
        entry: ConceptManifestEntry | None,
        problem: ManifestProblem | None,
        path: Path,
        root: Path,
        bundle: BundleConfig,
    ) -> None:
        """Invoked after a concept document is processed (either successfully or with errors).

        Always fires at the end of each concept's scanning attempt. Provides both
        the optional successful entry and/or any optional parsing problem.
        """

    @hookspec
    def okf_enter_resolve_links(
        self,
        entry: ConceptManifestEntry,
        bundle: BundleConfig,
    ) -> None:
        """Invoked before resolving links from a concept document. Always fires."""

    @hookspec(firstresult=True)
    def okf_fetch_resolve_links(
        self,
        entry: ConceptManifestEntry,
        bundle: BundleConfig,
    ) -> Sequence[ConceptLink] | None:
        """Invoked to substitute resolved links (e.g. from a cache).

        If a registered plugin returns a sequence of ``ConceptLink`` records,
        the graph builder reuses them directly and skips parsing the body.
        """

    @hookspec
    def okf_exit_resolve_links(
        self,
        entry: ConceptManifestEntry,
        links: Sequence[ConceptLink] | None,
        problem: GraphProblem | None,
        bundle: BundleConfig,
    ) -> None:
        """Invoked after resolving links from a concept document (either successfully or with errors).

        Always fires at the end of each concept's link resolution attempt.
        """

    @hookspec
    def okf_end_scan(
        self,
        bundle: BundleConfig,
        manifest: BundleManifest,
    ) -> None:
        """Invoked at the end of a bundle scan, allowing cleanup/pruning of obsolete cache entries."""

    @hookspec
    def okf_abort_scan(
        self,
        bundle: BundleConfig,
    ) -> None:
        """Invoked if a bundle scan fails, allowing plugins to abort transactions/cleanup."""

    @hookspec
    def okf_start_graph(
        self,
        bundle: BundleConfig,
    ) -> None:
        """Invoked at the beginning of a graph build operation, allowing plugins to open transactions/resources."""

    @hookspec
    def okf_end_graph(
        self,
        bundle: BundleConfig,
        graph: BundleGraph,
    ) -> None:
        """Invoked at the end of a graph build operation, allowing plugins to commit/close transactions."""

    @hookspec
    def okf_abort_graph(
        self,
        bundle: BundleConfig,
    ) -> None:
        """Invoked if a graph build fails, allowing plugins to abort transactions/cleanup."""

    @hookspec(firstresult=True)
    def okf_fetch_moved_concept_path(
        self,
        dead_concept_id: str,
        bundle: BundleConfig,
    ) -> Path | None:
        """Invoked to ask whether a broken link's former target concept moved.

        With a usable cache and an explicit bundle stable_id_field, the
        stable ID resolver runs first. Repair checks opted-in id_history
        claims from its scan next, before external plugins and log.md. If a
        registered plugin returns a Path, graph repair treats it as the
        concept's new on-disk location and rewrites the broken link's href
        to point there. Returning None (the default when no plugin is
        registered) leaves the link untouched and reported as unresolved.
        """


class OkfPluginManager(pluggy.PluginManager):
    """A ``pluggy.PluginManager`` that also reports why a cache plugin is absent.

    ``cache_problems`` is empty when the bundle has no cache configured or the
    cache plugin registered normally. It carries one
    :class:`~okf_core.cache_db.CacheProblem` per reason the SQLite cache was
    skipped (a stale schema that needs ``okf migrate-db``, a schema newer than
    this okf-core supports, or a file SQLite could not open), so callers that
    tolerate running without the cache can still tell the user it was skipped.
    """

    def __init__(self, project_name: str) -> None:
        super().__init__(project_name)
        self.cache_problems: tuple[CacheProblem, ...] = ()
        self.log_move_resolver: LogMoveResolver | None = None
        self.stable_id_move_resolver: StableIdMoveResolver | None = None


def plugins_enabled() -> bool:
    """Return whether external plugins are enabled for this process."""
    return os.environ.get("OKF_DISABLE_PLUGINS") != "1"


def _installed_target(entry: EntryPoint) -> object:
    # Isolate Pluggy's registration by name so classes can be instantiated
    # and aliases deduplicated before they reach the bundle manager.
    loader = pluggy.PluginManager("okf")
    loader.load_setuptools_entrypoints("okf", name=entry.name)
    return loader.get_plugin(entry.name)


def _load_plugins(pm: OkfPluginManager, configured: tuple[str, ...]) -> None:
    installed: list[object] = []
    for entry in entry_points(group="okf"):
        _load_plugin(pm, entry, installed)
    for name in configured:
        _load_plugin(pm, name, installed)


def _load_plugin(
    pm: OkfPluginManager, entry: EntryPoint | str, installed: list[object]
) -> None:
    name = entry if isinstance(entry, str) else entry.name
    try:
        if isinstance(entry, str):
            target = pkgutil.resolve_name(entry)
        else:
            package = entry.dist.name if entry.dist else entry.value
            name = f"{package} ({entry.name})"
            target = _installed_target(entry)
        if any(target is other for other in installed):
            return
        _register_plugin(pm, target, name)
        if isinstance(entry, EntryPoint):
            installed.append(target)
    except Exception as exc:
        reason = " ".join(str(exc).splitlines())
        raise ConfigError(f"Cannot load plugin {name!r}: {reason}") from exc


def _register_plugin(pm: OkfPluginManager, target: object, name: str) -> None:
    plugin = target() if isinstance(target, type) else target
    pm.register(plugin, name=name)
    pm.check_pending()
    if not pm.get_hookcallers(plugin):
        raise ValueError("no OKF hook implementations")


def get_hook_manager(bundle: BundleConfig) -> OkfPluginManager:
    """Initialize and return a plugin manager for the given bundle config.

    Load installed ``okf`` entry points and trusted modules or zero-argument
    classes in ``bundle.plugins`` once per shared target. Set
    ``OKF_DISABLE_PLUGINS=1`` to skip both sources. A failed load or
    registration raises ``ConfigError``.

    With a usable cache and ``bundle.stable_id_field`` set, register the
    stable ID history resolver ahead of external move resolvers. Repair
    registers the optional id_history resolver once it has a manifest. A
    bundle-root ``log.md`` supplies a last-resort move resolver. Its contents
    are loaded only if earlier resolvers defer.

    If ``bundle.okf_cache_dir`` is configured, the cache file is opened through
    :func:`okf_core.cache_db.open_cache` (creating a missing one at the
    current schema version) and the SQLite cache plugin is registered. A file
    that cannot be used as-is is never written to here: the plugin is left
    unregistered and the reason is attached as ``cache_problems`` on the
    returned manager, so scans and graph builds proceed uncached.
    """
    pm = OkfPluginManager("okf")
    pm.add_hookspecs(OkfSpec)
    if plugins_enabled():
        _load_plugins(pm, bundle.plugins)

    if bundle.okf_cache_dir is not None:
        db, problems = _open_cache_for_hooks(bundle)
        if db is not None:
            from okf_core.cache import SqliteCachePlugin, StableIdMoveResolver

            pm.register(SqliteCachePlugin(bundle, db))
            if bundle.stable_id_field is not None:
                pm.stable_id_move_resolver = StableIdMoveResolver(
                    db, bundle.stable_id_field
                )
                pm.register(pm.stable_id_move_resolver)
        pm.cache_problems = problems

    if (bundle.bundle_root / "log.md").is_file():
        from okf_core.logs import LogMoveResolver

        pm.log_move_resolver = LogMoveResolver()
        pm.register(pm.log_move_resolver)

    return pm


def _open_cache_for_hooks(
    bundle: BundleConfig,
) -> tuple[CacheDatabase | None, tuple[CacheProblem, ...]]:
    try:
        return open_cache(bundle), ()
    except CacheSchemaError as exc:
        return None, (exc.problem,)
    except (sqlite3.Error, OSError) as exc:
        problem = CacheProblem(
            db_path=cache_db_path(bundle),
            kind="cache-unavailable",
            message=f"cache database could not be opened: {exc}",
        )
        return None, (problem,)
