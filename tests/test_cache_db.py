"""Tests for the versioned cache file: classification, init, and migration."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from okf_core import (
    BundleConfig,
    CacheDatabase,
    CacheMigrationError,
    CacheProblem,
    CacheSchemaError,
    CacheSchemaState,
    CacheSchemaStatus,
    SearchConfigError,
    build_bundle_graph,
    build_context_pack,
    cache_db,
    find_unlinked_mentions,
    inspect_cache,
    migrate_cache,
    open_cache,
    plan_cache_migration,
    repair_graph,
    scan_bundle,
    search_concepts,
)
from okf_core.cache import SqliteCachePlugin
from okf_core.cache_db import CURRENT_SCHEMA_VERSION, cache_db_path
from okf_core.hooks import get_hook_manager

MIGRATE_SENTENCE = "cache schema version 0 requires migration to 4; run okf migrate-db"


def _bundle(tmp_path: Path, cache_dir: Path | None) -> BundleConfig:
    return BundleConfig(
        name="docs",
        bundle_root=tmp_path / "docs",
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
        okf_cache_dir=cache_dir,
    )


def _write_concept(
    path: Path, title: str, body: str = "Body\n", *, uid: str | None = None
) -> None:
    extra = f"uid: {uid}\n" if uid is not None else ""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\ntype: concept\ntitle: {title}\n{extra}---\n{body}", encoding="utf-8"
    )


def _db_path(bundle: BundleConfig) -> Path:
    path = cache_db_path(bundle)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _write_empty_file(bundle: BundleConfig) -> Path:
    path = _db_path(bundle)
    path.touch()
    return path


def _write_unrelated_table(bundle: BundleConfig) -> Path:
    path = _db_path(bundle)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY);")
    return path


def _write_legacy_cache(bundle: BundleConfig) -> Path:
    path = _db_path(bundle)
    with sqlite3.connect(path) as conn:
        conn.execute("""
            CREATE TABLE concepts (
                concept_id TEXT PRIMARY KEY,
                stable_id TEXT,
                path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                mtime_ns INTEGER NOT NULL,
                size INTEGER NOT NULL,
                frontmatter TEXT NOT NULL,
                links_resolved INTEGER DEFAULT 0,
                pagerank REAL DEFAULT 0.0
            );
            """)
        conn.execute("""
            CREATE TABLE links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_concept_id TEXT NOT NULL,
                target_concept_id TEXT,
                text TEXT NOT NULL,
                target TEXT NOT NULL,
                FOREIGN KEY (source_concept_id) REFERENCES concepts(concept_id) ON DELETE CASCADE
            );
            """)
        conn.execute(
            "INSERT INTO concepts (concept_id, path, sha256, mtime_ns, size, frontmatter)"
            " VALUES ('a', 'a.md', 'abc', 1, 2, '{}');"
        )
    return path


def _write_fts_only_cache(bundle: BundleConfig) -> Path:
    path = _db_path(bundle)
    with sqlite3.connect(path) as conn:
        conn.execute("""
            CREATE VIRTUAL TABLE concept_fts USING fts5(
                concept_id UNINDEXED, path UNINDEXED, title, description, fields, body
            );
            """)
    return path


def _write_current_cache(bundle: BundleConfig) -> Path:
    open_cache(bundle)
    return cache_db_path(bundle)


def _write_stamped_version(bundle: BundleConfig, version: int) -> Path:
    path = _db_path(bundle)
    with sqlite3.connect(path) as conn:
        conn.execute(f"PRAGMA user_version = {version};")
    return path


def _write_newer_cache(bundle: BundleConfig) -> Path:
    return _write_stamped_version(bundle, CURRENT_SCHEMA_VERSION + 1)


def _user_version(path: Path) -> int:
    with sqlite3.connect(path) as conn:
        return int(conn.execute("PRAGMA user_version;").fetchone()[0])


def _tables(path: Path) -> set[str]:
    with sqlite3.connect(path) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table';"
            )
        }


def _indexes(path: Path) -> set[str]:
    """Named indexes only; the PRIMARY KEY autoindex is not okf-owned."""
    with sqlite3.connect(path) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index';"
            )
            if not row[0].startswith("sqlite_autoindex_")
        }


def _columns(path: Path, table: str) -> set[str]:
    with sqlite3.connect(path) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table});")}


def _journal_mode(path: Path) -> str:
    with sqlite3.connect(path) as conn:
        return str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()


def _assert_current_shape(path: Path) -> None:
    assert _user_version(path) == CURRENT_SCHEMA_VERSION
    assert {"concepts", "links", "stable_id_paths"} <= _tables(path)
    assert "concept_fts" not in _tables(path)
    assert "ctime_ns" in _columns(path, "concepts")
    assert "title" in _columns(path, "links")
    assert {"idx_links_source", "idx_concepts_path"} <= _indexes(path)


@pytest.mark.parametrize(
    ("writer", "expected_state", "expected_version"),
    [
        (None, CacheSchemaState.ABSENT, None),
        (_write_empty_file, CacheSchemaState.UNINITIALIZED, 0),
        (_write_unrelated_table, CacheSchemaState.UNINITIALIZED, 0),
        (_write_fts_only_cache, CacheSchemaState.OUTDATED, 0),
        (_write_legacy_cache, CacheSchemaState.OUTDATED, 0),
        (_write_current_cache, CacheSchemaState.CURRENT, CURRENT_SCHEMA_VERSION),
        (
            _write_newer_cache,
            CacheSchemaState.UNSUPPORTED_NEWER,
            CURRENT_SCHEMA_VERSION + 1,
        ),
    ],
    ids=[
        "absent",
        "empty-file",
        "unrelated-table",
        "fts-only",
        "legacy-concepts",
        "current",
        "newer",
    ],
)
def test_inspect_cache_classifies_each_on_disk_shape(
    tmp_path: Path,
    writer: Callable[[BundleConfig], Path] | None,
    expected_state: CacheSchemaState,
    expected_version: int | None,
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    if writer is not None:
        writer(bundle)

    status = inspect_cache(bundle)

    assert status.state is expected_state
    assert status.found_version == expected_version
    assert status.current_version == CURRENT_SCHEMA_VERSION
    assert status.db_path == tmp_path / "cache" / "okf-cache.db"


def test_stamped_version_is_trusted_over_table_shape(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    _write_stamped_version(bundle, CURRENT_SCHEMA_VERSION)

    assert inspect_cache(bundle).state is CacheSchemaState.CURRENT


def test_stamped_older_version_is_outdated_under_a_newer_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _write_current_cache(bundle)
    monkeypatch.setattr(cache_db, "CURRENT_SCHEMA_VERSION", CURRENT_SCHEMA_VERSION + 1)

    status = inspect_cache(bundle)

    assert status.state is CacheSchemaState.OUTDATED
    assert status.found_version == CURRENT_SCHEMA_VERSION
    assert status.current_version == CURRENT_SCHEMA_VERSION + 1
    assert status.problem == CacheProblem(
        db_path=path,
        kind="cache-needs-migration",
        message=(
            f"cache schema version {CURRENT_SCHEMA_VERSION} requires migration "
            f"to {CURRENT_SCHEMA_VERSION + 1}; run okf migrate-db"
        ),
    )


@pytest.mark.parametrize(
    ("writer", "kind", "fragment"),
    [
        (_write_legacy_cache, "cache-needs-migration", MIGRATE_SENTENCE),
        (_write_fts_only_cache, "cache-needs-migration", MIGRATE_SENTENCE),
        (_write_newer_cache, "cache-unsupported-version", "newer than the supported"),
    ],
    ids=["legacy", "fts-only", "newer"],
)
def test_status_problem_for_refused_states(
    tmp_path: Path,
    writer: Callable[[BundleConfig], Path],
    kind: str,
    fragment: str,
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = writer(bundle)

    problem = inspect_cache(bundle).problem

    assert problem is not None
    assert problem == CacheProblem(db_path=path, kind=kind, message=problem.message)
    assert fragment in problem.message


@pytest.mark.parametrize(
    "writer",
    [None, _write_empty_file, _write_current_cache],
    ids=["absent", "empty-file", "current"],
)
def test_status_problem_is_none_for_usable_states(
    tmp_path: Path, writer: Callable[[BundleConfig], Path] | None
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    if writer is not None:
        writer(bundle)

    assert inspect_cache(bundle).problem is None


def test_inspect_cache_does_not_touch_the_file(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _write_legacy_cache(bundle)
    assert _journal_mode(path) == "delete"

    inspect_cache(bundle)
    plan_cache_migration(bundle)

    assert _journal_mode(path) == "delete"
    assert not path.with_name(path.name + "-wal").exists()
    assert _user_version(path) == 0


@pytest.mark.parametrize(
    "operation",
    [inspect_cache, open_cache, plan_cache_migration, migrate_cache],
    ids=["inspect", "open", "plan", "migrate"],
)
def test_operations_require_okf_cache_dir(
    tmp_path: Path, operation: Callable[[BundleConfig], object]
) -> None:
    bundle = _bundle(tmp_path, None)

    with pytest.raises(ValueError, match="okf_cache_dir"):
        operation(bundle)


def test_unreadable_file_propagates_from_inspect_and_wraps_in_plan(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _db_path(bundle)
    path.write_bytes(b"this is not a sqlite database, not even close to one\n" * 4)

    with pytest.raises(sqlite3.DatabaseError):
        inspect_cache(bundle)
    with pytest.raises(CacheMigrationError, match="could not be read"):
        plan_cache_migration(bundle)


def test_inspect_cache_propagates_classify_error_not_commit_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    _write_empty_file(bundle)

    def _raise(_conn: sqlite3.Connection) -> tuple[CacheSchemaState, int]:
        raise sqlite3.DatabaseError("classify failed")

    monkeypatch.setattr(cache_db, "_classify", _raise)

    with pytest.raises(sqlite3.DatabaseError, match="classify failed"):
        inspect_cache(bundle)


def test_write_transaction_rolls_back_when_commit_fails(tmp_path: Path) -> None:
    path = tmp_path / "okf-cache.db"
    raw = sqlite3.connect(path, isolation_level=None)
    executed: list[str] = []

    class _Conn:
        def execute(
            self, sql: str, parameters: tuple[object, ...] = ()
        ) -> sqlite3.Cursor:
            executed.append(sql)
            if sql == "COMMIT;":
                raise sqlite3.OperationalError("disk I/O error")
            return raw.execute(sql, parameters)

    with (
        pytest.raises(sqlite3.OperationalError, match="disk I/O error"),
        cache_db._write_transaction(cast(sqlite3.Connection, _Conn())) as conn,
    ):
        conn.execute("CREATE TABLE t (id INTEGER);")

    assert "ROLLBACK;" in executed
    raw.close()


@pytest.mark.parametrize(
    "writer",
    [None, _write_empty_file, _write_unrelated_table],
    ids=["absent", "empty-file", "unrelated-table"],
)
def test_open_cache_initializes_missing_or_empty_file_at_current_version(
    tmp_path: Path, writer: Callable[[BundleConfig], Path] | None
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache" / "nested")
    if writer is not None:
        writer(bundle)

    db = open_cache(bundle)

    assert db == CacheDatabase(path=tmp_path / "cache" / "nested" / "okf-cache.db")
    _assert_current_shape(db.path)
    assert inspect_cache(bundle).state is CacheSchemaState.CURRENT


@pytest.mark.parametrize(
    "writer", [_write_legacy_cache, _write_fts_only_cache], ids=["legacy", "fts-only"]
)
def test_open_cache_refuses_outdated_file_and_leaves_it_alone(
    tmp_path: Path, writer: Callable[[BundleConfig], Path]
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = writer(bundle)
    tables_before = _tables(path)
    columns_before = _columns(path, "concepts")

    with pytest.raises(CacheSchemaError, match=MIGRATE_SENTENCE) as excinfo:
        open_cache(bundle)

    assert excinfo.value.problem.kind == "cache-needs-migration"
    assert excinfo.value.problem.db_path == path
    assert str(excinfo.value) == MIGRATE_SENTENCE
    assert _tables(path) == tables_before
    assert _columns(path, "concepts") == columns_before
    assert _indexes(path) == set()
    assert _user_version(path) == 0


def test_open_cache_refuses_newer_file(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _write_newer_cache(bundle)

    with pytest.raises(CacheSchemaError, match="upgrade okf-core") as excinfo:
        open_cache(bundle)

    assert excinfo.value.problem.kind == "cache-unsupported-version"
    assert _user_version(path) == CURRENT_SCHEMA_VERSION + 1
    assert _tables(path) == set()


def test_open_cache_recheck_inside_the_lock_refuses_a_file_that_became_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _write_legacy_cache(bundle)
    stale_look = CacheSchemaStatus(
        path, CacheSchemaState.UNINITIALIZED, 0, CURRENT_SCHEMA_VERSION
    )
    monkeypatch.setattr(cache_db, "inspect_cache", lambda _bundle: stale_look)

    with pytest.raises(CacheSchemaError, match=MIGRATE_SENTENCE) as excinfo:
        open_cache(bundle)

    assert excinfo.value.problem.kind == "cache-needs-migration"
    assert _user_version(path) == 0
    assert "ctime_ns" not in _columns(path, "concepts")
    assert _indexes(path) == set()


def test_open_cache_current_file_runs_no_ddl(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _write_current_cache(bundle)
    with sqlite3.connect(path) as conn:
        conn.execute("DROP INDEX idx_concepts_path;")

    open_cache(bundle)

    assert "idx_concepts_path" not in _indexes(path)
    assert _user_version(path) == CURRENT_SCHEMA_VERSION


def test_open_cache_current_file_needs_no_write_lock(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _write_current_cache(bundle)
    blocker = sqlite3.connect(path, isolation_level=None)
    blocker.execute("PRAGMA busy_timeout = 0;")
    blocker.execute("BEGIN IMMEDIATE;")
    result: dict[str, object] = {}

    def open_pass() -> None:
        try:
            result["db"] = open_cache(bundle)
        except Exception as exc:  # noqa: BLE001
            result["error"] = exc

    worker = threading.Thread(target=open_pass)
    worker.start()
    worker.join(timeout=10)
    still_running = worker.is_alive()
    blocker.execute("COMMIT;")
    blocker.close()
    worker.join()

    assert not still_running, "open_cache blocked on the write lock"
    assert result.get("db") == CacheDatabase(path=path), result.get("error")


def test_concurrent_first_time_open_converges(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    results: list[CacheDatabase] = []
    errors: list[Exception] = []
    lock = threading.Lock()
    start = threading.Barrier(12)

    def open_pass() -> None:
        try:
            start.wait()
            db = open_cache(bundle)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
            return
        with lock:
            results.append(db)

    workers = [threading.Thread(target=open_pass) for _ in range(12)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    assert errors == []
    assert len(results) == 12
    _assert_current_shape(cache_db_path(bundle))


def test_open_waits_for_journal_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    blocker = sqlite3.connect(_db_path(bundle))
    try:
        blocker.execute("BEGIN IMMEDIATE;")
        monkeypatch.setattr(cache_db, "sleep", lambda _: blocker.rollback())
        conn = open_cache(bundle).connect()
        try:
            assert conn.execute("PRAGMA journal_mode;").fetchone() == ("wal",)
            assert conn.execute("PRAGMA busy_timeout;").fetchone() == (30000,)
        finally:
            conn.close()
    finally:
        blocker.close()


def test_journal_upgrade_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    blocker = sqlite3.connect(_db_path(bundle))
    try:
        blocker.execute("BEGIN IMMEDIATE;")
        monkeypatch.setattr(cache_db, "monotonic", iter([0, 30]).__next__)
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            open_cache(bundle)
    finally:
        blocker.close()


def test_journal_upgrade_propagates_other_errors(tmp_path: Path) -> None:
    path = tmp_path / "readonly.db"
    path.touch()
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            cache_db._enable_wal(conn)
    finally:
        conn.close()


def test_connect_applies_shared_connection_settings(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    conn = open_cache(bundle).connect()
    try:
        assert conn.isolation_level is None
        assert conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 30000
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA synchronous;").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
    finally:
        conn.close()


def test_plan_cache_migration_reports_legacy_upgrade_without_writing(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _write_legacy_cache(bundle)

    plan = plan_cache_migration(bundle)

    assert plan.status.state is CacheSchemaState.OUTDATED
    assert plan.would_change is True
    assert plan.would_initialize is False
    assert _user_version(path) == 0
    assert "ctime_ns" not in _columns(path, "concepts")
    assert _indexes(path) == set()


def test_plan_cache_migration_reports_initialization_without_creating(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")

    plan = plan_cache_migration(bundle)

    assert plan.status.state is CacheSchemaState.ABSENT
    assert plan.would_change is True
    assert plan.would_initialize is True
    assert not cache_db_path(bundle).exists()


def test_plan_cache_migration_current_file_would_not_change(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    _write_current_cache(bundle)

    plan = plan_cache_migration(bundle)

    assert plan.would_change is False
    assert plan.would_initialize is False


def test_plan_cache_migration_refuses_newer_file(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    _write_newer_cache(bundle)

    with pytest.raises(CacheMigrationError, match="newer than the supported"):
        plan_cache_migration(bundle)


def test_migrate_cache_upgrades_legacy_file_and_keeps_rows(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _write_legacy_cache(bundle)

    result = migrate_cache(bundle)

    assert result.changed is True
    assert result.initialized is False
    assert result.applied_versions == (1, 2, 3, 4)
    assert result.status.state is CacheSchemaState.OUTDATED
    _assert_current_shape(path)
    with sqlite3.connect(path) as conn:
        rows = conn.execute("SELECT concept_id, ctime_ns FROM concepts;").fetchall()
    assert rows == [("a", 0)]
    assert inspect_cache(bundle).state is CacheSchemaState.CURRENT
    assert open_cache(bundle) == CacheDatabase(path=path)


def test_migrate_cache_invalidates_v1_resolved_links(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _write_legacy_cache(bundle)
    with sqlite3.connect(path) as conn:
        cache_db.MIGRATIONS[0](conn)
        conn.execute("PRAGMA user_version = 1;")
        conn.execute("UPDATE concepts SET links_resolved = 1, pagerank = 0.5;")
        conn.execute(
            "INSERT INTO links (source_concept_id, text, target) VALUES ('a', 'b', 'b.md');"
        )

    result = migrate_cache(bundle)

    assert result.applied_versions == (2, 3, 4)
    _assert_current_shape(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute(
            "SELECT links_resolved, pagerank FROM concepts;"
        ).fetchall() == [(0, 0.5)]


def test_migrate_cache_upgrades_fts_only_file_and_keeps_fts(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _write_fts_only_cache(bundle)

    result = migrate_cache(bundle)

    assert result.applied_versions == (1, 2, 3, 4)
    assert _user_version(path) == CURRENT_SCHEMA_VERSION
    assert {"concepts", "links", "concept_fts"} <= _tables(path)
    assert {"idx_links_source", "idx_concepts_path"} <= _indexes(path)


def test_migrate_cache_initializes_missing_file(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache" / "deeper")

    result = migrate_cache(bundle)

    assert result.changed is True
    assert result.initialized is True
    assert result.status.state is CacheSchemaState.ABSENT
    _assert_current_shape(cache_db_path(bundle))


def test_migrate_cache_twice_is_a_no_op(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _write_legacy_cache(bundle)
    migrate_cache(bundle)
    mtime_after_first = path.stat().st_mtime_ns

    second = migrate_cache(bundle)

    assert second.changed is False
    assert second.initialized is False
    assert second.applied_versions == ()
    assert second.status.state is CacheSchemaState.CURRENT
    assert path.stat().st_mtime_ns == mtime_after_first


def test_migrate_cache_refuses_newer_file_and_leaves_it_alone(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _write_newer_cache(bundle)

    with pytest.raises(CacheMigrationError, match="newer than the supported"):
        migrate_cache(bundle)

    assert _user_version(path) == CURRENT_SCHEMA_VERSION + 1
    assert _tables(path) == set()


def test_migrate_cache_wraps_mkdir_oserror(tmp_path: Path) -> None:
    blocking_file = tmp_path / "cache"
    blocking_file.write_text("not a directory\n", encoding="utf-8")
    bundle = _bundle(tmp_path, blocking_file)

    with pytest.raises(CacheMigrationError, match="cache migration failed") as excinfo:
        migrate_cache(bundle)

    assert isinstance(excinfo.value.__cause__, OSError)


def test_migrate_cache_surfaces_unrelated_operational_error_from_alter(
    tmp_path: Path,
) -> None:
    """A view named ``concepts`` slips past ``CREATE TABLE IF NOT EXISTS`` and
    reports no ``ctime_ns`` column.
    """
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _db_path(bundle)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE VIEW concepts AS SELECT 'a' AS concept_id;")

    with pytest.raises(CacheMigrationError, match="(?i)cannot add a column") as excinfo:
        migrate_cache(bundle)

    assert isinstance(excinfo.value.__cause__, sqlite3.OperationalError)
    assert _user_version(path) == 0
    assert "links" not in _tables(path)


def test_migrate_cache_rollback_leaves_legacy_file_openable_by_migrate_again(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _db_path(bundle)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE VIEW concepts AS SELECT 'a' AS concept_id;")
    with pytest.raises(CacheMigrationError):
        migrate_cache(bundle)

    with sqlite3.connect(path) as conn:
        conn.execute("DROP VIEW concepts;")
    result = migrate_cache(bundle)

    assert result.applied_versions == (1, 2, 3, 4)
    _assert_current_shape(path)


def test_hook_manager_registers_plugin_for_current_or_missing_cache(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")

    pm = get_hook_manager(bundle)

    assert pm.cache_problems == ()
    assert any(isinstance(p, SqliteCachePlugin) for p in pm.get_plugins())
    _assert_current_shape(cache_db_path(bundle))


def test_hook_manager_without_cache_dir_has_no_plugin_and_no_problems(
    tmp_path: Path,
) -> None:
    pm = get_hook_manager(_bundle(tmp_path, None))

    assert pm.cache_problems == ()
    assert not any(isinstance(p, SqliteCachePlugin) for p in pm.get_plugins())


@pytest.mark.parametrize(
    ("writer", "kind"),
    [
        (_write_legacy_cache, "cache-needs-migration"),
        (_write_fts_only_cache, "cache-needs-migration"),
        (_write_newer_cache, "cache-unsupported-version"),
    ],
    ids=["legacy", "fts-only", "newer"],
)
def test_hook_manager_skips_plugin_and_reports_refused_cache(
    tmp_path: Path, writer: Callable[[BundleConfig], Path], kind: str
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = writer(bundle)
    version_before = _user_version(path)

    pm = get_hook_manager(bundle)

    assert not any(isinstance(p, SqliteCachePlugin) for p in pm.get_plugins())
    assert [problem.kind for problem in pm.cache_problems] == [kind]
    assert pm.cache_problems[0].db_path == path
    assert _user_version(path) == version_before


def test_hook_manager_reports_unopenable_cache_file(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    _db_path(bundle).write_bytes(b"definitely not a sqlite database file at all\n" * 4)

    pm = get_hook_manager(bundle)

    assert not any(isinstance(p, SqliteCachePlugin) for p in pm.get_plugins())
    assert [problem.kind for problem in pm.cache_problems] == ["cache-unavailable"]
    assert "could not be opened" in pm.cache_problems[0].message


def test_hook_manager_reports_mkdir_oserror(tmp_path: Path) -> None:
    blocking_file = tmp_path / "cache"
    blocking_file.write_text("not a directory\n", encoding="utf-8")
    bundle = _bundle(tmp_path, blocking_file)

    pm = get_hook_manager(bundle)

    assert not any(isinstance(p, SqliteCachePlugin) for p in pm.get_plugins())
    assert [problem.kind for problem in pm.cache_problems] == ["cache-unavailable"]
    assert "could not be opened" in pm.cache_problems[0].message


def test_scan_bundle_with_stale_cache_succeeds_and_reports_cache_problem(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    _write_concept(bundle.bundle_root / "a.md", "Alpha")
    path = _write_legacy_cache(bundle)

    manifest = scan_bundle(bundle)

    assert [entry.concept_id for entry in manifest.concepts] == ["a"]
    assert manifest.problems == ()
    assert manifest.cache_problems == (
        CacheProblem(
            db_path=path, kind="cache-needs-migration", message=MIGRATE_SENTENCE
        ),
    )
    assert "ctime_ns" not in _columns(path, "concepts")
    assert _indexes(path) == set()
    assert _user_version(path) == 0
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM concepts;").fetchone()[0] == 1


def test_scan_bundle_with_current_cache_reports_no_cache_problems(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    _write_concept(bundle.bundle_root / "a.md", "Alpha")

    manifest = scan_bundle(bundle)

    assert manifest.cache_problems == ()
    _assert_current_shape(cache_db_path(bundle))


def test_build_bundle_graph_reports_stale_cache_once(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    _write_concept(bundle.bundle_root / "a.md", "Alpha", body="[B](b.md)\n")
    _write_concept(bundle.bundle_root / "b.md", "Beta")
    path = _write_legacy_cache(bundle)

    graph = build_bundle_graph(bundle)

    assert [link.target_concept_id for link in graph.links] == ["b"]
    assert graph.problems == ()
    assert [(p.kind, p.db_path) for p in graph.cache_problems] == [
        ("cache-needs-migration", path)
    ]


def test_build_bundle_graph_with_given_manifest_merges_cache_problems(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    _write_concept(bundle.bundle_root / "a.md", "Alpha")
    _write_legacy_cache(bundle)
    manifest = scan_bundle(bundle)

    graph = build_bundle_graph(bundle, manifest=manifest)

    assert graph.cache_problems == manifest.cache_problems
    assert len(graph.cache_problems) == 1


def test_build_context_pack_carries_graph_cache_problems(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    _write_concept(bundle.bundle_root / "a.md", "Alpha")
    _write_legacy_cache(bundle)

    pack = build_context_pack(bundle, ["a"])

    assert [entry.concept_id for entry in pack.entries] == ["a"]
    assert pack.problems == ()
    assert [p.kind for p in pack.cache_problems] == ["cache-needs-migration"]


def test_plugin_construction_runs_no_schema_work(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    path = _write_current_cache(bundle)
    with sqlite3.connect(path) as conn:
        conn.execute("DROP INDEX idx_links_source;")

    SqliteCachePlugin(bundle, CacheDatabase(path=path))

    assert "idx_links_source" not in _indexes(path)


def _search(bundle: BundleConfig) -> object:
    return search_concepts(bundle, "Alpha")


def _search_no_refresh(bundle: BundleConfig) -> object:
    return search_concepts(bundle, "Alpha", refresh=False)


def _unlinked(bundle: BundleConfig) -> object:
    return find_unlinked_mentions(bundle)


def _unlinked_no_refresh(bundle: BundleConfig) -> object:
    return find_unlinked_mentions(bundle, refresh=False)


@pytest.mark.parametrize(
    "operation",
    [_search, _search_no_refresh, _unlinked, _unlinked_no_refresh],
    ids=["search", "search-no-refresh", "unlinked", "unlinked-no-refresh"],
)
@pytest.mark.parametrize(
    "writer", [_write_legacy_cache, _write_fts_only_cache], ids=["legacy", "fts-only"]
)
def test_required_consumers_refuse_outdated_cache_with_migrate_sentence(
    tmp_path: Path,
    writer: Callable[[BundleConfig], Path],
    operation: Callable[[BundleConfig], object],
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    _write_concept(bundle.bundle_root / "alpha.md", "Alpha")
    path = writer(bundle)
    tables_before = _tables(path)

    with pytest.raises(SearchConfigError) as excinfo:
        operation(bundle)

    assert str(excinfo.value) == MIGRATE_SENTENCE
    assert isinstance(excinfo.value.__cause__, CacheSchemaError)
    assert _tables(path) == tables_before
    assert _user_version(path) == 0


@pytest.mark.parametrize("operation", [_search, _unlinked], ids=["search", "unlinked"])
def test_required_consumers_refuse_newer_cache(
    tmp_path: Path, operation: Callable[[BundleConfig], object]
) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    _write_concept(bundle.bundle_root / "alpha.md", "Alpha")
    _write_newer_cache(bundle)

    with pytest.raises(SearchConfigError, match="upgrade okf-core"):
        operation(bundle)


@pytest.mark.parametrize("operation", [_search, _unlinked], ids=["search", "unlinked"])
def test_required_consumers_map_mkdir_oserror(
    tmp_path: Path, operation: Callable[[BundleConfig], object]
) -> None:
    blocking_file = tmp_path / "cache"
    blocking_file.write_text("not a directory\n", encoding="utf-8")
    bundle = _bundle(tmp_path, blocking_file)
    _write_concept(bundle.bundle_root / "alpha.md", "Alpha")

    with pytest.raises(SearchConfigError, match="could not be opened") as excinfo:
        operation(bundle)

    assert isinstance(excinfo.value.__cause__, OSError)


def test_search_works_after_migrating_fts_only_file(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, tmp_path / "cache")
    _write_concept(bundle.bundle_root / "alpha.md", "Alpha")
    _write_fts_only_cache(bundle)
    migrate_cache(bundle)

    results = search_concepts(bundle, "Alpha")

    assert [result.concept_id for result in results.results] == ["alpha"]
    assert results.problems == ()


@pytest.fixture
def stable_bundle(tmp_path: Path) -> BundleConfig:
    bundle = _bundle(tmp_path, tmp_path / "cache").model_copy(
        update={"stable_id_field": "uid"}
    )
    _write_concept(bundle.bundle_root / "a.md", "Alpha", uid="x")
    _write_concept(bundle.bundle_root / "b.md", "Beta", uid="y")
    return bundle


def _stable_paths(bundle: BundleConfig) -> list[tuple[str, str, int]]:
    with sqlite3.connect(cache_db_path(bundle)) as conn:
        return conn.execute(
            "SELECT stable_id, path, is_last_known FROM stable_id_paths ORDER BY stable_id, path"
        ).fetchall()


@pytest.mark.parametrize("prune_first", [False, True])
def test_stable_paths_survive_moves_and_pruning(
    stable_bundle: BundleConfig, prune_first: bool, tmp_path: Path
) -> None:
    root = stable_bundle.bundle_root
    scan_bundle(stable_bundle)
    original = [("x", "a.md", 1), ("y", "b.md", 1)]
    assert _stable_paths(stable_bundle) == original

    away = (root / "a.md").rename(tmp_path / "away.md")
    if prune_first:
        scan_bundle(stable_bundle)
        with sqlite3.connect(cache_db_path(stable_bundle)) as conn:
            assert conn.execute("SELECT path FROM concepts").fetchall() == [("b.md",)]
        assert _stable_paths(stable_bundle) == original

    (root / "sub").mkdir()
    moved = away.rename(root / "sub/new.md")
    scan_bundle(stable_bundle)
    assert _stable_paths(stable_bundle) == [
        ("x", "a.md", 0),
        ("x", "sub/new.md", 1),
        ("y", "b.md", 1),
    ]
    moved.rename(root / "a.md")
    scan_bundle(stable_bundle)
    assert _stable_paths(stable_bundle) == [
        ("x", "a.md", 1),
        ("x", "sub/new.md", 0),
        ("y", "b.md", 1),
    ]


def test_stable_paths_require_bundle_opt_in(stable_bundle: BundleConfig) -> None:
    plain = stable_bundle.model_copy(update={"stable_id_field": None})
    scan_bundle(plain)
    assert _stable_paths(plain) == []
    scan_bundle(stable_bundle)
    (plain.bundle_root / "a.md").rename(plain.bundle_root / "other.md")
    scan_bundle(plain)
    assert _stable_paths(plain) == [("x", "a.md", 1), ("y", "b.md", 1)]


def test_missing_and_conflicting_ids_do_not_replace_known_paths(
    stable_bundle: BundleConfig,
) -> None:
    root = stable_bundle.bundle_root
    scan_bundle(stable_bundle)
    (root / "a.md").rename(root / "other.md")
    _write_concept(root / "c.md", "Duplicate", uid="x")
    _write_concept(root / "d.md", "Missing")
    manifest = scan_bundle(stable_bundle)
    assert {p.kind for p in manifest.problems} == {
        "stable-id-conflict",
        "stable-id-missing",
    }
    assert _stable_paths(stable_bundle) == [("x", "a.md", 1), ("y", "b.md", 1)]


def _as_v2(stable_bundle: BundleConfig) -> Path:
    scan_bundle(stable_bundle)
    path = cache_db_path(stable_bundle)
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE ambiguous_paths")
        conn.execute("DROP TABLE stable_id_paths")
        conn.execute("PRAGMA user_version = 2")
        conn.execute("UPDATE concepts SET pagerank = 0.5")

    return path


def test_v2_migration_keeps_paths_before_first_prune(
    stable_bundle: BundleConfig,
) -> None:
    path = _as_v2(stable_bundle)
    (problem,) = scan_bundle(stable_bundle).cache_problems
    assert (
        problem.message
        == "cache schema version 2 requires migration to 4; run okf migrate-db"
    )
    assert _user_version(path) == 2
    assert "stable_id_paths" not in _tables(path)
    assert migrate_cache(stable_bundle).applied_versions == (3, 4)
    (stable_bundle.bundle_root / "a.md").unlink()
    scan_bundle(stable_bundle)
    assert _stable_paths(stable_bundle) == [("x", "a.md", 1), ("y", "b.md", 1)]
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT path, pagerank FROM concepts").fetchall() == [
            ("b.md", 0.5)
        ]


def test_v2_migration_requires_opt_in(stable_bundle: BundleConfig) -> None:
    _as_v2(stable_bundle)
    plain = stable_bundle.model_copy(update={"stable_id_field": None})
    migrate_cache(plain)
    assert _stable_paths(plain) == []
    scan_bundle(stable_bundle)
    assert _stable_paths(stable_bundle) == [("x", "a.md", 1), ("y", "b.md", 1)]


@pytest.mark.parametrize("uid", [None, "y"], ids=["missing", "duplicate"])
def test_warm_scan_after_migration_retains_ambiguity(
    stable_bundle: BundleConfig, uid: str | None
) -> None:
    root = stable_bundle.bundle_root
    _write_concept(root / "a.md", "First", uid=uid)
    _write_concept(root / "source.md", "Source", "[First](a.md)", uid="source")
    path = _as_v2(stable_bundle)
    with sqlite3.connect(path) as conn:
        cache_db._migrate_2_to_3(conn)
        conn.execute("PRAGMA user_version = 3")
        conn.execute("INSERT INTO stable_id_paths VALUES ('other', 'former.md', 0)")
    assert migrate_cache(stable_bundle).applied_versions == (4,)
    scan_bundle(stable_bundle)
    with sqlite3.connect(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert scan_bundle(stable_bundle).problems
    (root / "a.md").rename(root / "first.md")
    _write_concept(root / "a.md", "Other", uid="other")
    scan_bundle(stable_bundle)
    (root / "a.md").rename(root / "other.md")
    result = repair_graph(stable_bundle)
    assert not result.updated_files and len(result.unresolved_links) == 1
    resolver = get_hook_manager(stable_bundle).hook.okf_fetch_moved_concept_path
    assert resolver(dead_concept_id="former", bundle=stable_bundle) is None


def test_v2_migration_skips_conflicting_ids(stable_bundle: BundleConfig) -> None:
    _write_concept(stable_bundle.bundle_root / "other.md", "Other", uid="x")
    _as_v2(stable_bundle)
    migrate_cache(stable_bundle)
    assert _stable_paths(stable_bundle) == [("y", "b.md", 1)]


def test_timestamp_id_survives_warm_scan_and_move(stable_bundle: BundleConfig) -> None:
    root = stable_bundle.bundle_root
    _write_concept(root / "a.md", "Alpha", uid="2026-12-24T16:17:19Z")
    path = _as_v2(stable_bundle)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE concepts SET stable_id = '2026-12-24 16:17:19+00:00' WHERE concept_id = 'a'"
        )
    migrate_cache(stable_bundle)
    scan_bundle(stable_bundle)
    (root / "a.md").rename(root / "c.md")
    scan_bundle(stable_bundle)
    uid = "2026-12-24T16:17:19+00:00"
    assert _stable_paths(stable_bundle) == [
        (uid, "a.md", 0),
        (uid, "c.md", 1),
        ("y", "b.md", 1),
    ]
    changed = stable_bundle.model_copy(update={"stable_id_field": "title"})
    assert {e.stable_id for e in scan_bundle(changed).concepts} == {"Alpha", "Beta"}


@pytest.mark.parametrize("field", ["title", "absent"])
def test_v2_migration_does_not_import_a_different_field(
    stable_bundle: BundleConfig, field: str
) -> None:
    _as_v2(stable_bundle)
    changed = stable_bundle.model_copy(update={"stable_id_field": field})
    migrate_cache(changed)
    assert _stable_paths(changed) == []
    scan_bundle(changed)
    if field == "title":
        assert _stable_paths(changed) == [("Alpha", "a.md", 1), ("Beta", "b.md", 1)]
    else:
        assert _stable_paths(changed) == []


def test_v2_migration_skips_unreadable_cached_frontmatter(
    stable_bundle: BundleConfig,
) -> None:
    path = _as_v2(stable_bundle)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE concepts SET frontmatter = '{' WHERE concept_id = 'a'")
    migrate_cache(stable_bundle)
    assert _stable_paths(stable_bundle) == [("y", "b.md", 1)]
    scan_bundle(stable_bundle)
    assert _stable_paths(stable_bundle) == [("x", "a.md", 1), ("y", "b.md", 1)]
