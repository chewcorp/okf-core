"""Tests for the lightweight SQLite caching system."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from okf_core.cache import SqliteCachePlugin
from okf_core.cache_db import open_cache
from okf_core.config import BundleConfig
from okf_core.graph import build_bundle_graph
from okf_core.manifest import BundleManifest, scan_bundle


def test_no_cache_created_when_disabled(tmp_path: Path) -> None:
    # Set up a bundle with okf_cache_dir = None
    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\ntitle: Alpha\n")

    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=None,
    )

    manifest = scan_bundle(bundle)
    assert len(manifest.concepts) == 1

    # Verify no cache database file or directory was created
    cache_dir = root / ".okf-cache"
    assert not cache_dir.exists()


def test_cache_created_and_populated_when_enabled(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\ntitle: Alpha\n")

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    # 1. First scan: database is created and populated
    manifest = scan_bundle(bundle)
    assert len(manifest.concepts) == 1

    db_path = cache_dir / "okf-cache.db"
    assert db_path.is_file()

    # Query database directly to verify contents
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT concept_id, path, sha256, size FROM concepts")
        rows = cursor.fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "a"
        assert rows[0][1] == "a.md"

    # 2. Build graph: link records are populated
    graph = build_bundle_graph(bundle, manifest=manifest)
    assert len(graph.concepts) == 1

    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT source_concept_id, target_concept_id, text FROM links")
        # No links in a.md yet
        assert len(cursor.fetchall()) == 0


def test_cache_initialization_does_not_create_search_schema(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\ntitle: Alpha\n")

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    scan_bundle(bundle)

    with sqlite3.connect(cache_dir / "okf-cache.db") as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT count(*) FROM sqlite_master WHERE name = 'concept_fts'")
        assert cursor.fetchone()[0] == 0


def test_cache_hits_skip_file_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\ntitle: Alpha\n")

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    # First scan to populate the cache
    scan_bundle(bundle)

    # Mock read_bytes on Path to verify it is NOT called during second scan
    read_called = False

    def mock_read_bytes(_self: Path) -> bytes:
        nonlocal read_called
        read_called = True
        return b""

    monkeypatch.setattr(Path, "read_bytes", mock_read_bytes)

    # Second scan should hit the cache and skip read_bytes entirely
    manifest = scan_bundle(bundle)
    assert len(manifest.concepts) == 1
    assert manifest.concepts[0].concept_id == "a"
    assert not read_called


def test_cache_invalidation_on_file_modification(tmp_path: Path) -> None:
    import os

    root = tmp_path / "docs"
    a_path = root / "a.md"
    content1 = "type: concept\ntitle: Alpha\n"
    _write_concept(a_path, content1)

    # Get initial stat and explicit ns time to use
    stat1 = a_path.stat()
    mtime1 = stat1.st_mtime_ns

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    # First scan
    scan_bundle(bundle)

    # Modify content without changing size (Alpha -> A_pha)
    content2 = "type: concept\ntitle: A_pha\n"
    assert len(content1) == len(content2)
    _write_concept(a_path, content2)

    # Explicitly advance mtime by 1 second (1,000,000,000 ns)
    new_mtime_ns = mtime1 + 1000000000
    os.utime(a_path, ns=(new_mtime_ns, new_mtime_ns))

    # Second scan: should detect change and update the cache
    manifest = scan_bundle(bundle)
    assert len(manifest.concepts) == 1
    assert manifest.concepts[0].frontmatter["title"] == "A_pha"

    # Query DB to check updated frontmatter
    db_path = cache_dir / "okf-cache.db"
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT frontmatter FROM concepts WHERE concept_id = 'a'")
        fm_json = cursor.fetchone()[0]
        assert "A_pha" in fm_json


def test_cache_pruning_on_file_deletion(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    a_path = root / "a.md"
    b_path = root / "b.md"
    _write_concept(a_path, "type: concept\ntitle: Alpha\n")
    _write_concept(b_path, "type: concept\ntitle: Beta\n")

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    # Populate cache with both concepts
    scan_bundle(bundle)

    # Delete b.md
    b_path.unlink()

    # Scan again
    manifest = scan_bundle(bundle)
    assert len(manifest.concepts) == 1
    assert manifest.concepts[0].concept_id == "a"

    # Verify b is deleted from SQLite
    db_path = cache_dir / "okf-cache.db"
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT count(*) FROM concepts WHERE concept_id = 'b'")
        assert cursor.fetchone()[0] == 0


def test_links_caching_and_inbound_outbound(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\n", body="See [B](b.md).\n")
    _write_concept(root / "b.md", "type: concept\n")

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    # First run: Scan and build graph (populates cache)
    manifest = scan_bundle(bundle)
    graph = build_bundle_graph(bundle, manifest=manifest)
    assert len(graph.links) == 1
    assert graph.links[0].source_concept_id == "a"
    assert graph.links[0].target_concept_id == "b"

    # Query DB to verify link is saved
    db_path = cache_dir / "okf-cache.db"
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT source_concept_id, target_concept_id, text FROM links")
        row = cursor.fetchone()
        assert row[0] == "a"
        assert row[1] == "b"
        assert row[2] == "B"

    # Second run: Build graph again (should hit link cache and avoid markdown link extraction)
    # We test this by using manifest from previous run (cached concepts)
    # We build graph and verify links are correctly restored
    graph2 = build_bundle_graph(bundle, manifest=manifest)
    assert len(graph2.links) == 1
    assert graph2.links[0].source_concept_id == "a"
    assert graph2.links[0].target_concept_id == "b"
    assert graph2.links[0].text == "B"


@pytest.mark.parametrize(("suffix", "title"), [(' "Title"', "Title"), ("", None)])
def test_cached_link_preserves_title(
    tmp_path: Path, suffix: str, title: str | None
) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\n", body=f"[t](other.md{suffix})\n")
    _write_concept(root / "other.md", "type: concept\n")
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=tmp_path / "custom-cache",
    )
    manifest = scan_bundle(bundle)
    entry = next(entry for entry in manifest.concepts if entry.concept_id == "a")
    plugin = SqliteCachePlugin(bundle, open_cache(bundle))

    assert plugin.okf_fetch_resolve_links(entry, bundle) is None
    cold = build_bundle_graph(bundle, manifest=manifest)
    warm = plugin.okf_fetch_resolve_links(entry, bundle)

    assert cold.links[0].title == title
    assert warm == list(cold.links)


def test_cached_link_target_path_is_percent_decoded(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\n", body="See [old](old%20file.md).\n")
    _write_concept(root / "old file.md", "type: concept\n")

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    manifest = scan_bundle(bundle)
    graph = build_bundle_graph(bundle, manifest=manifest)
    assert graph.links[0].target_path == root / "old file.md"

    # Second run hits the link cache (okf_fetch_resolve_links), which
    # reconstructs target_path from the stored raw href -- must decode it
    # the same way the fresh scan above did, or a later rebase (e.g. by
    # okf move) would compute paths relative to the wrong (still-encoded)
    # location.
    graph2 = build_bundle_graph(bundle, manifest=manifest)
    assert graph2.links[0].target_path == root / "old file.md"


def test_cached_link_target_path_does_not_conflate_encoded_slash(
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\n", body="See [x](foo%2Fbar.md).\n")
    _write_concept(root / "foo%2Fbar.md", "type: concept\n")
    _write_concept(root / "foo" / "bar.md", "type: concept\n")

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    manifest = scan_bundle(bundle)
    graph = build_bundle_graph(bundle, manifest=manifest)
    assert graph.links == ()
    assert graph.broken_links == ()

    # Second run hits the link cache -- must agree with the fresh scan that
    # this href is unresolvable, not silently resolve it via a decoded "/"
    # to the nested "foo/bar.md" file.
    graph2 = build_bundle_graph(bundle, manifest=manifest)
    assert graph2.links == ()
    assert graph2.broken_links == ()


def test_pagerank_calculation_and_storage(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    # Create a small graph: A -> B -> C, and C -> A
    _write_concept(root / "a.md", "type: concept\n", body="[B](b.md)\n")
    _write_concept(root / "b.md", "type: concept\n", body="[C](c.md)\n")
    _write_concept(root / "c.md", "type: concept\n", body="[A](a.md)\n")

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    manifest = scan_bundle(bundle)
    build_bundle_graph(bundle, manifest=manifest)

    # Verify PageRank values are computed and stored in the DB
    db_path = cache_dir / "okf-cache.db"
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT concept_id, pagerank FROM concepts ORDER BY concept_id")
        rows = cursor.fetchall()
        assert len(rows) == 3
        # Since it is a symmetric ring (A -> B -> C -> A), all PageRank values should be equal
        # and non-zero (specifically around 0.333333)
        assert rows[0][0] == "a"
        assert rows[1][0] == "b"
        assert rows[2][0] == "c"

        pr_a, pr_b, pr_c = rows[0][1], rows[1][1], rows[2][1]
        assert pr_a > 0.3
        assert abs(pr_a - pr_b) < 1e-5
        assert abs(pr_b - pr_c) < 1e-5


def test_pagerank_calculation_with_orphans(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    # A -> B, and C is orphan
    _write_concept(root / "a.md", "type: concept\n", body="[B](b.md)\n")
    _write_concept(root / "b.md", "type: concept\n")
    _write_concept(root / "c.md", "type: concept\n")

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    manifest = scan_bundle(bundle)
    build_bundle_graph(bundle, manifest=manifest)

    db_path = cache_dir / "okf-cache.db"
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT concept_id, pagerank FROM concepts ORDER BY concept_id")
        rows = cursor.fetchall()
        assert len(rows) == 3
        # Every concept should have a PageRank score, and all should be > 0.
        for concept_id, pr in rows:
            assert pr > 0.0


def test_cache_invalidation_on_metadata_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    root = tmp_path / "docs"
    a_path = root / "a.md"
    _write_concept(a_path, "type: concept\ntitle: Alpha\n")

    # Ensure permissions are standard 0o644
    os.chmod(a_path, 0o644)
    stat1 = a_path.stat()
    ctime1 = stat1.st_ctime_ns
    mtime1 = stat1.st_mtime_ns
    size1 = stat1.st_size

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    # First scan: populates cache
    scan_bundle(bundle)

    # Modify ctime by changing permissions to 0o755 (leaving size and mtime unchanged)
    os.chmod(a_path, 0o755)
    stat2 = a_path.stat()
    ctime2 = stat2.st_ctime_ns
    mtime2 = stat2.st_mtime_ns
    size2 = stat2.st_size

    # Verify that mtime and size did not change, but ctime did!
    if ctime2 == ctime1:
        pytest.skip("Filesystem does not support distinct ctime updates on chmod()")

    assert mtime2 == mtime1
    assert size2 == size1

    # Mock read_bytes to verify it IS called (since cache misses on ctime mismatch)
    read_called = False
    original_read_bytes = Path.read_bytes

    def mock_read_bytes(self: Path) -> bytes:
        nonlocal read_called
        read_called = True
        return original_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", mock_read_bytes)

    # Second scan: should detect change and hit the disk
    scan_bundle(bundle)
    assert read_called


def test_transaction_rollback_on_scan_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\ntitle: Alpha\n")

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    # Mock _scan_concept_path to raise an error mid-scan
    from okf_core import manifest

    def mock_scan_concept_path(*args, **kwargs):
        raise ValueError("Simulated scan failure")

    monkeypatch.setattr(manifest, "_scan_concept_path", mock_scan_concept_path)

    # Run scan_bundle, which should fail
    with pytest.raises(ValueError, match="Simulated scan failure"):
        scan_bundle(bundle)

    # Verify that the DB file exists, but it has no entries (rolled back)
    db_path = cache_dir / "okf-cache.db"
    assert db_path.is_file()
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT count(*) FROM concepts")
        assert cursor.fetchone()[0] == 0


def test_graph_building_with_precomputed_manifest_without_cached_concepts(
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    # Write a concept that links to another
    _write_concept(root / "a.md", "type: concept\n", body="[B](b.md)\n")
    _write_concept(root / "b.md", "type: concept\n")

    # 1. Run scan_bundle WITHOUT caching enabled
    no_cache_bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=None,
    )
    manifest = scan_bundle(no_cache_bundle)
    assert len(manifest.concepts) == 2

    # 2. Run build_bundle_graph WITH caching enabled, passing the precomputed manifest.
    # The concepts are not in the SQLite database, but this should not raise IntegrityError.
    cache_dir = tmp_path / "custom-cache"
    cache_bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    from okf_core.graph import build_bundle_graph

    graph = build_bundle_graph(cache_bundle, manifest=manifest)
    assert len(graph.links) == 1
    assert graph.links[0].source_concept_id == "a"
    assert graph.links[0].target_concept_id == "b"

    # Verify that nothing was actually written to the links table
    db_path = cache_dir / "okf-cache.db"
    assert db_path.is_file()
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT count(*) FROM links")
        assert cursor.fetchone()[0] == 0


def _write_concept(path: Path, frontmatter: str, *, body: str = "Body\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{frontmatter}---\n{body}", encoding="utf-8")


def test_hooks_execution_order_and_symmetry(tmp_path: Path) -> None:
    from collections.abc import Sequence
    from typing import Any

    from okf_core.graph import ConceptLink, GraphProblem
    from okf_core.manifest import ConceptManifestEntry, ManifestProblem

    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\ntitle: Alpha\n", body="[B](b.md)\n")
    _write_concept(root / "b.md", "type: concept\ntitle: Beta\n")

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    calls: list[tuple[Any, ...]] = []

    class TrackingPlugin:
        from okf_core.hooks import hookimpl

        @hookimpl
        def okf_enter_scan_concept(self, path: Path) -> None:
            calls.append(("enter_scan", path.name))

        @hookimpl
        def okf_fetch_scan_concept(self, path: Path) -> None:
            calls.append(("fetch_scan", path.name))

        @hookimpl
        def okf_exit_scan_concept(
            self,
            entry: ConceptManifestEntry | None,
            problem: ManifestProblem | None,
            path: Path,
        ) -> None:
            calls.append(
                ("exit_scan", path.name, entry is not None, problem is not None)
            )

        @hookimpl
        def okf_enter_resolve_links(self, entry: ConceptManifestEntry) -> None:
            calls.append(("enter_resolve", entry.concept_id))

        @hookimpl
        def okf_fetch_resolve_links(self, entry: ConceptManifestEntry) -> None:
            calls.append(("fetch_resolve", entry.concept_id))

        @hookimpl
        def okf_exit_resolve_links(
            self,
            entry: ConceptManifestEntry,
            links: Sequence[ConceptLink] | None,
            problem: GraphProblem | None,
        ) -> None:
            calls.append(
                (
                    "exit_resolve",
                    entry.concept_id,
                    links is not None,
                    problem is not None,
                )
            )

    from okf_core import hooks

    original_get_hook_manager = hooks.get_hook_manager

    def mock_get_hook_manager(b: BundleConfig):
        pm = original_get_hook_manager(b)
        pm.register(TrackingPlugin())
        return pm

    from unittest.mock import patch

    with patch("okf_core.hooks.get_hook_manager", mock_get_hook_manager):
        # 1. First run: cache is empty
        manifest = scan_bundle(bundle)
        graph = build_bundle_graph(bundle, manifest=manifest)
        assert len(graph.links) == 1

        # Verify calls for a.md
        assert calls.count(("enter_scan", "a.md")) == 1
        assert calls.count(("fetch_scan", "a.md")) == 1
        assert ("exit_scan", "a.md", True, False) in calls

        # Verify calls for b.md
        assert calls.count(("enter_scan", "b.md")) == 1
        assert calls.count(("fetch_scan", "b.md")) == 1
        assert ("exit_scan", "b.md", True, False) in calls

        # Verify resolve calls for a
        assert calls.count(("enter_resolve", "a")) == 1
        assert calls.count(("fetch_resolve", "a")) == 1
        assert ("exit_resolve", "a", True, False) in calls

        calls.clear()

        # 2. Second run: cache is populated
        manifest2 = scan_bundle(bundle)
        graph2 = build_bundle_graph(bundle, manifest=manifest2)
        assert len(graph2.links) == 1

        # Verify calls for a.md still fire symmetrically on cache hit
        assert calls.count(("enter_scan", "a.md")) == 1
        assert calls.count(("fetch_scan", "a.md")) == 1
        assert ("exit_scan", "a.md", True, False) in calls

        # Verify resolve calls for a still fire symmetrically on cache hit
        assert calls.count(("enter_resolve", "a")) == 1
        assert calls.count(("fetch_resolve", "a")) == 1
        assert ("exit_resolve", "a", True, False) in calls

        # 3. Third run: failure path testing
        # Add a malformed concept file that causes parse-error during scanning
        _write_concept(
            root / "malformed.md", "type: concept\nmalformed_yaml:\n  - [abc\n"
        )
        calls.clear()

        _manifest3 = scan_bundle(bundle)
        # Verify that exit scan was called for malformed.md and it received the problem (entry=None, problem=True)
        assert calls.count(("enter_scan", "malformed.md")) == 1
        assert calls.count(("fetch_scan", "malformed.md")) == 1
        assert ("exit_scan", "malformed.md", False, True) in calls

        # 4. Fourth run: link resolution failure.
        # We write c.md, scan it with a bundle config that has caching DISABLED.
        _write_concept(root / "c.md", "type: concept\n")
        no_cache_bundle = BundleConfig(
            name="docs",
            bundle_root=root,
            include=("**/*.md",),
            exclude=(),
            reserved_filenames=("index.md", "log.md"),
            concept_path_strategy="relative-path",
            okf_cache_dir=None,
        )
        manifest_no_cache = scan_bundle(no_cache_bundle)

        # Clear the in-memory content cache of the entry for c to force a disk read
        c_entry = next(e for e in manifest_no_cache.concepts if e.concept_id == "c")
        object.__setattr__(c_entry, "_content_cache", None)

        # Now delete c.md so that reading it raises OSError
        (root / "c.md").unlink()
        calls.clear()

        # Build graph with caching ENABLED
        _graph3 = build_bundle_graph(bundle, manifest=manifest_no_cache)
        # We expect exit_resolve to be called for c with links=None, problem=True
        assert ("exit_resolve", "c", False, True) in calls


def test_cache_stores_and_retrieves_stable_id(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\ntitle: Alpha\nid: uuid-123\n")

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
        stable_id_field="id",
    )

    # First scan: database is created, parsed and stable_id is populated
    manifest = scan_bundle(bundle)
    assert len(manifest.concepts) == 1
    assert manifest.concepts[0].stable_id == "uuid-123"

    db_path = cache_dir / "okf-cache.db"
    assert db_path.is_file()

    # Query database directly to verify stable_id is in database
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT concept_id, stable_id FROM concepts")
        rows = cursor.fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "a"
        assert rows[0][1] == "uuid-123"

    # Second scan: should fetch from cache and retain stable_id
    manifest2 = scan_bundle(bundle)
    assert len(manifest2.concepts) == 1
    assert manifest2.concepts[0].stable_id == "uuid-123"


def test_cache_concurrency(tmp_path: Path) -> None:
    import threading

    root = tmp_path / "docs"
    # Create multiple concepts
    for i in range(10):
        _write_concept(
            root / f"c_{i}.md",
            "type: concept\ntitle: Concept\n",
            body=f"Reference to [c_{i}](c_{i}.md)\n",
        )

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    # Pre-initialize the database cache
    scan_bundle(bundle)

    errors: list[Exception] = []
    errors_lock = threading.Lock()
    num_threads = 15
    barrier = threading.Barrier(num_threads)

    def run_concurrently() -> None:
        barrier.wait()
        try:
            m = scan_bundle(bundle)
            build_bundle_graph(bundle, manifest=m)
        except Exception as e:  # noqa: BLE001 - collect thread failures
            with errors_lock:
                errors.append(e)

    threads = [threading.Thread(target=run_concurrently) for _ in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Ensure no threads raised sqlite3.OperationalError: database is locked
    assert not errors, f"Concurrency test failed with errors: {errors}"


def test_cached_links_follow_a_later_okf_version_change(tmp_path: Path) -> None:
    """A warm cache must not keep a concept id resolved under an older version.

    The stored href is replayed with the bundle's current declared version.
    After an unversioned bundle becomes 0.3, a bare path that only existed
    via the bundle-root fallback is no longer that concept.
    """

    root = tmp_path / "docs"
    _write_concept(
        root / "topics" / "note.md",
        "type: concept\ntitle: Note\n",
        body="See [other](other.md).\n",
    )
    _write_concept(root / "other.md", "type: concept\ntitle: Other\n")
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=tmp_path / "cache",
    )

    manifest = scan_bundle(bundle)
    warmed = build_bundle_graph(bundle, manifest=manifest)
    assert [link.target_concept_id for link in warmed.links] == ["other"]

    (root / "index.md").write_text(
        "---\nokf_version: '0.3'\n---\n# Index\n", encoding="utf-8"
    )
    again = build_bundle_graph(bundle, manifest=scan_bundle(bundle))

    assert [link.target_concept_id for link in again.links] == []
    assert again.broken_links[0].target_path == (root / "topics" / "other.md").resolve()


def test_cached_links_keep_hrefs_that_fell_through_to_a_reserved_file(
    tmp_path: Path,
) -> None:
    """An href dropped as reserved under 0.2 must still replay after 0.3.

    The bundle-root fallback can follow a symlink onto ``log.md``. That
    resolution is not an edge, but the href has to stay in the cache: under
    0.3 the same reference is a missing file next to the concept, and a cold
    graph reports it.
    """

    root = tmp_path / "docs"
    _write_concept(
        root / "topics" / "note.md",
        "type: concept\ntitle: Note\n",
        body="See [alias](alias.md).\n",
    )
    (root / "log.md").write_text("# Log\n\n## 2026-06-20\n\n- note\n", encoding="utf-8")
    (root / "alias.md").symlink_to(root / "log.md")
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=tmp_path / "cache",
    )

    warmed = build_bundle_graph(bundle, manifest=scan_bundle(bundle))
    assert warmed.links == ()
    assert warmed.broken_links == ()

    (root / "index.md").write_text(
        "---\nokf_version: '0.3'\n---\n# Index\n", encoding="utf-8"
    )
    again = build_bundle_graph(bundle, manifest=scan_bundle(bundle))
    cold = build_bundle_graph(
        BundleConfig(
            name="docs",
            bundle_root=root,
            include=("**/*.md",),
            exclude=(),
            reserved_filenames=("index.md", "log.md"),
            concept_path_strategy="relative-path",
            okf_cache_dir=tmp_path / "cache-cold",
        ),
        manifest=scan_bundle(bundle),
    )

    assert [link.target for link in again.broken_links] == ["alias.md"]
    assert [link.target for link in cold.broken_links] == ["alias.md"]
    assert again.broken_links[0].target_path == cold.broken_links[0].target_path


def test_cached_replay_skips_a_target_that_is_still_reserved(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(
        root / "topics" / "note.md",
        "type: concept\ntitle: Note\n",
        body="See [alias](alias.md).\n",
    )
    (root / "log.md").write_text("# Log\n\n## 2026-06-20\n\n- note\n", encoding="utf-8")
    (root / "alias.md").symlink_to(root / "log.md")
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=tmp_path / "cache",
    )

    build_bundle_graph(bundle, manifest=scan_bundle(bundle))
    again = build_bundle_graph(bundle, manifest=scan_bundle(bundle))

    assert again.links == ()
    assert again.broken_links == ()


def test_reserved_link_reaches_the_hook_on_a_warm_build(tmp_path: Path) -> None:
    from collections.abc import Sequence
    from unittest.mock import patch

    from okf_core.graph import ConceptLink
    from okf_core.hooks import hookimpl
    from okf_core.manifest import ConceptManifestEntry

    root = tmp_path / "docs"
    _write_concept(
        root / "topics" / "note.md",
        "type: concept\ntitle: Note\n",
        body="See [alias](alias.md).\n",
    )
    (root / "log.md").write_text("# Log\n\n## 2026-06-20\n\n- note\n", encoding="utf-8")
    (root / "alias.md").symlink_to(root / "log.md")
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=tmp_path / "cache",
    )
    seen: list[tuple[str, ...]] = []

    class Tracker:
        @hookimpl
        def okf_exit_resolve_links(
            self,
            entry: ConceptManifestEntry,
            links: Sequence[ConceptLink] | None,
            problem: object,
            bundle: BundleConfig,
        ) -> None:
            del problem, bundle
            if entry.concept_id == "topics/note":
                seen.append(tuple(link.target for link in links or ()))

    from okf_core import hooks

    original = hooks.get_hook_manager

    def with_tracker(candidate: BundleConfig):
        manager = original(candidate)
        manager.register(Tracker())
        return manager

    with patch("okf_core.hooks.get_hook_manager", with_tracker):
        build_bundle_graph(bundle, manifest=scan_bundle(bundle))
        build_bundle_graph(bundle, manifest=scan_bundle(bundle))

    assert seen == [("alias.md",), ("alias.md",)]


def test_cached_replay_keeps_a_link_outside_the_bundle(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(
        root / "note.md",
        "type: concept\ntitle: Note\n",
        body="See [out](../outside.md).\n",
    )
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=tmp_path / "cache",
    )

    build_bundle_graph(bundle, manifest=scan_bundle(bundle))
    again = build_bundle_graph(bundle, manifest=scan_bundle(bundle))

    assert [link.target for link in again.broken_links] == ["../outside.md"]
    assert again.broken_links[0].target_concept_id is None


@pytest.mark.parametrize("stable_id_field", [None, "title"])
def test_warm_access_does_not_require_write_lock(
    tmp_path: Path, stable_id_field: str | None
) -> None:
    """A warm scan + graph build must not need the SQLite write lock.

    Regression guard for the locking reports: previously a scan held
    BEGIN IMMEDIATE for its whole duration (and graph builds always rewrote
    PageRank), so any reader that also warmed its cache serialized behind a
    single writer. With writes buffered and PageRank writes elided when
    unchanged, warming a cache is read-only and must proceed even while another
    connection holds a RESERVED write lock.
    """
    import threading

    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\ntitle: Alpha\n", body="[B](b.md)\n")
    _write_concept(root / "b.md", "type: concept\ntitle: Beta\n")

    cache_dir = tmp_path / "custom-cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
        stable_id_field=stable_id_field,
    )

    # Warm the cache so a second pass has nothing to write.
    manifest = scan_bundle(bundle)
    build_bundle_graph(bundle, manifest=manifest)

    # Hold a RESERVED write lock on the database from another connection.
    blocker = sqlite3.connect(cache_dir / "okf-cache.db", isolation_level=None)
    blocker.execute("PRAGMA busy_timeout = 0;")
    blocker.execute("BEGIN IMMEDIATE;")

    result: dict[str, object] = {}

    def warm_pass() -> None:
        try:
            m = scan_bundle(bundle)
            build_bundle_graph(bundle, manifest=m)
            result["ok"] = True
        except Exception as exc:  # noqa: BLE001 - collect failure # pragma: no cover
            result["error"] = exc

    worker = threading.Thread(target=warm_pass)
    worker.start()
    # If the warm pass needed the write lock it would block on the plugin's
    # 30s busy_timeout; a generous-but-bounded join keeps a regression from
    # hanging the suite.
    worker.join(timeout=10)
    still_running = worker.is_alive()

    blocker.execute("COMMIT;")
    blocker.close()
    worker.join()

    assert not still_running, "warm scan/graph blocked on the write lock"
    assert result.get("ok") is True, f"warm pass failed: {result.get('error')}"


def test_end_scan_closes_connection_when_flush_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed flush must still close the phase connection and clear state.

    The flush runs in a short BEGIN IMMEDIATE transaction; if applying a
    buffered write raises, okf_end_scan rolls back and re-raises. The cleanup
    lives in a finally block, so the read connection cannot linger and pin the
    WAL until the next phase or garbage collection.
    """
    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\ntitle: Alpha\n")
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=tmp_path / "cache",
    )

    plugin = SqliteCachePlugin(bundle, open_cache(bundle))
    plugin.okf_start_scan()
    assert plugin._active is True
    assert plugin._conn is not None

    # Buffer a write and make applying it raise inside the flush transaction.
    plugin._concept_ops["a"] = ("insert", ())

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("flush failed")

    monkeypatch.setattr(plugin, "_apply_concept_op", _boom)

    with pytest.raises(RuntimeError, match="flush failed"):
        plugin.okf_end_scan(BundleManifest(bundle_name="docs"))

    assert plugin._conn is None
    assert plugin._active is False
    assert plugin._concept_ops == {}


def test_ordinary_scan_does_not_repair_a_current_cache(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\ntitle: Alpha\n")
    cache_dir = tmp_path / "cache"
    bundle = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )

    # Create and populate the cache (and its indexes), then drop one.
    scan_bundle(bundle)
    db_path = cache_dir / "okf-cache.db"
    conn = sqlite3.connect(db_path)
    conn.execute("DROP INDEX idx_concepts_path;")
    conn.commit()
    conn.close()

    manifest = scan_bundle(bundle)

    assert len(manifest.concepts) == 1
    assert manifest.cache_problems == ()
    conn = sqlite3.connect(db_path)
    indexes = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index';")
    }
    conn.close()
    assert "idx_concepts_path" not in indexes


def test_hooks_fired_outside_a_phase_write_immediately(tmp_path: Path) -> None:
    from okf_core.graph import ConceptLink

    root = tmp_path / "docs"
    _write_concept(root / "a.md", "type: concept\ntitle: Alpha\n")
    _write_concept(root / "b.md", "type: concept\ntitle: Beta\n")
    uncached = BundleConfig(
        name="docs",
        bundle_root=root,
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=None,
    )
    entries = {e.concept_id: e for e in scan_bundle(uncached).concepts}
    cached = uncached.model_copy(update={"okf_cache_dir": tmp_path / "cache"})
    plugin = SqliteCachePlugin(cached, open_cache(cached))
    assert plugin._active is False

    plugin.okf_exit_scan_concept(entries["a"], root / "a.md", root)
    plugin.okf_exit_scan_concept(entries["b"], root / "b.md", root)
    plugin.okf_exit_resolve_links(
        entries["a"],
        [
            ConceptLink(
                source_concept_id="a",
                source_path=root / "a.md",
                text="Beta",
                target="b.md",
                target_path=root / "b.md",
                target_concept_id="b",
            )
        ],
    )

    conn = sqlite3.connect(tmp_path / "cache" / "okf-cache.db")
    concepts = conn.execute(
        "SELECT concept_id, links_resolved FROM concepts ORDER BY concept_id;"
    ).fetchall()
    links = conn.execute(
        "SELECT source_concept_id, target_concept_id FROM links;"
    ).fetchall()
    conn.close()
    assert concepts == [("a", 1), ("b", 0)]
    assert links == [("a", "b")]
