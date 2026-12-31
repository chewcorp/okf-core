"""Command-line interface for okf-core."""

from __future__ import annotations

import datetime
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, cast

import click

from okf_core import (
    DEFAULT_LINK_SUGGESTION_HEADING,
    DEFAULT_LINK_SUGGESTION_HEADING_LEVEL,
    BundleConfig,
    BundleWriteSafetyProblem,
    CacheMigrationError,
    CacheSchemaStatus,
    ConceptManifestEntry,
    ConceptPathError,
    ConfigError,
    DocumentChangeError,
    GraphReportError,
    ManifestProblem,
    ProfileConfig,
    SearchConfigError,
    TaxonomyConfig,
    __version__,
    apply_document_change,
    apply_link_suggestions,
    backlinks_to,
    build_bundle_graph,
    build_context_pack,
    concept_directories,
    concept_id_to_path,
    find_similar_concepts,
    find_unlinked_mentions,
    generate_index,
    link_suggestion_href,
    links_from,
    list_concepts,
    load_config,
    migrate_cache,
    neighborhood,
    parse_concept_document,
    plan_cache_migration,
    plan_document_change_from_reader,
    run_graph_report,
    scan_bundle,
    search_concepts,
    select_link_suggestions,
    serialize_concept_document,
    validate_bundle,
)
from okf_core.index import render_root_index_preserving_frontmatter
from okf_core.logs import log_append, plan_log_append
from okf_core.moves import move_concept, plan_move_concept
from okf_core.orientation import ORIENTATION_GUIDE, id_history_notice, plugin_notice
from okf_core.patching import (
    plan_source_upsert,
    plan_stamp_generated,
    plan_stamp_stale_after,
    plan_stamp_status,
    plan_stamp_verified,
    source_upsert,
    stamp_generated,
    stamp_stale_after,
    stamp_status,
    stamp_verified,
)
from okf_core.pull import PullError, pull_bundle
from okf_core.repair import plan_graph_repair, repair_graph
from okf_core.serve import ServeError, create_server, serve_until_stopped
from okf_core.write_safety import check_bundle_write_safety, pulled_bundle_problem


class _Encoder(json.JSONEncoder):
    def default(self, obj: Any) -> Any:
        if isinstance(obj, Mapping):
            return dict(obj)
        if isinstance(obj, (set, frozenset)):
            return sorted(obj, key=str)
        if isinstance(obj, (datetime.date, datetime.datetime)):
            return obj.isoformat()
        return super().default(obj)


def _load(
    config_path: str | None, bundle_name: str, *, writing: bool = False
) -> tuple[Any, Any]:
    cfg = load_config(config_path=config_path)
    if bundle_name not in cfg.bundles:
        available = ", ".join(cfg.bundles) or "(none)"
        click.echo(
            f"Bundle {bundle_name!r} not found. Available: {available}",
            err=True,
        )
        sys.exit(2)
    bundle = cfg.bundles[bundle_name]
    if writing:
        problem = pulled_bundle_problem(bundle.bundle_root, bundle.sourced_roots)
        if problem:
            raise click.ClickException(problem.message)
    return cfg, bundle


def _reserved_files_in_directory(directory: Path, bundle: Any) -> list[dict[str, str]]:
    """Return reserved regular files directly under ``directory`` for CLI diagnostics."""
    reserved_filenames = {filename.casefold() for filename in bundle.reserved_filenames}
    if not reserved_filenames or not directory.is_dir():
        return []

    excluded = []
    for child in sorted(directory.iterdir(), key=lambda p: p.name.casefold()):
        if child.is_file() and child.name.casefold() in reserved_filenames:
            excluded.append({"path": str(child), "filename": child.name})
    return excluded


def _index_one_directory(
    d: Path,
    *,
    bundle: BundleConfig,
    concepts_by_parent: dict[Path, list[ConceptManifestEntry]],
    concept_dirs: set[Path],
    problems_resolved: list[tuple[Path, ManifestProblem]],
    profile_cfg: ProfileConfig | None,
    project_taxonomy: TaxonomyConfig | None,
    force: bool,
) -> dict[str, Any]:
    """Generate and write ``index.md`` for a single directory ``d``.

    Returns the JSON-serializable result dict for ``d`` (``path``, ``entries``,
    ``problems``, ``scan_problems``, ``excluded_reserved_files``,
    ``write_conflict``). ``write_conflict`` is ``None`` when the write
    succeeded and a message string when a concurrent change (or a failure
    while installing the new content) was caught while writing -- the
    directory's ``index.md`` is left unchanged in that case. When
    ``write_conflict`` is set, ``entries`` is reported as ``0`` rather than
    the count from the generated-but-discarded body, since nothing was
    actually written. Callers own all CLI echoing and exit-code decisions.
    """
    direct_entries = concepts_by_parent.get(d, [])
    subdirs = sorted(child for child in concept_dirs if child.parent == d)

    scan_problems_in_dir = []
    for resolved_p_path, p in problems_resolved:
        try:
            resolved_p_path.relative_to(d)
            scan_problems_in_dir.append(p)
        except ValueError:
            pass

    excluded_reserved_files = _reserved_files_in_directory(d, bundle)

    generated = generate_index(
        d,
        direct_entries,
        subdirs,
        directory_metadata_file=bundle.directory_metadata_file,
        profile=profile_cfg,
        project_taxonomy=project_taxonomy,
    )

    skipped_entries = sum(1 for p in generated.problems if p.concept_id)
    entries_written = len(direct_entries) - skipped_entries

    index_path = d / "index.md"
    index_path.parent.mkdir(parents=True, exist_ok=True)

    def _proposed_index(_resolved_path: Path, original_content: str) -> str:
        return render_root_index_preserving_frontmatter(
            generated.body,
            bundle,
            d,
            original_content,
            force=force,
        )

    write_conflict: str | None = None
    try:
        plan = plan_document_change_from_reader(
            bundle, index_path, _proposed_index, allow_missing=True
        )
        apply_document_change(bundle, plan)
    except DocumentChangeError as exc:
        # Catch the base class, not an enumerated subset: a target replaced
        # by a symlink between the earlier informational scan and this
        # planning call surfaces as DocumentChangePlanningError, which must
        # be reported the same clean way as a conflict or apply failure
        # rather than propagating as an uncaught traceback.
        write_conflict = str(exc)

    # entries_written above counts candidates in the generated-but-possibly-
    # discarded body. When the write was refused, that body never reached
    # disk, so reporting entries_written here would claim entries were
    # written when they were not; report 0 instead.
    reported_entries = 0 if write_conflict is not None else entries_written

    return {
        "path": str(index_path),
        "entries": reported_entries,
        "problems": [
            {"concept_id": p.concept_id, "message": p.message}
            for p in generated.problems
        ],
        "scan_problems": [
            {"path": str(p.path), "kind": p.kind, "message": p.message}
            for p in scan_problems_in_dir
        ],
        "excluded_reserved_files": excluded_reserved_files,
        "write_conflict": write_conflict,
    }


def _index_result_has_problems(dir_result: dict[str, Any]) -> bool:
    """Return whether a single directory's index result should fail the command."""

    return bool(
        dir_result["problems"]
        or dir_result["scan_problems"]
        or dir_result["write_conflict"]
    )


def _echo_index_result(
    bundle: BundleConfig,
    d: Path,
    dir_result: dict[str, Any],
    *,
    recurse: bool,
) -> None:
    """Echo the per-directory status line(s) for one ``_index_one_directory`` result."""

    if recurse:
        rel_path = d.relative_to(bundle.bundle_root).as_posix()
        d_str = f" at {rel_path!r}" if rel_path and rel_path != "." else ""
    else:
        d_str = ""

    if dir_result["write_conflict"]:
        # A conflict means index.md was NOT written -- echo only the conflict
        # (plus an explicit "not written" note), never the success-style
        # "Wrote index.md" line below, which would contradict it.
        click.echo(dir_result["write_conflict"], err=True)
        click.echo(
            f"index.md for bundle {bundle.name!r}{d_str} was not written "
            f"due to the conflict above; the existing file is left unchanged.",
            err=True,
        )
        return

    entries_written = dir_result["entries"]
    click.echo(
        f"Wrote index.md for bundle {bundle.name!r}{d_str}: "
        f"{entries_written} entries, {len(dir_result['problems'])} problems, "
        f"{len(dir_result['scan_problems'])} scan errors",
        err=True,
    )

    excluded_reserved_files = dir_result["excluded_reserved_files"]
    if entries_written == 0 and excluded_reserved_files:
        filenames = ", ".join(item["filename"] for item in excluded_reserved_files)
        click.echo(
            "No index entries were written; "
            f"{len(excluded_reserved_files)} file(s) in the target directory "
            f"were excluded by reserved_filenames: {filenames}",
            err=True,
        )


class _OkfCommand(click.Command):
    """Show the installed-plugin warning on demand, including subcommand help."""

    def format_epilog(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        super().format_epilog(ctx, formatter)
        if self.name == "graph-repair" and (
            notice := id_history_notice(
                ctx.params.get("config_path"), ctx.params.get("bundle_name", "default")
            )
        ):
            formatter.write_paragraph()
            with formatter.indentation():
                formatter.write_text(notice)
        if notice := plugin_notice():
            formatter.write_paragraph()
            with formatter.indentation():
                formatter.write_text(notice)


class _OkfGroup(click.Group, _OkfCommand):
    """Report configuration failures during loading or later hook setup."""

    command_class = _OkfCommand

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except ConfigError as exc:
            click.echo(f"Configuration error: {exc}", err=True)
            ctx.exit(2)


@click.group(cls=_OkfGroup)
@click.version_option(version=__version__)
def cli() -> None:
    """okf-core command-line tools for Open Knowledge Format bundles.

    Use trusted configs only. Bundle plugins run Python code during scans,
    searches, graph builds and repairs.
    """


@cli.command()
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--quiet",
    "-q",
    is_flag=True,
    help="Suppress command output and summary (does not suppress configuration/load errors).",
)
def scan(config_path: str | None, bundle_name: str, quiet: bool) -> None:
    """Scan a bundle and emit a JSON manifest.

    With okf_cache_dir and stable_id_field set, scans retain paths for
    stable IDs in the cache even after a concept moves or disappears.

    ``cache_problems`` in the output reports a configured SQLite cache that was
    skipped (for example one that needs ``okf migrate-db``); the scan still
    reads every document from disk, so this never affects the exit code.
    """
    _, bundle = _load(config_path, bundle_name)
    manifest = scan_bundle(bundle)
    if not quiet:
        result = {
            "bundle": bundle.name,
            "concepts": [
                {
                    "concept_id": c.concept_id,
                    "path": str(c.path),
                    "size": c.size,
                    "sha256": c.sha256,
                    "frontmatter": c.frontmatter,
                }
                for c in manifest.concepts
            ],
            "problems": [
                {"path": str(p.path), "kind": p.kind, "message": p.message}
                for p in manifest.problems
            ],
            "cache_problems": [_cache_problem_dict(p) for p in manifest.cache_problems],
        }
        click.echo(json.dumps(result, cls=_Encoder, indent=2))
        click.echo(
            f"Scanned bundle {bundle.name!r}: {len(manifest.concepts)} concepts, "
            f"{len(manifest.problems)} problems",
            err=True,
        )
        _echo_cache_problems(bundle.name, manifest.cache_problems)
    if quiet and manifest.problems:
        sys.exit(1)


@cli.command()
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--quiet",
    "-q",
    is_flag=True,
    help="Suppress command output and summary (does not suppress configuration/load errors).",
)
def validate(config_path: str | None, bundle_name: str, quiet: bool) -> None:
    """Validate a bundle.

    Checks every concept document against the configured profile, every
    concept-bearing directory's committed index.md for drift against a fresh
    regeneration (advisory warnings only; never affects the exit code), and
    every existing log.md matching the bundle's include globs and not excluded
    for OKF v0.3 §9: no frontmatter, ISO 8601 YYYY-MM-DD date headings, and
    newest-first section order (errors). A leading thematic break before a
    heading is not frontmatter unless a key-shaped line appears before the
    next --- delimiter. When present, the v0.2
    fields `sources`, `generated`, `verified`, `status`, and `stale_after`
    are checked for malformed values (errors). Actor strings outside the
    `scheme:id` and `<producer>/<version>` conventions, unknown status
    strings, unmatched footnotes, missing `generated.at`, and a verification
    event missing `by` or `at` are warnings. A date-only timestamp is valid
    (the start of that day in UTC).
    Emits findings as JSON unless quiet is True.
    """
    cfg, bundle = _load(config_path, bundle_name)
    findings = validate_bundle(bundle, cfg)
    error_count = 0
    if quiet:
        for path_findings in findings.values():
            for f in path_findings:
                if f.severity == "error":
                    error_count += 1
    else:
        warning_count = 0
        findings_dict: dict[str, list[dict[str, Any]]] = {}
        for path, path_findings in findings.items():
            findings_dict[str(path)] = [
                {
                    "severity": f.severity,
                    "message": f.message,
                    "field": f.field,
                    "line": f.line,
                }
                for f in path_findings
            ]
            for f in path_findings:
                if f.severity == "error":
                    error_count += 1
                else:
                    warning_count += 1
        result: dict[str, Any] = {"bundle": bundle.name, "findings": findings_dict}
        click.echo(json.dumps(result, cls=_Encoder, indent=2))
        click.echo(
            f"Validated bundle {bundle.name!r}: {error_count} errors, {warning_count} warnings",
            err=True,
        )
    if error_count:
        sys.exit(1)


@cli.command("list-concepts")
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--with-graph-counts",
    is_flag=True,
    help="Include graph metrics: inbound/outbound link counts, PageRank scores, and orphan summary.",
)
@click.option(
    "--with-content",
    is_flag=True,
    help="Include raw Markdown body of valid concepts (with YAML frontmatter stripped).",
)
def list_concepts_cmd(
    config_path: str | None,
    bundle_name: str,
    with_graph_counts: bool,
    with_content: bool,
) -> None:
    """List addressable concepts for seed discovery.

    ``cache_problems`` in the output reports a configured SQLite cache that was
    skipped (see ``okf scan``); it never affects the exit code.
    """
    _, bundle = _load(config_path, bundle_name)
    manifest = scan_bundle(bundle)
    graph = build_bundle_graph(bundle, manifest=manifest) if with_graph_counts else None
    listing = list_concepts(
        bundle, manifest=manifest, graph=graph, with_content=with_content
    )
    cache_problems = (
        graph.cache_problems if graph is not None else manifest.cache_problems
    )

    result = {
        "bundle": listing.bundle_name,
        "concepts": [_concept_listing_dict(concept) for concept in listing.concepts],
        "problems": [_listing_problem_dict(problem) for problem in listing.problems],
        "orphans": list(listing.orphans),
        "cache_problems": [_cache_problem_dict(p) for p in cache_problems],
    }
    click.echo(json.dumps(result, cls=_Encoder, indent=2))
    orphan_info = f", {len(listing.orphans)} orphans" if with_graph_counts else ""
    click.echo(
        f"Listed bundle {bundle.name!r}: {len(listing.concepts)} concepts, "
        f"{len(listing.problems)} problems{orphan_info}",
        err=True,
    )
    _echo_cache_problems(bundle.name, cache_problems)


@cli.command("search")
@click.argument("query")
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--limit",
    default=10,
    show_default=True,
    type=click.IntRange(min=0),
    metavar="N",
    help="Maximum number of results to return.",
)
@click.option(
    "--no-refresh",
    is_flag=True,
    help="Search only the current FTS index, skipping scans and search plugins.",
)
def search_cmd(
    query: str,
    config_path: str | None,
    bundle_name: str,
    limit: int,
    no_refresh: bool,
) -> None:
    """Search bundle concepts using a plugin or SQLite FTS5."""
    _, bundle = _load(config_path, bundle_name)
    try:
        search_results = search_concepts(
            bundle,
            query,
            limit=limit,
            refresh=not no_refresh,
        )
    except SearchConfigError as exc:
        click.echo(f"Search configuration error: {exc}", err=True)
        sys.exit(2)

    result = {
        "bundle": search_results.bundle_name,
        "query": search_results.query,
        "results": [
            _search_result_dict(search_result)
            for search_result in search_results.results
        ],
        "problems": [
            _listing_problem_dict(problem) for problem in search_results.problems
        ],
    }
    click.echo(json.dumps(result, cls=_Encoder, indent=2))
    click.echo(
        f"Searched bundle {bundle.name!r}: {len(search_results.results)} results, "
        f"{len(search_results.problems)} problems",
        err=True,
    )


@cli.command("similar")
@click.argument("concept_ids", nargs=-1, required=True, metavar="CONCEPT_ID...")
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def similar_cmd(
    concept_ids: tuple[str, ...],
    config_path: str | None,
    bundle_name: str,
    as_json: bool,
) -> None:
    """Show up to three unlinked lexical neighbours per concept (no note edits).

    Requires bundle-level okf_cache_dir; refreshes the shared search index.
    """
    _, bundle = _load(config_path, bundle_name)
    try:
        similar = find_similar_concepts(bundle, concept_ids)
    except SearchConfigError as exc:
        click.echo(f"Search configuration error: {exc}", err=True)
        sys.exit(2)
    if as_json:
        click.echo(
            json.dumps(
                {
                    "bundle": bundle.name,
                    "results": [
                        {
                            "concept": result.concept_id,
                            "neighbours": [
                                {
                                    "concept_id": neighbour.concept_id,
                                    "path": neighbour.path.relative_to(
                                        bundle.bundle_root
                                    ).as_posix(),
                                    "score": neighbour.score,
                                }
                                for neighbour in result.neighbours
                            ],
                        }
                        for result in similar.results
                    ],
                    "problems": [
                        _listing_problem_dict(problem) for problem in similar.problems
                    ],
                },
                cls=_Encoder,
                indent=2,
            )
        )
    else:
        for result in similar.results:
            click.echo(result.concept_id)
            for neighbour in result.neighbours:
                path = neighbour.path.relative_to(bundle.bundle_root).as_posix()
                click.echo(f"  {path}  {neighbour.score}")
        for problem in similar.problems:
            click.echo(f"{problem.concept_id}: {problem.message}", err=True)


def _parse_select_pairs(raw_pairs: tuple[str, ...]) -> list[tuple[str, str]]:
    """Parse repeatable ``--select SOURCE_ID:TARGET_ID`` values.

    Exits ``2`` (usage error) on a value with no ``:`` separator, or an
    empty source/target half, rather than silently matching nothing.
    """
    pairs: list[tuple[str, str]] = []
    for raw in raw_pairs:
        source_id, sep, target_id = raw.partition(":")
        if not sep or not source_id or not target_id:
            click.echo(
                f"Invalid --select value {raw!r}: expected SOURCE_ID:TARGET_ID",
                err=True,
            )
            sys.exit(2)
        pairs.append((source_id, target_id))
    return pairs


@cli.command("unlinked-mentions")
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--no-refresh",
    is_flag=True,
    help="Use the current FTS index without scanning and refreshing first.",
)
@click.option(
    "--apply",
    "apply_selected",
    is_flag=True,
    help=(
        "Write selected suggestions into their source concept's body as "
        "inline Markdown links, instead of only listing them."
    ),
)
@click.option(
    "--select",
    "select_pairs",
    multiple=True,
    metavar="SOURCE_ID:TARGET_ID",
    help=(
        "With --apply, restrict which discovered suggestion to write, by "
        "its source and target concept ID; repeatable. Omit to apply "
        "every discovered suggestion."
    ),
)
@click.option(
    "--heading",
    default=DEFAULT_LINK_SUGGESTION_HEADING,
    show_default=True,
    metavar="TEXT",
    help="With --apply, the section heading applied suggestions are appended under.",
)
@click.option(
    "--heading-level",
    type=int,
    default=DEFAULT_LINK_SUGGESTION_HEADING_LEVEL,
    show_default=True,
    metavar="N",
    help="With --apply, the heading level (1-6) for --heading.",
)
def unlinked_mentions_cmd(
    config_path: str | None,
    bundle_name: str,
    no_refresh: bool,
    apply_selected: bool,
    select_pairs: tuple[str, ...],
    heading: str,
    heading_level: int,
) -> None:
    """Find visible concept-title mentions without Markdown links.

    By default this only lists discovered suggestions (read-only, unchanged
    from before --apply existed). Pass --apply to write selected
    suggestions into their source concept's body as inline Markdown links,
    appended (as a bulleted list) under --heading at --heading-level
    (default `## See also`) -- one or more --select SOURCE_ID:TARGET_ID
    restricts which discovered suggestions are written; omitting --select
    applies every discovered suggestion. Re-applying an already-written
    suggestion is a no-op: a link to the same target already present in the
    section is never duplicated.

    Pulled bundles are read-only. Make changes upstream.
    """
    _, bundle = _load(config_path, bundle_name, writing=apply_selected)
    try:
        mentions = find_unlinked_mentions(bundle, refresh=not no_refresh)
    except SearchConfigError as exc:
        click.echo(f"Unlinked mention configuration error: {exc}", err=True)
        sys.exit(2)

    if not apply_selected:
        result = {
            "bundle": bundle.name,
            "suggestions": [
                _link_suggestion_dict(suggestion) for suggestion in mentions.suggestions
            ],
            "problems": [_graph_problem_dict(problem) for problem in mentions.problems],
        }
        click.echo(json.dumps(result, cls=_Encoder, indent=2))
        click.echo(
            f"Found {len(mentions.suggestions)} unlinked mention suggestion(s) "
            f"in bundle {bundle.name!r}, {len(mentions.problems)} problems",
            err=True,
        )
        return

    pairs = _parse_select_pairs(select_pairs) if select_pairs else None
    selection = select_link_suggestions(mentions.suggestions, pairs)
    if selection.unmatched_pairs:
        unmatched = ", ".join(f"{s}:{t}" for s, t in selection.unmatched_pairs)
        click.echo(
            f"--select pair(s) not found among discovered suggestions: {unmatched}",
            err=True,
        )
        sys.exit(2)

    try:
        applied = apply_link_suggestions(
            bundle, selection.selected, heading=heading, level=heading_level
        )
    except DocumentChangeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    output = {
        "bundle": bundle.name,
        "applied_suggestions": [
            _link_suggestion_dict(s) for s in applied.applied_suggestions
        ],
        "updated_files": [str(path) for path in applied.updated_files],
        "problems": [_graph_problem_dict(problem) for problem in mentions.problems],
    }
    click.echo(json.dumps(output, cls=_Encoder, indent=2))
    click.echo(
        f"{len(applied.applied_suggestions)} link suggestion(s) selected in bundle "
        f"{bundle.name!r}: {len(applied.updated_files)} file(s) updated",
        err=True,
    )


def _parse_frontmatter_filters(
    _ctx: click.Context, param: click.Parameter, values: tuple[str, ...]
) -> tuple[tuple[str, str], ...]:
    pairs = []
    for raw in values:
        key, sep, value = raw.partition("=")
        if not sep or not key.strip():
            raise click.BadParameter(
                f"expected KEY=VALUE, got {raw!r}", param_hint=f"--{param.name}"
            )
        pairs.append((key.strip(), value.strip()))
    return tuple(pairs)


@cli.command("context")
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--seed",
    "seed_concept_ids",
    multiple=True,
    required=True,
    metavar="CONCEPT_ID",
    help="Seed concept ID. Repeat for multiple seeds.",
)
@click.option(
    "--depth",
    default=1,
    show_default=True,
    type=click.IntRange(min=0),
    metavar="N",
    help="Graph expansion depth.",
)
@click.option(
    "--direction",
    default="both",
    show_default=True,
    type=click.Choice(["outbound", "inbound", "both"]),
    help="Graph edge direction to follow.",
)
@click.option(
    "--budget-chars",
    default=None,
    type=click.IntRange(min=0),
    metavar="N",
    help="Approximate character budget for included content.",
)
@click.option(
    "--where",
    "where",
    multiple=True,
    callback=_parse_frontmatter_filters,
    metavar="KEY=VALUE",
    help="Keep only graph-expanded concepts whose frontmatter KEY equals VALUE "
    "(any item, for a list). Repeat to require all. Seeds are always kept.",
)
@click.option(
    "--exclude",
    "exclude",
    multiple=True,
    callback=_parse_frontmatter_filters,
    metavar="KEY=VALUE",
    help="Drop graph-expanded concepts whose frontmatter KEY equals VALUE. "
    "Repeat to drop any match. Seeds are always kept.",
)
@click.option(
    "--skip-section",
    "skip_sections",
    multiple=True,
    metavar="NAME",
    help="Skip links under a level-2 heading with this exact text during expansion. Repeat to skip multiple sections.",
)
def context_cmd(
    config_path: str | None,
    bundle_name: str,
    seed_concept_ids: tuple[str, ...],
    depth: int,
    direction: str,
    budget_chars: int | None,
    where: tuple[tuple[str, str], ...],
    exclude: tuple[tuple[str, str], ...],
    skip_sections: tuple[str, ...],
) -> None:
    """Build a deterministic context pack from seed concept IDs.

    ``cache_problems`` in the output reports a configured SQLite cache that was
    skipped (see ``okf scan``); unlike ``problems`` it never affects the exit
    code. ``broken-link`` problems, and ``parse-error`` problems for linked
    (non-seed) files, are reported in ``problems`` but also never affect
    the exit code, so every bundle keeps the exit status it had before
    those reports existed. Unknown seeds, read errors, and a seed that
    cannot be parsed still exit 1.
    """
    _, bundle = _load(config_path, bundle_name)
    pack = build_context_pack(
        bundle,
        seed_concept_ids,
        depth=depth,
        direction=cast(Literal["outbound", "inbound", "both"], direction),
        budget_chars=budget_chars,
        where=where,
        exclude=exclude,
        skip_sections=skip_sections,
    )

    result = {
        "bundle": pack.bundle_name,
        "seeds": list(pack.seeds),
        "entries": [_context_entry_dict(entry) for entry in pack.entries],
        "omitted_concept_ids": list(pack.omitted_concept_ids),
        "filtered_concept_ids": list(pack.filtered_concept_ids),
        "problems": [_context_problem_dict(problem) for problem in pack.problems],
        "cache_problems": [_cache_problem_dict(p) for p in pack.cache_problems],
    }
    click.echo(json.dumps(result, cls=_Encoder, indent=2))
    click.echo(
        f"Built context pack for bundle {bundle.name!r}: "
        f"{len(pack.entries)} entries, {len(pack.omitted_concept_ids)} omitted, "
        f"{len(pack.filtered_concept_ids)} filtered, {len(pack.problems)} problems",
        err=True,
    )
    _echo_cache_problems(bundle.name, pack.cache_problems)
    if _context_pack_should_fail(pack.problems, seed_concept_ids):
        sys.exit(1)


def _context_pack_should_fail(problems: Any, seed_concept_ids: Any) -> bool:
    """Keep the pre-report exit status: only problems that already failed
    before broken-link / linked parse-error reporting count. Those are
    every kind except ``broken-link``, plus a ``parse-error`` whose
    concept is one of the requested seeds (previously an unknown seed)."""
    seeds = set(seed_concept_ids)
    for problem in problems:
        if problem.kind == "broken-link":
            continue
        if problem.kind == "parse-error" and problem.concept_id not in seeds:
            continue
        return True
    return False


@cli.command("graph")
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--concept",
    "concept_id",
    default=None,
    metavar="CONCEPT_ID",
    help="Emit graph details for one concept.",
)
@click.option(
    "--depth",
    "depth",
    default=1,
    show_default=True,
    type=click.IntRange(min=0),
    metavar="N",
    help="Neighborhood depth when --concept is used.",
)
@click.option(
    "--broken",
    "broken_only",
    is_flag=True,
    help="Emit only broken internal concept links.",
)
def graph_cmd(
    config_path: str | None,
    bundle_name: str,
    concept_id: str | None,
    depth: int,
    broken_only: bool,
) -> None:
    """Inspect Markdown links and graph traversal for a bundle.

    ``cache_problems`` in the output reports a configured SQLite cache that was
    skipped (see ``okf scan``); it never affects the exit code.
    """
    _, bundle = _load(config_path, bundle_name)
    graph = build_bundle_graph(bundle)
    concept_ids = {concept.concept_id for concept in graph.concepts}

    if concept_id is not None and concept_id not in concept_ids:
        click.echo(
            f"Concept {concept_id!r} not found in bundle {bundle.name!r}", err=True
        )
        sys.exit(2)

    if broken_only:
        result: dict[str, Any] = {
            "bundle": bundle.name,
            "broken_links": [_link_dict(link) for link in graph.broken_links],
            "problems": [_graph_problem_dict(problem) for problem in graph.problems],
        }
    elif concept_id is not None:
        result = {
            "bundle": bundle.name,
            "concept_id": concept_id,
            "outbound_links": [
                _link_dict(link) for link in links_from(graph, concept_id)
            ],
            "backlinks": [_link_dict(link) for link in backlinks_to(graph, concept_id)],
            "neighborhood": list(neighborhood(graph, concept_id, depth)),
            "broken_links": [
                _link_dict(link)
                for link in graph.broken_links
                if link.source_concept_id == concept_id
            ],
            "problems": [_graph_problem_dict(problem) for problem in graph.problems],
        }
    else:
        result = {
            "bundle": bundle.name,
            "concepts": [concept.concept_id for concept in graph.concepts],
            "links": [_link_dict(link) for link in graph.links],
            "broken_links": [_link_dict(link) for link in graph.broken_links],
            "problems": [_graph_problem_dict(problem) for problem in graph.problems],
        }
    result["cache_problems"] = [_cache_problem_dict(p) for p in graph.cache_problems]
    click.echo(json.dumps(result, cls=_Encoder, indent=2))
    click.echo(
        f"Built graph for bundle {bundle.name!r}: {len(graph.concepts)} concepts, "
        f"{len(graph.links)} links, {len(graph.broken_links)} broken",
        err=True,
    )
    _echo_cache_problems(bundle.name, graph.cache_problems)


@cli.command("graph-report")
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_names",
    multiple=True,
    metavar="NAME",
    help="Named bundle from config (repeatable; default: all configured bundles).",
)
@click.option(
    "--output",
    "output_dir",
    default=None,
    metavar="DIR",
    help=(
        "Output directory (default: <project-root>/wiki-graph-out, gitignored). "
        "Writes SUMMARY.md plus <slug>/GRAPH_REPORT.md and graph.json. "
        "A relative path is resolved from the current working directory."
    ),
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Print a compact run-result JSON object on stdout.",
)
def graph_report_cmd(
    config_path: str | None,
    bundle_names: tuple[str, ...],
    output_dir: str | None,
    as_json: bool,
) -> None:
    """Write generated graph diagnostics and a selected-only SUMMARY.md rollup.

    Default output is the gitignored <project-root>/wiki-graph-out/ tree:
    SUMMARY.md plus <slug>/GRAPH_REPORT.md and graph.json. Signals are
    diagnostics, not quotas. Never writes wiki notes and never merges
    bundles; the README graph-report section lists the full guardrails
    and deferred follow-ups.

    Every write and unlink resolves the final file path and refuses unless
    it is a strict descendant of the output directory and not equal to or
    inside a configured bundle root or fleeting/. A leftover SUMMARY.md or
    <slug>/GRAPH_REPORT.md symlink into a bundle is therefore refused
    rather than followed. Keep report output outside pulled copies.
    """
    cfg = load_config(config_path=config_path)

    try:
        result = run_graph_report(
            cfg,
            bundle_names=bundle_names or None,
            output_dir=Path(output_dir) if output_dir is not None else None,
        )
    except GraphReportError as exc:
        click.echo(str(exc), err=True)
        sys.exit(2)

    if as_json:
        click.echo(
            json.dumps(_graph_report_run_dict(result), cls=_Encoder, sort_keys=True)
        )
    else:
        click.echo(
            f"Wrote graph report for {len(result.selected_bundle_names)} bundle(s) "
            f"({len(result.rows)} ok, {len(result.problems)} failed)",
            err=True,
        )
    if result.problems:
        sys.exit(1)


def _graph_report_run_dict(result: Any) -> dict[str, Any]:
    return {
        "selected_bundle_names": list(result.selected_bundle_names),
        "is_subset": result.is_subset,
        "rows": [_graph_summary_row_dict(row) for row in result.rows],
        "written_paths": [str(path) for path in result.written_paths],
        "problems": [
            {
                "bundle_name": problem.bundle_name,
                "kind": problem.kind,
                "message": problem.message,
            }
            for problem in result.problems
        ],
    }


def _graph_summary_row_dict(row: Any) -> dict[str, Any]:
    return {
        "bundle": row.bundle,
        "concepts": row.concepts,
        "unique_links": row.unique_links,
        "components": row.components,
        "largest_component_coverage": row.largest_component_coverage,
        "orphans": row.orphans,
        "percent_zero_inbound": row.percent_zero_inbound,
        "percent_zero_outbound": row.percent_zero_outbound,
        "broken_links_and_problems": row.broken_links_and_problems,
        "top_central_concept": row.top_central_concept,
        "articulation_point_count": row.articulation_point_count,
    }


@cli.command("stable-id")
@click.argument("concept_id", required=False, default=None)
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Generate a new stable ID even if one already exists.",
)
@click.option(
    "--write",
    is_flag=True,
    help="Write the generated stable ID back to the document frontmatter.",
)
def stable_id_cmd(
    concept_id: str | None,
    config_path: str | None,
    bundle_name: str,
    force: bool,
    write: bool,
) -> None:
    """Retrieve, generate, or write a stable ID for a concept.

    Existing IDs remain readable with --write. Make changes upstream for pulled bundles.
    """
    import uuid

    if concept_id is None:
        if write:
            raise click.UsageError("Cannot specify --write without a CONCEPT_ID")
        if force:
            raise click.UsageError("Cannot specify --force without a CONCEPT_ID")
        click.echo(str(uuid.uuid4()))
        return

    _, bundle = _load(config_path, bundle_name)

    if bundle.stable_id_field is None:
        click.echo(
            f"stable_id_field is not configured for bundle {bundle.name!r}",
            err=True,
        )
        sys.exit(2)

    try:
        path = concept_id_to_path(concept_id, bundle)
    except ConceptPathError as exc:
        click.echo(str(exc), err=True)
        sys.exit(2)

    if not path.is_file():
        click.echo(f"Concept file not found: {path}", err=True)
        sys.exit(1)

    try:
        content = path.read_bytes().decode("utf-8")
        document = parse_concept_document(content)
    except Exception as exc:  # noqa: BLE001 - CLI error boundary, report and exit
        click.echo(f"Error reading/parsing concept document: {exc}", err=True)
        sys.exit(1)

    existing_id = document.frontmatter.get(bundle.stable_id_field)
    has_valid_id = existing_id is not None and not (
        isinstance(existing_id, str) and not existing_id.strip()
    )

    if has_valid_id and not force:
        click.echo(str(existing_id).strip())
        return

    new_id = str(uuid.uuid4())

    if write:
        stable_id_field = bundle.stable_id_field

        def build_proposed_content(_resolved_path: Path, original_content: str) -> str:
            # Re-parses the plan's own frozen original_content (not the
            # `document` read above, which only informed the has_valid_id
            # check) so a concurrent edit between that read and this one is
            # caught by the plan's hash check instead of silently discarded.
            parsed_document = parse_concept_document(original_content)
            parsed_document.frontmatter[stable_id_field] = new_id
            return serialize_concept_document(parsed_document)

        try:
            plan = plan_document_change_from_reader(
                bundle, path, build_proposed_content
            )
            apply_document_change(bundle, plan)
        except DocumentChangeError as exc:
            # Catch the base class, not an enumerated subset: a target
            # replaced by a symlink between the informational read above and
            # this call's own planning re-resolution of the path surfaces as
            # DocumentChangePlanningError, not DocumentChangeConflictError --
            # it must still exit(1) with a clean message like any other
            # concurrent-mutation race caught here.
            click.echo(str(exc), err=True)
            sys.exit(1)
        click.echo(new_id)
        click.echo(f"Wrote stable ID {new_id} to {path}", err=True)
    else:
        click.echo(new_id)


@cli.command("move")
@click.argument("source")
@click.argument("dest")
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show planned changes without writing anything.",
)
def move_cmd(
    source: str,
    dest: str,
    config_path: str | None,
    bundle_name: str,
    dry_run: bool,
) -> None:
    """Relocate a concept file, rewriting inbound Markdown links across the bundle.

    SOURCE and DEST are concept file paths, not concept IDs: relative to the
    bundle root, or absolute paths that resolve inside it. DEST must be a
    full path ending in a valid concept path; there is no shell-``mv``-style
    "move into a directory" shorthand.

    Pulled bundles are read-only. Make changes upstream.
    """
    _, bundle = _load(config_path, bundle_name, writing=not dry_run)

    try:
        if dry_run:
            prep = plan_move_concept(bundle, source, dest)
            output: dict[str, Any] = {
                "bundle": bundle.name,
                "source": str(prep.file_move_plan.source_path),
                "dest": str(prep.file_move_plan.dest_path),
                "would_move": not prep.file_move_plan.noop,
                "would_update_files": sorted(
                    str(path)
                    for path, plan in prep.link_rewrite_plans.items()
                    if plan.changed
                ),
            }
        else:
            result = move_concept(bundle, source, dest)
            output = {
                "bundle": bundle.name,
                "source": str(result.source_path),
                "dest": str(result.dest_path),
                "moved": result.moved,
                "updated_files": [str(path) for path in result.updated_files],
                "regenerated_indexes": [
                    str(path) for path in result.regenerated_indexes
                ],
            }
    except ConceptPathError as exc:
        click.echo(str(exc), err=True)
        sys.exit(2)
    except DocumentChangeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    click.echo(json.dumps(output, cls=_Encoder, indent=2))
    if dry_run:
        if output["would_move"]:
            click.echo(
                f"Dry run: would move {output['source']} to {output['dest']}; "
                f"would update {len(output['would_update_files'])} referring file(s)",
                err=True,
            )
        else:
            click.echo(
                f"Dry run: source and destination are the same path, nothing to "
                f"do: {output['source']}",
                err=True,
            )
    elif output["moved"]:
        click.echo(
            f"Moved {output['source']} to {output['dest']}; "
            f"updated {len(output['updated_files'])} referring file(s), "
            f"regenerated {len(output['regenerated_indexes'])} index(es)",
            err=True,
        )
    else:
        click.echo(
            f"Source and destination are the same path; nothing to do: "
            f"{output['source']}",
            err=True,
        )


@cli.command("log-append")
@click.argument("content")
@click.option(
    "--date",
    "date_str",
    default=None,
    metavar="YYYY-MM-DD",
    help="Date section to append under (default: today, UTC).",
)
@click.option(
    "--kind",
    default=None,
    metavar="LABEL",
    help="Bold label convention word for the entry (e.g. Update, Creation).",
)
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show the planned entry without writing anything.",
)
def log_append_cmd(
    content: str,
    date_str: str | None,
    kind: str | None,
    config_path: str | None,
    bundle_name: str,
    dry_run: bool,
) -> None:
    """Append one agent-supplied entry to the bundle-root log.md.

    CONTENT is the entry's prose; the library locates or creates the
    correct date section, preserves reverse chronology, and leaves every
    other entry untouched -- the caller never reads or parses log.md
    itself. Unlike `okf move`'s log entries, appended entries are never
    deduplicated: repeating the same CONTENT records it again.

    Pulled bundles are read-only. Make changes upstream.
    """
    _, bundle = _load(config_path, bundle_name, writing=not dry_run)

    parsed_date: datetime.date | None = None
    if date_str is not None:
        try:
            parsed_date = datetime.date.fromisoformat(date_str)
        except ValueError as exc:
            click.echo(f"Invalid --date value {date_str!r}: {exc}", err=True)
            sys.exit(2)

    try:
        if dry_run:
            plan = plan_log_append(bundle, content, date=parsed_date, kind=kind)
            output: dict[str, Any] = {
                "bundle": bundle.name,
                "path": str(plan.path),
                "would_change": plan.changed,
            }
        else:
            result = log_append(bundle, content, date=parsed_date, kind=kind)
            output = {
                "bundle": bundle.name,
                "path": str(result.path),
                "changed": result.changed,
            }
    except DocumentChangeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    click.echo(json.dumps(output, cls=_Encoder, indent=2))
    if dry_run:
        click.echo(
            f"Dry run: would append entry to {output['path']}",
            err=True,
        )
    else:
        click.echo(f"Appended entry to {output['path']}", err=True)


def _parsed_last_modified(last_modified_str: str | None) -> datetime.date | None:
    if last_modified_str is None:
        return None
    try:
        return datetime.date.fromisoformat(last_modified_str)
    except ValueError as exc:
        click.echo(
            f"Invalid --last-modified value {last_modified_str!r}: {exc}", err=True
        )
        sys.exit(2)


def _source_entry_from_options(
    resource: str,
    source_id: str | None,
    title: str | None,
    author: str | None,
    usage_count: int | None,
    last_modified: datetime.date | None,
) -> dict[str, Any]:
    source: dict[str, Any] = {"resource": resource}
    if source_id is not None:
        source["id"] = source_id
    if title is not None:
        source["title"] = title
    if author is not None:
        source["author"] = author
    if usage_count is not None:
        source["usage_count"] = usage_count
    if last_modified is not None:
        source["last_modified"] = last_modified
    return source


@cli.command("source-add")
@click.argument("concept_path", metavar="PATH")
@click.option(
    "--resource",
    required=True,
    metavar="RESOURCE",
    help="The source artifact or scope descriptor (URL, bundle-relative "
    "path, or free-text scope). Required (OKF v0.2 §5.1).",
)
@click.option(
    "--id",
    "source_id",
    default=None,
    metavar="ID",
    help="Stable identity key, also usable as a footnote label for "
    "per-claim attribution. Falls back to --resource for identity "
    "matching when omitted.",
)
@click.option(
    "--title",
    default=None,
    metavar="TITLE",
    help="Human-readable label for the source.",
)
@click.option(
    "--author",
    default=None,
    metavar="ACTOR",
    help="Who or what produced the source, in the actor convention "
    "(e.g. human:alice, process:nightly-ingest).",
)
@click.option(
    "--usage-count",
    "usage_count",
    type=int,
    default=None,
    metavar="N",
    help="How often the source was exercised over its usage window.",
)
@click.option(
    "--last-modified",
    "last_modified_str",
    default=None,
    metavar="YYYY-MM-DD",
    help="When the source itself last changed.",
)
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show the planned sources entry without writing anything.",
)
def source_add_cmd(
    concept_path: str,
    resource: str,
    source_id: str | None,
    title: str | None,
    author: str | None,
    usage_count: int | None,
    last_modified_str: str | None,
    config_path: str | None,
    bundle_name: str,
    dry_run: bool,
) -> None:
    """Add one `sources` provenance entry to PATH's frontmatter (OKF v0.2 §5.1).

    The library owns `sources` list bookkeeping: an absent list is created,
    an existing list's order and content are preserved, and a source whose
    identity (--id, falling back to --resource) already matches an entry
    in the list is a no-op -- the existing entry is left completely
    untouched rather than merged. Every other frontmatter key, including
    the top-level `usage_window` sibling, is left untouched.

    Pulled bundles are read-only. Make changes upstream.
    """
    _, bundle = _load(config_path, bundle_name, writing=not dry_run)
    last_modified = _parsed_last_modified(last_modified_str)
    source = _source_entry_from_options(
        resource, source_id, title, author, usage_count, last_modified
    )

    try:
        if dry_run:
            plan = plan_source_upsert(bundle, concept_path, source)
            output: dict[str, Any] = {
                "bundle": bundle.name,
                "path": str(plan.path),
                "would_change": plan.changed,
            }
        else:
            result = source_upsert(bundle, concept_path, source)
            output = {
                "bundle": bundle.name,
                "path": str(result.path),
                "changed": result.changed,
            }
    except DocumentChangeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    click.echo(json.dumps(output, cls=_Encoder, indent=2))
    if dry_run:
        if output["would_change"]:
            click.echo(
                f"Dry run: would add sources entry to {output['path']}",
                err=True,
            )
        else:
            click.echo(
                f"Dry run: source already represented in {output['path']}; nothing to do",
                err=True,
            )
    elif output["changed"]:
        click.echo(f"Added sources entry to {output['path']}", err=True)
    else:
        click.echo(
            f"Source already represented in {output['path']}; nothing to do",
            err=True,
        )


def _stamp_config_options(f: Any) -> Any:
    """Shared ``--config``/``--bundle``/``--dry-run`` option trio for stamp commands."""
    f = click.option(
        "--config",
        "config_path",
        default=None,
        metavar="PATH",
        help="Path to okf-core.toml (default: search upward from cwd).",
    )(f)
    f = click.option(
        "--bundle",
        "bundle_name",
        default="default",
        show_default=True,
        metavar="NAME",
        help="Named bundle from config.",
    )(f)
    f = click.option(
        "--dry-run",
        is_flag=True,
        help="Show the planned stamp without writing anything. Make changes upstream for pulled bundles.",
    )(f)
    return f


@cli.command("stamp-generated")
@click.argument("concept_path", metavar="PATH")
@click.option(
    "--by",
    "by",
    required=True,
    metavar="ACTOR",
    help="Actor that generated the content, in the actor convention "
    "(e.g. human:alice, process:nightly-ingest, "
    "reference_agent/gemini-2.5-pro). OKF v0.2 §7.",
)
@click.option(
    "--at",
    "at",
    default=None,
    metavar="ISO8601",
    help="ISO 8601 datetime the content was last meaningfully changed "
    "(default: now, UTC). Must include a UTC offset, e.g. a trailing 'Z'.",
)
@_stamp_config_options
def stamp_generated_cmd(
    concept_path: str,
    by: str,
    at: str | None,
    config_path: str | None,
    bundle_name: str,
    dry_run: bool,
) -> None:
    """Stamp PATH's frontmatter with a `generated` trust record (OKF v0.2 §5.2).

    Sets the top-level `generated: {by, at}` mapping recording how the
    current content was produced. `--by` and `--at` are validated before
    any file is touched; setting `generated` to a value that already
    matches the document's current value is a no-op.
    """
    _, bundle = _load(config_path, bundle_name, writing=not dry_run)

    try:
        if dry_run:
            plan = plan_stamp_generated(bundle, concept_path, by, at=at)
            output: dict[str, Any] = {
                "bundle": bundle.name,
                "path": str(plan.path),
                "would_change": plan.changed,
            }
        else:
            result = stamp_generated(bundle, concept_path, by, at=at)
            output = {
                "bundle": bundle.name,
                "path": str(result.path),
                "changed": result.changed,
            }
    except DocumentChangeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    click.echo(json.dumps(output, cls=_Encoder, indent=2))
    if dry_run:
        if output["would_change"]:
            click.echo(f"Dry run: would stamp generated on {output['path']}", err=True)
        else:
            click.echo(
                f"Dry run: generated already up to date on {output['path']}; "
                "nothing to do",
                err=True,
            )
    elif output["changed"]:
        click.echo(f"Stamped generated on {output['path']}", err=True)
    else:
        click.echo(
            f"generated already up to date on {output['path']}; nothing to do",
            err=True,
        )


@cli.command("stamp-verified")
@click.argument("concept_path", metavar="PATH")
@click.option(
    "--by",
    "by",
    required=True,
    metavar="ACTOR",
    help="Actor confirming the content, in the actor convention "
    "(e.g. human:alice, process:nightly-ingest, "
    "reference_agent/gemini-2.5-pro). OKF v0.2 §7.",
)
@click.option(
    "--at",
    "at",
    default=None,
    metavar="ISO8601",
    help="ISO 8601 datetime the confirmation happened at (default: now, "
    "UTC). Must include a UTC offset, e.g. a trailing 'Z'.",
)
@_stamp_config_options
def stamp_verified_cmd(
    concept_path: str,
    by: str,
    at: str | None,
    config_path: str | None,
    bundle_name: str,
    dry_run: bool,
) -> None:
    """Append a `verified` trust event to PATH's frontmatter (OKF v0.2 §5.2).

    The library owns `verified` list bookkeeping: an absent value is
    created, an existing bare `{by, at}` mapping or list is preserved and
    normalized only in memory, and an event whose exact `--by`/`--at` pair
    already matches an existing entry is a no-op -- nothing is written, and
    an existing bare-mapping value is not rewritten into list form just to
    canonicalize it. A genuinely new event is appended, and the field is
    always written back as a list from that point on.
    """
    _, bundle = _load(config_path, bundle_name, writing=not dry_run)

    try:
        if dry_run:
            plan = plan_stamp_verified(bundle, concept_path, by, at=at)
            output: dict[str, Any] = {
                "bundle": bundle.name,
                "path": str(plan.path),
                "would_change": plan.changed,
            }
        else:
            result = stamp_verified(bundle, concept_path, by, at=at)
            output = {
                "bundle": bundle.name,
                "path": str(result.path),
                "changed": result.changed,
            }
    except DocumentChangeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    click.echo(json.dumps(output, cls=_Encoder, indent=2))
    if dry_run:
        if output["would_change"]:
            click.echo(
                f"Dry run: would append verified event to {output['path']}", err=True
            )
        else:
            click.echo(
                f"Dry run: verified event already represented in "
                f"{output['path']}; nothing to do",
                err=True,
            )
    elif output["changed"]:
        click.echo(f"Appended verified event to {output['path']}", err=True)
    else:
        click.echo(
            f"Verified event already represented in {output['path']}; nothing to do",
            err=True,
        )


@cli.command("stamp-status")
@click.argument("concept_path", metavar="PATH")
@click.option(
    "--status",
    "status",
    required=True,
    type=click.Choice(["draft", "stable", "deprecated"]),
    help="Lifecycle status to set (OKF v0.2 §5.4).",
)
@_stamp_config_options
def stamp_status_cmd(
    concept_path: str,
    status: str,
    config_path: str | None,
    bundle_name: str,
    dry_run: bool,
) -> None:
    """Set PATH's top-level `status` lifecycle field (OKF v0.2 §5.4).

    Setting `status` to its already-current value is a no-op.
    """
    _, bundle = _load(config_path, bundle_name, writing=not dry_run)

    try:
        if dry_run:
            plan = plan_stamp_status(bundle, concept_path, status)
            output: dict[str, Any] = {
                "bundle": bundle.name,
                "path": str(plan.path),
                "would_change": plan.changed,
            }
        else:
            result = stamp_status(bundle, concept_path, status)
            output = {
                "bundle": bundle.name,
                "path": str(result.path),
                "changed": result.changed,
            }
    except DocumentChangeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    click.echo(json.dumps(output, cls=_Encoder, indent=2))
    if dry_run:
        if output["would_change"]:
            click.echo(f"Dry run: would stamp status on {output['path']}", err=True)
        else:
            click.echo(
                f"Dry run: status already up to date on {output['path']}; "
                "nothing to do",
                err=True,
            )
    elif output["changed"]:
        click.echo(f"Stamped status on {output['path']}", err=True)
    else:
        click.echo(
            f"status already up to date on {output['path']}; nothing to do",
            err=True,
        )


@cli.command("stamp-stale-after")
@click.argument("concept_path", metavar="PATH")
@click.option(
    "--stale-after",
    "stale_after",
    required=True,
    metavar="YYYY-MM-DD",
    help="Absolute date content is stale on/after (OKF v0.2 §5.5).",
)
@_stamp_config_options
def stamp_stale_after_cmd(
    concept_path: str,
    stale_after: str,
    config_path: str | None,
    bundle_name: str,
    dry_run: bool,
) -> None:
    """Set PATH's top-level `stale_after` lifecycle field (OKF v0.2 §5.5).

    Setting `stale_after` to its already-current value is a no-op.
    """
    _, bundle = _load(config_path, bundle_name, writing=not dry_run)

    try:
        if dry_run:
            plan = plan_stamp_stale_after(bundle, concept_path, stale_after)
            output: dict[str, Any] = {
                "bundle": bundle.name,
                "path": str(plan.path),
                "would_change": plan.changed,
            }
        else:
            result = stamp_stale_after(bundle, concept_path, stale_after)
            output = {
                "bundle": bundle.name,
                "path": str(result.path),
                "changed": result.changed,
            }
    except DocumentChangeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    click.echo(json.dumps(output, cls=_Encoder, indent=2))
    if dry_run:
        if output["would_change"]:
            click.echo(
                f"Dry run: would stamp stale_after on {output['path']}", err=True
            )
        else:
            click.echo(
                f"Dry run: stale_after already up to date on {output['path']}; "
                "nothing to do",
                err=True,
            )
    elif output["changed"]:
        click.echo(f"Stamped stale_after on {output['path']}", err=True)
    else:
        click.echo(
            f"stale_after already up to date on {output['path']}; nothing to do",
            err=True,
        )


@cli.command("graph-repair")
@click.option(
    "--config",
    "config_path",
    is_eager=True,
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    is_eager=True,
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show planned repairs without writing anything.",
)
def graph_repair_cmd(
    config_path: str | None,
    bundle_name: str,
    dry_run: bool,
) -> None:
    """Repair broken concept links whose target moved, via registered hooks.

    With stable_id_field and a usable cache, check that field's path history
    first for Markdown body links. Missing or duplicate IDs mark paths ambiguous.
    If history can't resolve the link, ask configured plugins via
    okf_fetch_moved_concept_path, then check the bundle's root log.md.
    Unresolved links are reported and do not affect the exit code.

    Pulled bundles are read-only. Make changes upstream.
    """
    _, bundle = _load(config_path, bundle_name, writing=not dry_run)

    try:
        if dry_run:
            prep = plan_graph_repair(bundle)
            output: dict[str, Any] = {
                "bundle": bundle.name,
                "would_update_files": sorted(
                    str(path)
                    for path, plan in prep.link_rewrite_plans.items()
                    if plan.changed
                ),
                "resolved_links": [_link_dict(link) for link in prep.resolved_links],
                "unresolved_links": [
                    _unresolved_link_dict(u) for u in prep.unresolved_links
                ],
            }
        else:
            result = repair_graph(bundle)
            output = {
                "bundle": bundle.name,
                "updated_files": [str(path) for path in result.updated_files],
                "resolved_links": [_link_dict(link) for link in result.resolved_links],
                "unresolved_links": [
                    _unresolved_link_dict(u) for u in result.unresolved_links
                ],
            }
    except DocumentChangeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    click.echo(json.dumps(output, cls=_Encoder, indent=2))
    verb = "would resolve" if dry_run else "Resolved"
    click.echo(
        f"{'Dry run: ' if dry_run else ''}{verb} "
        f"{len(output['resolved_links'])} link(s), "
        f"{len(output['unresolved_links'])} unresolved",
        err=True,
    )


@cli.command("migrate-db")
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Report the pending schema change without writing anything.",
)
def migrate_db_cmd(
    config_path: str | None,
    bundle_name: str,
    dry_run: bool,
) -> None:
    """Bring a bundle's SQLite cache database to the current schema version.

    Ordinary commands never change the schema of an existing okf-cache.db.
    When the file was written by an older okf-core, scan/graph/context run
    without the cache and report it under cache_problems, and
    search/similar/unlinked-mentions exit 2 asking for this command. Running it
    applies each pending version step inside one write transaction and
    stamps PRAGMA user_version; a missing or empty file is created at the
    current version, and a file already at the current version is left
    untouched. Schema version 4 scopes path history to the configured
    stable_id_field and keeps unique IDs and paths still in the cache.
    The next graph build refreshes links cached before Markdown
    link titles were stored. Exit 0 in every one of those cases, 2 when the
    bundle has no okf_cache_dir, and 1 when the migration fails or the file
    was written by a newer okf-core than this one.
    """
    _, bundle = _load(config_path, bundle_name)
    if bundle.okf_cache_dir is None:
        click.echo(
            f"Bundle {bundle.name!r} has no okf_cache_dir configured; "
            "there is no cache database to migrate",
            err=True,
        )
        sys.exit(2)

    try:
        if dry_run:
            plan = plan_cache_migration(bundle)
            status, changed, initialize = (
                plan.status,
                plan.would_change,
                plan.would_initialize,
            )
            outcome: dict[str, Any] = {"would_change": changed}
        else:
            result = migrate_cache(bundle)
            status, changed, initialize = (
                result.status,
                result.changed,
                result.initialized,
            )
            outcome = {
                "changed": changed,
                "applied_versions": list(result.applied_versions),
            }
    except CacheMigrationError as exc:
        click.echo(f"Cache migration error: {exc}", err=True)
        sys.exit(1)

    output = {
        "bundle": bundle.name,
        "db_path": str(status.db_path),
        "found_state": status.state.value,
        "found_version": status.found_version,
        "current_version": status.current_version,
        "dry_run": dry_run,
        **outcome,
    }
    click.echo(json.dumps(output, cls=_Encoder, indent=2))
    click.echo(
        _migrate_db_summary(
            bundle.name, status, dry_run=dry_run, changed=changed, initialize=initialize
        ),
        err=True,
    )


def _migrate_db_summary(
    bundle_name: str,
    status: CacheSchemaStatus,
    *,
    dry_run: bool,
    changed: bool,
    initialize: bool,
) -> str:
    current = status.current_version
    if not changed:
        return (
            f"Cache for bundle {bundle_name!r} is already at schema version {current}"
        )
    if initialize:
        verb = "Dry run: would initialize" if dry_run else "Initialized"
        return f"{verb} cache for bundle {bundle_name!r} at schema version {current}"
    verb = "Dry run: would migrate" if dry_run else "Migrated"
    return (
        f"{verb} cache for bundle {bundle_name!r} from schema version "
        f"{status.found_version} to {current}"
    )


@cli.command()
@click.option(
    "--config",
    "config_path",
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
def pull(config_path: str | None, bundle_name: str) -> None:
    """Fetch a sourced bundle and lock its Git commit.

    Use a dedicated, initially empty bundle root. A new commit or subpath
    replaces the local copy, including local edits. Make changes upstream.
    """
    cfg, bundle = _load(config_path, bundle_name)
    try:
        result = pull_bundle(bundle, project_root=cfg.project_root)
    except PullError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(
        json.dumps(
            {
                "bundle": bundle.name,
                "commit": result.commit,
                "lock": str(result.lock),
                "changed": result.changed,
            }
        )
    )
    action = "Pulled" if result.changed else "Unchanged"
    click.echo(f"{action} bundle {bundle.name!r} at {result.commit}", err=True)


@cli.command("list-bundles")
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
def list_bundles_cmd(config_path: str | None) -> None:
    """List all configured bundles.

    Each entry includes name, bundle_root, profile, okf_version, and source.
    source is null when the bundle has no source table. Otherwise it is an
    object with url, ref, and subpath; ref and subpath are null when omitted.
    """
    cfg = load_config(config_path=config_path)

    bundles = [
        {
            "name": bundle.name,
            "bundle_root": str(bundle.bundle_root),
            "profile": bundle.profile,
            "okf_version": bundle.okf_version,
            "source": _source_listing(bundle),
        }
        for bundle in sorted(cfg.bundles.values(), key=lambda b: b.name)
    ]
    result: dict[str, Any] = {
        "config_path": (str(cfg.config_path) if cfg.config_path is not None else None),
        "bundles": bundles,
    }
    click.echo(json.dumps(result, cls=_Encoder, indent=2))
    click.echo(f"Found {len(bundles)} bundle(s)", err=True)


def _source_listing(bundle: BundleConfig) -> dict[str, str | None] | None:
    """JSON ``source`` object for one bundle, or ``None`` when unsourced."""

    source = bundle.source
    if source is None:
        return None
    return {"url": source.url, "ref": source.ref, "subpath": source.subpath}


@cli.command("orient")
def orient_cmd() -> None:
    """Show essential onboarding guidance and discovery pointers."""
    click.echo(ORIENTATION_GUIDE)
    if notice := id_history_notice():
        click.echo(notice)
    if notice := plugin_notice():
        click.echo(notice)


@cli.command("serve")
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    metavar="HOST",
    help="Interface to bind.",
)
@click.option(
    "--port",
    default=8080,
    show_default=True,
    type=click.IntRange(0, 65535),
    metavar="PORT",
    help="Port to bind.",
)
def serve_cmd(
    config_path: str | None,
    bundle_name: str,
    host: str,
    port: int,
) -> None:
    """Serve one bundle read-only on localhost.

    Runs a foreground HTTP server exposing only files permitted by the
    bundle's include/exclude rules: ``fleeting`` segments, dot-segments, the
    configured cache directory, and the config file itself are never served,
    and paths outside the resolved bundle root are denied. Directories serve
    their permitted ``index.md``; there is no directory listing and no
    endpoint writes. Opening the printed ``/.okf/`` URL in a browser renders
    the bundle through the packaged client-side adapter. Directory links
    open the rendered index and preserve heading fragments. If the link
    manifest fails to load, the viewer retries on the next Markdown page.
    Every other path keeps serving raw permitted files. Exits ``1`` if the
    address cannot be bound.
    """
    cfg, bundle = _load(config_path, bundle_name)
    try:
        httpd = create_server(bundle, cfg, host, port)
    except ServeError as exc:
        click.echo(f"Serve error: {exc}", err=True)
        sys.exit(1)
    click.echo(
        f"Serving bundle {bundle.name!r} at http://{host}:{httpd.server_port}/ "
        f"(browse http://{host}:{httpd.server_port}/.okf/ ; Ctrl-C to stop)"
    )
    serve_until_stopped(httpd)


@cli.command("index")
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to okf-core.toml (default: search upward from cwd).",
)
@click.option(
    "--bundle",
    "bundle_name",
    default="default",
    show_default=True,
    metavar="NAME",
    help="Named bundle from config.",
)
@click.option(
    "--directory",
    "directory",
    default=None,
    metavar="PATH",
    help="Directory to generate index for (default: bundle root).",
)
@click.option(
    "--force",
    is_flag=True,
    help=(
        "Overwrite root index.md without preserving an existing supported "
        "okf_version declaration when config omits okf_version."
    ),
)
@click.option(
    "--quiet",
    "-q",
    is_flag=True,
    help="Suppress command output and summary (still reports configuration/load errors and pulled bundle refusals).",
)
@click.option(
    "--recurse",
    is_flag=True,
    help="Recursively generate index.md for the target directory and nested subdirectories, only where concepts exist.",
)
def index_cmd(
    config_path: str | None,
    bundle_name: str,
    directory: str | None,
    force: bool,
    quiet: bool,
    recurse: bool,
) -> None:
    """Generate index.md for a bundle directory.

    If recurse is True, recursively generates index.md files for the target
    directory and nested subdirectories, only where concepts exist. Subdirectories
    that do not contain any concepts directly or recursively are considered
    non-concept-bearing and are skipped.

    Pulled bundles are read-only. Make changes upstream.
    """
    config, bundle = _load(config_path, bundle_name)
    target_dir = (
        Path(directory).resolve() if directory is not None else bundle.bundle_root
    )

    try:
        target_dir.relative_to(bundle.bundle_root)
    except ValueError:
        click.echo(
            f"--directory {target_dir} is not under bundle root {bundle.bundle_root}",
            err=True,
        )
        sys.exit(2)

    def check_target(
        folder: Path, write_safety_problem: BundleWriteSafetyProblem | None
    ) -> None:
        if write_safety_problem is None:
            return
        index_path = folder / "index.md"
        if quiet and folder.is_relative_to(write_safety_problem.path):
            click.echo(write_safety_problem.message, err=True)
        if not quiet:
            result = {
                "path": str(index_path),
                "entries": 0,
                "problems": [
                    {"concept_id": "", "message": write_safety_problem.message}
                ],
                "scan_problems": [],
                "excluded_reserved_files": [],
                "write_conflict": None,
            }
            click.echo(
                json.dumps([result] if recurse else result, cls=_Encoder, indent=2)
            )
            click.echo(write_safety_problem.message, err=True)
        sys.exit(1)

    check_target(target_dir, check_bundle_write_safety(bundle))
    manifest = scan_bundle(bundle)

    resolved_bundle_root = bundle.bundle_root.resolve()
    concept_dirs, concepts_by_parent = concept_directories(
        manifest, resolved_bundle_root
    )

    resolved_target_dir = target_dir.resolve()
    if recurse:
        dirs_to_index = sorted(
            d
            for d in concept_dirs
            if d == resolved_target_dir or resolved_target_dir in d.parents
        )
    else:
        dirs_to_index = [resolved_target_dir]

    for d in dirs_to_index:
        check_target(d, pulled_bundle_problem(d, bundle.sourced_roots))

    problems_resolved = []
    for p in manifest.problems:
        try:
            problems_resolved.append((p.path.resolve(), p))
        except Exception:  # noqa: BLE001 - resolve() fallback, keep original path
            problems_resolved.append((p.path, p))

    results = []
    has_any_problems = False

    profile_cfg = (
        config.profiles.get(bundle.profile) if bundle.profile is not None else None
    )
    project_taxonomy = config.taxonomy

    for d in dirs_to_index:
        dir_result = _index_one_directory(
            d,
            bundle=bundle,
            concepts_by_parent=concepts_by_parent,
            concept_dirs=concept_dirs,
            problems_resolved=problems_resolved,
            profile_cfg=profile_cfg,
            project_taxonomy=project_taxonomy,
            force=force,
        )
        results.append(dir_result)

        has_any_problems |= _index_result_has_problems(dir_result)

        if not quiet:
            _echo_index_result(bundle, d, dir_result, recurse=recurse)

    if not quiet:
        output_data = results if recurse else results[0]
        click.echo(json.dumps(output_data, cls=_Encoder, indent=2))

    if has_any_problems:
        sys.exit(1)


def _link_dict(link: Any) -> dict[str, Any]:
    return {
        "source_concept_id": link.source_concept_id,
        "source_path": str(link.source_path),
        "text": link.text,
        "target": link.target,
        "title": link.title,
        "target_path": str(link.target_path),
        "target_concept_id": link.target_concept_id,
    }


def _graph_problem_dict(problem: Any) -> dict[str, Any]:
    return {
        "concept_id": problem.concept_id,
        "path": str(problem.path),
        "kind": problem.kind,
        "message": problem.message,
    }


def _cache_problem_dict(problem: Any) -> dict[str, Any]:
    return {
        "db_path": str(problem.db_path),
        "kind": problem.kind,
        "message": problem.message,
    }


def _echo_cache_problems(bundle_name: str, problems: Sequence[Any]) -> None:
    if not problems:
        return
    reasons = "; ".join(problem.message for problem in problems)
    click.echo(f"Cache skipped for bundle {bundle_name!r}: {reasons}", err=True)


def _unresolved_link_dict(unresolved: Any) -> dict[str, Any]:
    return {
        "link": _link_dict(unresolved.link),
        "reason": unresolved.reason,
    }


def _link_suggestion_dict(suggestion: Any) -> dict[str, Any]:
    return {
        "source_concept_id": suggestion.source_concept_id,
        "source_path": str(suggestion.source_path),
        "target_concept_id": suggestion.target_concept_id,
        "target_path": str(suggestion.target_path),
        "target_title": suggestion.target_title,
        "target_href": link_suggestion_href(suggestion),
        "matched_text": suggestion.matched_text,
    }


def _concept_listing_dict(concept: Any) -> dict[str, Any]:
    return {
        "concept_id": concept.concept_id,
        "path": str(concept.path),
        "type": concept.type,
        "title": concept.title,
        "description": concept.description,
        "fields": concept.fields,
        "frontmatter": concept.frontmatter,
        "outbound_link_count": concept.outbound_link_count,
        "inbound_link_count": concept.inbound_link_count,
        "pagerank": concept.pagerank,
        "content": concept.content,
    }


def _listing_problem_dict(problem: Any) -> dict[str, Any]:
    return {
        "concept_id": problem.concept_id,
        "path": str(problem.path),
        "kind": problem.kind,
        "message": problem.message,
    }


def _search_result_dict(result: Any) -> dict[str, Any]:
    return {
        "concept_id": result.concept_id,
        "path": str(result.path),
        "title": result.title,
        "description": result.description,
        "score": result.score,
        "snippets": list(result.snippets),
    }


def _context_entry_dict(entry: Any) -> dict[str, Any]:
    return {
        "concept_id": entry.concept_id,
        "path": str(entry.path),
        "title": entry.title,
        "selection_reason": entry.selection_reason,
        "graph_distance": entry.graph_distance,
        "char_count": entry.char_count,
        "content": entry.content,
    }


def _context_problem_dict(problem: Any) -> dict[str, Any]:
    return {
        "kind": problem.kind,
        "message": problem.message,
        "concept_id": problem.concept_id,
        "path": str(problem.path) if problem.path is not None else None,
    }
