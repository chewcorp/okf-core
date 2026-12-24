"""The ``okf-cache.db`` file: location, connections, schema version, migration.

This is the one module that knows where a bundle's SQLite cache lives, how a
connection to it is configured, which schema version it is at, how a missing
file is created, and how an older file is upgraded.

The schema version is ``PRAGMA user_version``. Version ``0`` is what every
cache written before versioning reports, so a version-``0`` file is classified
by its tables: one that already carries ``concepts`` or ``concept_fts`` is
OUTDATED and is only ever written by :func:`migrate_cache`; one with neither
is UNINITIALIZED and is created at the current version like a missing file.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from time import monotonic, sleep
from typing import Final

from okf_core.config import BundleConfig

DB_FILENAME: Final = "okf-cache.db"

_BUSY_TIMEOUT_MS: Final = 30_000


def _migrate_0_to_1(conn: sqlite3.Connection) -> None:
    """Bring an unversioned (or empty) file to the version 1 shape."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS concepts (
            concept_id TEXT PRIMARY KEY,
            stable_id TEXT,
            path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL,
            frontmatter TEXT NOT NULL,
            links_resolved INTEGER DEFAULT 0,
            pagerank REAL DEFAULT 0.0,
            ctime_ns INTEGER DEFAULT 0 NOT NULL
        );
        """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_concept_id TEXT NOT NULL,
            target_concept_id TEXT,
            text TEXT NOT NULL,
            target TEXT NOT NULL,
            FOREIGN KEY (source_concept_id) REFERENCES concepts(concept_id) ON DELETE CASCADE
        );
        """)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(concepts);")}
    if "ctime_ns" not in columns:
        conn.execute(
            "ALTER TABLE concepts ADD COLUMN ctime_ns INTEGER DEFAULT 0 NOT NULL;"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_links_source ON links(source_concept_id);"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_concepts_path ON concepts(path);")


def _migrate_1_to_2(conn: sqlite3.Connection) -> None:
    """Store link titles and force old link rows to be resolved again."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(links);")}
    if "title" not in columns:
        conn.execute("ALTER TABLE links ADD COLUMN title TEXT;")
        conn.execute("UPDATE concepts SET links_resolved = 0 WHERE links_resolved = 1;")


def _migrate_2_to_3(conn: sqlite3.Connection) -> None:
    """Keep observed paths independent of concepts so pruning cannot erase them."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stable_id_paths (
            stable_id TEXT NOT NULL,
            path TEXT NOT NULL,
            is_last_known INTEGER NOT NULL CHECK (is_last_known IN (0, 1)),
            PRIMARY KEY (stable_id, path)
        );
        """)
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_stable_id_last_known
        ON stable_id_paths(stable_id) WHERE is_last_known = 1;
        """)


def _migrate_3_to_4(conn: sqlite3.Connection) -> None:
    """Keep unscoped history without using it to infer identities."""
    conn.execute("ALTER TABLE stable_id_paths RENAME TO unscoped_paths")
    conn.execute("DROP INDEX idx_stable_id_last_known")
    conn.execute("""
        CREATE TABLE stable_id_paths (
            field TEXT NOT NULL,
            stable_id TEXT NOT NULL,
            path TEXT NOT NULL,
            is_last_known INTEGER NOT NULL CHECK (is_last_known IN (0, 1)),
            PRIMARY KEY (field, stable_id, path)
        )
    """)
    conn.execute("""
        INSERT INTO stable_id_paths (field, stable_id, path, is_last_known)
        SELECT '', stable_id, path, is_last_known FROM unscoped_paths
    """)
    conn.execute("DROP TABLE unscoped_paths")
    conn.execute(
        "CREATE TABLE ambiguous_paths (field TEXT, path TEXT, PRIMARY KEY (field, path))"
    )
    conn.execute("""
        CREATE UNIQUE INDEX idx_stable_id_last_known
        ON stable_id_paths(field, stable_id) WHERE is_last_known = 1
    """)
    conn.execute(
        "CREATE INDEX idx_stable_id_former_path ON stable_id_paths(field, path)"
    )


MIGRATIONS: Final[tuple[Callable[[sqlite3.Connection], None], ...]] = (
    _migrate_0_to_1,
    _migrate_1_to_2,
    _migrate_2_to_3,
    _migrate_3_to_4,
)

CURRENT_SCHEMA_VERSION: Final[int] = len(MIGRATIONS)


class CacheSchemaState(str, Enum):
    """What :func:`inspect_cache` found, as a closed set of outcomes."""

    ABSENT = "absent"
    UNINITIALIZED = "uninitialized"
    CURRENT = "current"
    OUTDATED = "outdated"
    UNSUPPORTED_NEWER = "unsupported-newer"


@dataclass(frozen=True)
class CacheProblem:
    """A bundle-level report that the cache did not take part in a run.

    Deliberately not a ``ManifestProblem``: ``validate_bundle`` turns every
    manifest problem into an error-severity finding, and a stale cache must
    never make a bundle of valid documents fail validation.
    """

    db_path: Path
    kind: str
    message: str


_REFUSALS: Final[dict[CacheSchemaState, tuple[str, str]]] = {
    CacheSchemaState.OUTDATED: (
        "cache-needs-migration",
        (
            "cache schema version {found} requires migration to {current}; "
            "run okf migrate-db"
        ),
    ),
    CacheSchemaState.UNSUPPORTED_NEWER: (
        "cache-unsupported-version",
        (
            "cache schema version {found} is newer than the supported version "
            "{current}; upgrade okf-core"
        ),
    ),
}


def _refusal(db_path: Path, state: CacheSchemaState, found: int) -> CacheProblem:
    kind, template = _REFUSALS[state]
    return CacheProblem(
        db_path=db_path,
        kind=kind,
        message=template.format(found=found, current=CURRENT_SCHEMA_VERSION),
    )


@dataclass(frozen=True)
class CacheSchemaStatus:
    """The classification of one cache file at one moment.

    ``found_version`` is ``None`` only for ABSENT; every other state carries
    the integer read from ``PRAGMA user_version``.
    """

    db_path: Path
    state: CacheSchemaState
    found_version: int | None
    current_version: int

    @property
    def problem(self) -> CacheProblem | None:
        """The problem an OUTDATED or UNSUPPORTED_NEWER file reports, else None."""
        if self.state not in _REFUSALS or self.found_version is None:
            return None
        return _refusal(self.db_path, self.state, self.found_version)


class CacheSchemaError(Exception):
    """Raised by :func:`open_cache` for a file an ordinary command must not use."""

    def __init__(self, problem: CacheProblem) -> None:
        super().__init__(problem.message)
        self.problem = problem


class CacheMigrationError(Exception):
    """Raised when the cache cannot be planned or brought to the current version."""


@dataclass(frozen=True)
class CacheDatabase:
    """A cache file verified to be at the current schema version.

    Holding it is the proof that the versioned schema is current, so every
    reader and writer downstream runs plain SQL with no shape probing, no
    ``IF NOT EXISTS``, and no ``ALTER``.
    """

    path: Path

    def connect(self) -> sqlite3.Connection:
        """Return a configured autocommit connection to the file."""
        return _connect_configured(self.path)


@dataclass(frozen=True)
class CacheMigrationPlan:
    """Read-only result of :func:`plan_cache_migration`. Never touches the file."""

    status: CacheSchemaStatus

    @property
    def would_initialize(self) -> bool:
        """True when applying would create the schema rather than upgrade one."""
        return self.status.state in (
            CacheSchemaState.ABSENT,
            CacheSchemaState.UNINITIALIZED,
        )

    @property
    def would_change(self) -> bool:
        """True when applying would write anything."""
        return self.status.state is not CacheSchemaState.CURRENT


@dataclass(frozen=True)
class CacheMigrationResult:
    """What :func:`migrate_cache` did to a file, whether or not that was anything."""

    status: CacheSchemaStatus
    applied_versions: tuple[int, ...] = ()

    @property
    def changed(self) -> bool:
        """True when at least one version step was applied and stamped."""
        return bool(self.applied_versions)

    @property
    def initialized(self) -> bool:
        """True when the schema was created from nothing rather than upgraded."""
        return self.changed and self.status.state in (
            CacheSchemaState.ABSENT,
            CacheSchemaState.UNINITIALIZED,
        )


def cache_db_path(bundle: BundleConfig) -> Path:
    """Return the bundle's cache file path; raises ValueError without okf_cache_dir."""
    if bundle.okf_cache_dir is None:
        raise ValueError("okf_cache_dir is not configured")
    return bundle.okf_cache_dir / DB_FILENAME


def inspect_cache(bundle: BundleConfig) -> CacheSchemaStatus:
    """Classify the bundle's cache file without creating or writing anything.

    Raises ``ValueError`` when the bundle has no ``okf_cache_dir``. Any
    ``sqlite3.Error`` from reading an unreadable or corrupt file propagates.
    """
    db_path = cache_db_path(bundle)
    if not db_path.exists():
        return CacheSchemaStatus(
            db_path, CacheSchemaState.ABSENT, None, CURRENT_SCHEMA_VERSION
        )
    conn = _connect(db_path)
    try:
        # A deferred (read) transaction gives the version and table reads one
        # snapshot. Without it a concurrent initializer can commit between the
        # two, and "version 0 with a concepts table" would misread as OUTDATED.
        state, found = _classify_snapshot(conn)
    finally:
        conn.close()
    return CacheSchemaStatus(db_path, state, found, CURRENT_SCHEMA_VERSION)


def open_cache(bundle: BundleConfig) -> CacheDatabase:
    """Return the bundle's cache at the current schema version.

    An ABSENT or UNINITIALIZED file is created at the current version under
    one ``BEGIN IMMEDIATE`` (re-classified inside the lock, so concurrent
    first-time openers converge). A CURRENT file is opened with a
    ``PRAGMA user_version`` read only: no DDL and no write lock. OUTDATED and
    UNSUPPORTED_NEWER raise :class:`CacheSchemaError`; an ordinary command
    never migrates an existing file. The lock is released before returning,
    so a caller may run a bundle scan afterwards without deadlocking.
    """
    status = inspect_cache(bundle)
    if status.state is CacheSchemaState.CURRENT:
        return CacheDatabase(status.db_path)
    problem = status.problem
    if problem is not None:
        raise CacheSchemaError(problem)
    status.db_path.parent.mkdir(parents=True, exist_ok=True)
    _upgrade_locked(status.db_path, migrate_outdated=False)
    return CacheDatabase(status.db_path)


def plan_cache_migration(bundle: BundleConfig) -> CacheMigrationPlan:
    """Plan the bundle's cache migration without writing or creating anything.

    Raises :class:`CacheMigrationError` for a file newer than this okf-core
    supports (a downgrade is not a migration) or one that cannot be read, and
    ``ValueError`` when the bundle has no ``okf_cache_dir``.
    """
    try:
        status = inspect_cache(bundle)
    except sqlite3.Error as exc:
        raise CacheMigrationError(f"cache database could not be read: {exc}") from exc
    if status.state is CacheSchemaState.UNSUPPORTED_NEWER:
        raise CacheMigrationError(
            _refusal(status.db_path, status.state, status.found_version or 0).message
        )
    return CacheMigrationPlan(status)


def migrate_cache(bundle: BundleConfig) -> CacheMigrationResult:
    """Bring the bundle's cache to the current schema version.

    Idempotent: an already-current file is left untouched and reported with
    ``changed=False``; a missing or uninitialized file is created at the
    current version; an OUTDATED file has each version step applied and
    stamped inside one ``BEGIN IMMEDIATE`` that re-classifies the file first,
    so a concurrent migrator that loses the race applies nothing. Never runs a
    bundle scan or any hook. When upgrading to version 4 with stable_id_field
    set, preserves unambiguous paths for that field still in concepts. Older
    path history without a recorded field is retained without an active scope.
    Raises :class:`CacheMigrationError` for a newer file, a filesystem error
    creating the cache directory, or any SQLite failure, and ``ValueError``
    without ``okf_cache_dir``.
    """
    plan = plan_cache_migration(bundle)
    if not plan.would_change:
        return CacheMigrationResult(plan.status)
    try:
        plan.status.db_path.parent.mkdir(parents=True, exist_ok=True)
        applied = _upgrade_locked(
            plan.status.db_path,
            migrate_outdated=True,
            stable_id_field=bundle.stable_id_field,
        )
    except (sqlite3.Error, CacheSchemaError, OSError) as exc:
        raise CacheMigrationError(f"cache migration failed: {exc}") from exc
    return CacheMigrationResult(plan.status, applied)


def _connect(db_path: Path) -> sqlite3.Connection:
    """Autocommit connection with the busy timeout and nothing else.

    ``isolation_level=None`` makes transaction boundaries explicit: reads never
    sit inside a lingering implicit transaction, and writes go through
    :func:`_write_transaction`. Used directly for inspection, which must not
    change the file's journal mode.
    """
    conn = sqlite3.connect(
        db_path, timeout=_BUSY_TIMEOUT_MS / 1000, isolation_level=None
    )
    conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS};")
    return conn


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Wait for competing journal changes before starting any transaction.

    SQLite can return SQLITE_BUSY immediately when upgrading a read lock
    to switch journal modes. Use one deadline for the pragma so individual
    attempts cannot each consume another full busy timeout.
    """
    conn.execute("PRAGMA busy_timeout = 0;")
    deadline = monotonic() + _BUSY_TIMEOUT_MS / 1000
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            break
        except sqlite3.OperationalError as exc:
            # Python 3.10 lacks sqlite_errorname.
            name = getattr(exc, "sqlite_errorname", None)
            if not (
                (name is not None and name.startswith("SQLITE_BUSY"))
                or (name is None and str(exc) == "database is locked")
            ):
                raise
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise
            sleep(min(0.01, remaining))
    conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS};")


def _connect_configured(db_path: Path) -> sqlite3.Connection:
    """Connection for reading and writing cache rows.

    WAL lets readers proceed while a writer is active; ``synchronous=NORMAL``
    is the WAL-safe setting that trims fsyncs so a write transaction releases
    its lock sooner; ``foreign_keys=ON`` makes deleting a concept cascade to
    its links.
    """
    conn = _connect(db_path)
    try:
        _enable_wal(conn)
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
    except BaseException:
        conn.close()
        raise
    return conn


def _classify_snapshot(conn: sqlite3.Connection) -> tuple[CacheSchemaState, int]:
    conn.execute("BEGIN;")
    try:
        state, found = _classify(conn)
        conn.execute("COMMIT;")
        return state, found
    except BaseException:
        _rollback_quietly(conn)
        raise


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK;")
    except sqlite3.Error:
        pass


@contextlib.contextmanager
def _write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE TRANSACTION;")
    try:
        yield conn
        conn.execute("COMMIT;")
    except BaseException:
        _rollback_quietly(conn)
        raise


_VERSION_ZERO_MARKERS: Final = frozenset({"concepts", "concept_fts"})


def _classify(conn: sqlite3.Connection) -> tuple[CacheSchemaState, int]:
    version = conn.execute("PRAGMA user_version;").fetchone()[0]
    if version > CURRENT_SCHEMA_VERSION:
        return CacheSchemaState.UNSUPPORTED_NEWER, version
    if version == CURRENT_SCHEMA_VERSION:
        return CacheSchemaState.CURRENT, version
    if version > 0:
        return CacheSchemaState.OUTDATED, version
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table';")
    }
    if tables & _VERSION_ZERO_MARKERS:
        return CacheSchemaState.OUTDATED, 0
    return CacheSchemaState.UNINITIALIZED, 0


def _prior_stable_id(stored: str, frontmatter: str, field: str) -> str | None:
    """Only carry forward IDs that match the currently configured field."""
    try:
        cached = json.loads(frontmatter)
    except json.JSONDecodeError:
        return None  # Unreadable cached frontmatter is a cache miss.
    if not isinstance(cached, dict) or cached.get(field) is None:
        return None
    current = str(cached[field]).strip()
    if current == stored:
        return current
    # A cold v2 scan used str(datetime) but froze the timestamp as ISO text.
    try:
        timestamp = datetime.fromisoformat(stored)
    except ValueError:
        return None
    return (
        current
        if str(timestamp) == stored and timestamp.isoformat() == current
        else None
    )


def _seed_stable_paths(conn: sqlite3.Connection, field: str) -> None:
    """Save unambiguous observations before the first scan can prune them."""
    paths: dict[str, str | None] = {}
    for stored, path, frontmatter in conn.execute(
        "SELECT stable_id, path, frontmatter FROM concepts WHERE stable_id IS NOT NULL"
    ):
        stable_id = _prior_stable_id(stored, frontmatter, field)
        if stable_id is not None:
            paths[stable_id] = None if stable_id in paths else path
    conn.executemany(
        "INSERT INTO stable_id_paths (field, stable_id, path, is_last_known) VALUES (?, ?, ?, 1)",
        ((field, uid, path) for uid, path in paths.items() if path is not None),
    )


def _upgrade_locked(
    db_path: Path, *, migrate_outdated: bool, stable_id_field: str | None = None
) -> tuple[int, ...]:
    conn = _connect_configured(db_path)
    try:
        with _write_transaction(conn):
            state, found = _classify(conn)
            if state is CacheSchemaState.CURRENT:
                return ()
            if state is CacheSchemaState.UNINITIALIZED or (
                state is CacheSchemaState.OUTDATED and migrate_outdated
            ):
                applied = _apply_migrations(conn, found)
                if stable_id_field is not None and 4 in applied:
                    _seed_stable_paths(conn, stable_id_field)
                return applied
            raise CacheSchemaError(_refusal(db_path, state, found))
    finally:
        conn.close()


def _apply_migrations(conn: sqlite3.Connection, from_version: int) -> tuple[int, ...]:
    targets = tuple(range(from_version + 1, CURRENT_SCHEMA_VERSION + 1))
    for target in targets:
        MIGRATIONS[target - 1](conn)
        conn.execute(f"PRAGMA user_version = {target};")
    return targets
