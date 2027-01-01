"""Orientation guidance content for OKF bundles.

Keep the guide local. Only an explicit ``okf pull`` fetches a configured source.
"""

from importlib.metadata import entry_points

from okf_core.config import ConfigError, load_config
from okf_core.hooks import plugins_enabled


def id_history_notice(
    config_path: str | None = None, bundle_name: str | None = None
) -> str:
    """Extend guidance only in projects that opt in. Keep help usable on config errors."""
    try:
        config = load_config(config_path=config_path)
    except (ConfigError, OSError, UnicodeError):
        return ""
    if not any(
        bundle.enable_id_history and (bundle_name is None or bundle.name == bundle_name)
        for bundle in config.bundles.values()
    ):
        return ""
    return (
        "Bundles with enable_id_history = true check id_history lists after "
        "stable IDs and before external plugins and log.md. Use former concept "
        "IDs without .md. Conflicting claims leave the link unresolved."
    )


def plugin_notice() -> str:
    """Check for installed plugins only when rendering user guidance."""
    if not plugins_enabled() or not entry_points(group="okf"):
        return ""
    return (
        "Installed okf plugins can run Python code. Set OKF_DISABLE_PLUGINS=1 "
        "to skip installed and configured plugins and keep only built-ins."
    )


ORIENTATION_GUIDE = """# OKF Bundle Agent & Developer Orientation

Welcome! This guide provides the core information needed for developers and automated agents to quickly onboard and integrate with an Open Knowledge Format (OKF) bundle.

## 1. What is an OKF Bundle?
An OKF bundle is a structured folder containing knowledge assets. At a minimum, it consists of:
- **Concept Documents**: Markdown files containing YAML frontmatter defining their metadata (specifically the `type` field).
- **Configuration**: An optional `okf-core.toml` file defining defaults and named bundles.

## 2. Configuration (`okf-core.toml`)
A bundle is configured using an optional `okf-core.toml` file at the root. Here is an example of common configuration options (the full reference is in README.md):
```toml
[defaults]
# Relative path to the folder containing concept markdown files (default: ".")
bundle_root = "docs"
# Glob patterns to include/exclude as concepts
include = ["**/*.md"]
exclude = []
# Files ignored as concepts (default: ["index.md", "log.md"])
reserved_filenames = ["index.md", "log.md"]
# Strategy to generate concept IDs (default: "relative-path")
concept_path_strategy = "relative-path"
# Metadata file used for directory-level attributes
directory_metadata_file = "_directory.yml"

[bundles.docs]
# Named bundle inherits/overrides [defaults]
bundle_root = "docs"
# Path to cache directory (bundle-level only; required for search, similar and unlinked mentions)
okf_cache_dir = ".okf-cache"
# Frontmatter field for stable concept ID (bundle-level only)
stable_id_field = "id"
# Optional validation profile name
profile = "standard"
```

A bundle’s optional `plugins` list runs Python code. Use only trusted configurations. Plugins can replace refreshed search results. See README.md for local hook plugins.

A named bundle may declare an upstream with `[bundles.<name>.source]`. See README.md for the keys and rules. Loading the table does not fetch or pin.

## 3. Core Integration Commands
To interact with or integrate a bundle, start with these essential commands:

- **List Concepts**: Discover all addressable concepts in the bundle.
  ```sh
  okf list-concepts
  ```
- **Validate**: Check the bundle for spec conformance, profile rules, index drift, and log format. Off-convention actor strings, unknown status strings, and unmatched footnotes are warnings, not errors. A date-only timestamp is valid (the start of that UTC day). See the README for the full checks.
  ```sh
  okf validate
  ```
- **Scan**: Retrieve a complete JSON manifest of all concepts and identified problems.
  ```sh
  okf scan
  ```

## 4. Progressive Discovery
To discover more advanced capabilities, commands, and options:
- **CLI Options & Help**: Run `okf --help` to list all subcommands. For detailed options on any specific command, run:
  ```sh
  okf <command> --help
  ```
- **Detailed Reference**: Check the bundle's `README.md` for full command specifications and Python library APIs (e.g. `plan_markdown_link_rewrite`, `plan_markdown_section_patch`, `plan_markdown_section_append`, `move_concept`, `plan_graph_repair`, `apply_link_suggestions`, `normalize_bundle_graph`, `acquire_normalized_graph`, `analyze_normalized_graph`, `render_graph_report`, `render_graph_json`, `write_bundle_graph_artifacts`, `run_graph_report`, `render_graph_summary`, `log_concept_move`, `log_append`, `source_upsert`, `stamp_generated`, `stamp_verified`, `stamp_status`, `stamp_stale_after`).
- **Pulled bundles**: Make changes upstream and refresh with `okf pull`. Read-only previews still work.
- **Graph repair**: Preview link repairs with `okf graph-repair --dry-run`. With `stable_id_field` and a usable cache, it checks unambiguous paths for that field in Markdown body links, then tries configured resolvers and the root `log.md`.
- **Graph reports**: `okf graph-report [--bundle NAME]... [--output DIR] [--json]` writes generated diagnostics (not wiki notes) under `wiki-graph-out/` by default (`SUMMARY.md`, `<slug>/GRAPH_REPORT.md`, `graph.json`). See `okf graph-report --help` and the README `okf graph-report` section for flags and scope.
- **Context Packs**: `okf context --seed CONCEPT_ID [--depth N] [--skip-section NAME]... [--where KEY=VALUE]... [--exclude KEY=VALUE]...` builds a deterministic context pack from seed concepts and their graph neighbours. Repeat `--skip-section` to skip links under named level-2 headings. `--where`/`--exclude` keep or drop neighbours by frontmatter value (e.g. `--exclude status=archived`); seeds are always kept. Followed broken links and unparseable seed or linked files are reported in `problems` (`broken-link` / `parse-error`) without changing the exit code for broken links. See `okf context --help` and the README `okf context` section.
- **Similar Notes**: Run `okf similar --help` to discover up to three unlinked lexical neighbours per concept without editing notes (requires bundle-level caching).
- **Link Maintenance**: Run `okf unlinked-mentions --help` to discover options for finding concept-title mentions that are not yet linked, and for writing selected suggestions back as Markdown links with `--apply`.
- **Cache Maintenance**: If a command reports `cache_problems`, or `okf search` exits 2 asking for it, run `okf migrate-db --help` to see how to bring an `okf-cache.db` written by an older `okf-core` to the current schema version. Documents are never touched. Cached scans keep path history when the bundle sets `stable_id_field`.
- **Local Reading**: `okf serve` runs a read-only localhost HTTP server for the bundle (default http://127.0.0.1:8080/), exposing only permitted Markdown and directory `index.md` files — never `fleeting`, dot-segments, cache, or config files. Opening the printed `/.okf/` URL in a browser renders the bundle (frontmatter, links to notes and directory indexes, navigation, Mermaid) through a packaged client-side adapter; every other path serves raw permitted files. If the link manifest fails to load, the viewer retries on the next Markdown page. See `okf serve --help`.
- **Orientation Guide**: Run `okf orient` to print this onboarding guide.
"""
