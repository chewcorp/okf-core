# Changelog

All notable changes to this project will be documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- Plugins can supply ranked results for `okf search` and `search_concepts()` through `okf_fetch_search_results` and call the built-in search for blending. (CCP-262)
- Set `enable_id_history = true` on a bundle to let `okf graph-repair` repair links from notes’ `id_history` lists without a cache. (CCP-265)
- `get_hook_manager` discovers installed `okf` entry points. Set `OKF_DISABLE_PLUGINS=1` to skip both installed and configured hooks. (CCP-266)
- `okf pull --bundle NAME` copies a configured Git source into the bundle root and pins the fetched commit in a sibling lock file. (CCP-1437)
- Cached scans keep the last known path and earlier paths for each stable ID when the bundle sets `stable_id_field`. (CCP-273)
- `okf graph-repair` uses field-scoped stable ID history to repair Markdown links to moved concepts in opted-in bundles. Run `okf migrate-db` for schema version 4. (CCP-274)
- `okf graph-repair` now follows moves recorded in the root `log.md` when other resolvers defer. (CCP-264)
- Bundle-level `plugins` in `okf-core.toml` can load trusted local Python hooks for scans, graph builds and repairs. (CCP-269)
- **OKF v0.3 support** (`SUPPORTED_OKF_VERSION` is `(0, 3)`): a bundle may declare `okf_version: "0.3"` and `okf validate` plus the write paths accept it. A path without a leading `/` resolves from the containing file's directory; bundles declared 0.2 or earlier, or with no `okf_version`, still fall back to the bundle root when that relative target is missing. `concept_trust_tier` counts a verification only when its `at` is on or after `generated.at`. Deprecated concepts may set `superseded_by`. Root `index.md` keeps `title`, `description`, `license`, and other frontmatter across `okf index`. `x-` extension keys are accepted. Date-only timestamps are valid as the start of that UTC day. Unknown `status` values are not stable (`status_is_stable`). `log.md` frontmatter is a conformance error. Frontmatter parses as YAML 1.2 core schema, and a verification event needs both `by` and `at`. (CCP-1182)
- `okf context --skip-section NAME` (repeatable) and `build_context_pack(skip_sections=...)` skip links under named level-2 headings during expansion. (CCP-276)
- Context packs now report followed broken links as `broken-link` problems and unparseable seed or linked files as `parse-error` problems in `ContextPack.problems` (an unparseable seed is no longer reported as unknown); `okf context` keeps its previous exit status for every bundle, so broken links alone do not make it fail. (CCP-267)
- **Frontmatter filters for context packs**: `okf context --where KEY=VALUE` / `--exclude KEY=VALUE` and the matching `where`/`exclude` arguments of `build_context_pack()` keep or drop graph-expanded concepts by frontmatter value (for example `--exclude status=archived`), so stale concepts no longer spend the context budget. Seeds are always kept; dropped IDs are reported in `filtered_concept_ids`. (CCP-259, #68)

### Removed

- The `cloudsmith` job in the Publish workflow. Releases publish only as GitHub release assets and to the Pages index (`https://chewcorp.github.io/okf-core/simple/`). (CCP-1207)

### Fixed

- A path-field value (such as `sources[].resource`) that contains `://` anywhere — for example a citation like `Some prose — https://example.com/a.md` — is no longer read as a note path, so `okf graph --broken` no longer reports it as a broken link; relative, root-anchored, and space-containing note paths still resolve. (CCP-1682)

- Context packs no longer report a broken link whose source concept was filtered out by `where`/`exclude`; broken links from concepts that stay in the pack are still reported, with the same exit status. (CCP-267)

- The CLI and Python writers refuse edits to pulled bundles that the next `okf pull` would discard. Make changes upstream or use a read-only preview. (CCP-1448)

- `log_concept_move` now keeps repeated routes after intervening moves so `okf graph-repair` can follow the right note when paths are reused. (CCP-1450)

- `just ci` now checks every GitHub Actions workflow with actionlint and ShellCheck, including in remote sessions. (CCP-1394)

- Concurrent calls to `open_cache` can initialize a new cache without failing when another opener enables WAL. (CCP-1393)

- The `okf serve` viewer retries broken-link checks on the next page after a failed manifest load, without requiring Refresh. (CCP-1301, #268)

- The `okf serve` viewer drops a page response that arrives after a newer navigation, so a slow page cannot replace the one the URL now points to. (CCP-1360)
- The `okf serve` viewer opens directory links and their heading fragments in the rendered directory index. (CCP-1300)
- `validate_bundle` and `okf validate` keep a concept's scan errors, including a missing or duplicate stable ID, when that concept also has profile findings. A warning no longer replaces the error, so the command exits 1. (CCP-1322)
- `parse_log` and `okf validate` no longer mistake a leading thematic break before a heading for log frontmatter unless a key-shaped line appears before the next `---`. (CCP-1185)
- Cached graph links preserve Markdown link titles. Existing caches need `okf migrate-db` to upgrade to schema version 2 and refresh their cached links on the next graph build. (CCP-1185)

## [0.6.1] - 2026-11-28

### Added

- **`[bundles.<name>.source]`** (`BundleSource` on `BundleConfig`, `load_config`, `okf list-bundles`): a bundle may declare a git `url`, an optional `ref` (branch, tag, or full 40-character commit SHA; omitted means the upstream default branch and stays unresolved), and an optional `subpath`. Unknown source keys, a missing or empty `url`, a `scheme://` URL other than `file://` with no host, and an empty, whitespace-only, or leading-`-` `ref` fail closed with `ConfigError` (CLI exit 2). `list-bundles` emits `source` (`null` when the bundle has none). Loading the table does not fetch or pin. (CCP-1105)
- **v0.2 provenance, trust, and lifecycle shape checks in `validate_bundle` / `okf validate`**: present `sources`, `generated`, `verified`, `status`, and `stale_after` values are checked for malformed shapes, including offset-naive timestamps. The check parses the document rather than the scan's stringified frontmatter, so an unquoted YAML date does not pass a string field. A `generated` record that omits `at`, and a calendar-date `stale_after`, are warnings. Absent fields, extra keys, and source credibility signals are not findings. (#221)

### Fixed

- `okf validate` and `validate_bundle` check `log.md` conformance only within the bundle's configured include scope. (#250)
- `okf validate` and `validate_bundle` accept `scheme:id` and `<producer>/<version>` actors without warning and warn on other actor strings and unknown status strings. `check_attribution_consistency` now reports footnotes without matching source IDs as warnings. Stamp writers keep their strict vocabulary. (CCP-1176, #252)

## [0.6.0] - 2026-11-15

### Added

- **`okf similar` / `find_similar_concepts`**: discover the three nearest unlinked lexical neighbours of named notes using the shared local FTS5 cache, with text or JSON output and non-fatal problem reporting (CCP-258)

- **Browser rendering for `okf serve`** (`src/okf_core/web/`): opening the printed `/.okf/` URL in a browser renders the bundle through a packaged client-side adapter served under the reserved `/.okf/` prefix — live Markdown rendering with frontmatter `title`/`description`/`sources` (no raw YAML), OKF §6 link resolution (root-relative, relative, parent-relative, fragments) with broken links marked in place from the server's `/.okf/files.json` permitted-path manifest, navigation from the rendered root `index.md` (`log.md` viewable but not navigated to), and Mermaid fences rendered via vendored markdown-it/js-yaml/mermaid builds (fully offline). `/.okf/` is the only adapter URL — every other path serves raw permitted files with no content negotiation — and raw HTML in notes renders as inert text with remote images stripped before they can fetch. The renderer choice is recorded in ADR-0005. (CCP-783)
- **`okf serve`** (`src/okf_core/serve.py`): foreground read-only localhost HTTP server for one configured bundle (`--config`, `--bundle`, `--host`, `--port`; defaults `default`, `127.0.0.1`, `8080`). Serves only files permitted by the bundle's `include`/`exclude` rules, enforces request-time hard denies for `fleeting` at any depth, dot-segments, the resolved `okf_cache_dir`, and the config file, and returns a uniform 404 for excluded, missing, and out-of-root paths including encoded traversal and symlink escapes. Directories serve their permitted `index.md` (never a listing); only GET/HEAD are supported and no endpoint writes. Prints the reachable URL, exits 1 on an occupied port, and stops cleanly on Ctrl-C. (CCP-782)
- **Versioned cache schema and `okf migrate-db`** (`cache_db.py`: `inspect_cache`, `open_cache`, `plan_cache_migration`, `migrate_cache`, plus `CacheSchemaState`, `CacheSchemaStatus`, `CacheDatabase`, `CacheProblem`, `CacheSchemaError`, `CacheMigrationError`, `CacheMigrationPlan`, `CacheMigrationResult`): the opt-in SQLite cache's schema is now stamped with `PRAGMA user_version` and classified on open as absent, uninitialized, current, outdated, or unsupported-newer. Ordinary commands never change the schema of an existing `okf-cache.db` -- a missing or empty file is created at the current version, a current file is opened with one version read (no DDL, no write lock), and a file written by an older `okf-core` (every release from 0.4.0 through 0.5.1 wrote it unstamped) is skipped rather than repaired in place: `scan`, `list-concepts`, `graph`, and `context` report it under a new `cache_problems` output field (carried on `BundleManifest`, `BundleGraph`, and `ContextPack`, deliberately separate from `problems` so `okf validate` never fails on it), while `search` and `unlinked-mentions` exit 2 with `cache schema version 0 requires migration to 1; run okf migrate-db`. `okf migrate-db [--dry-run]` is the one place schema writes happen on an existing file: idempotent version-to-version steps inside one write transaction, stamped by the runner, with JSON on stdout and exit 0 / 1 (failure or newer file) / 2 (no `okf_cache_dir`). This retires the column-probing `ctime_ns` repair that every open used to run, and records the design in ADR-0004. (#158)
- **`log.md` conformance in `validate_bundle` / `okf validate`**: committed `log.md` files at any hierarchy level are checked for OKF v0.2 §9 (ISO 8601 `YYYY-MM-DD` date headings, newest-first date-grouped sections). Findings are keyed at the `log.md` path with `severity="error"` and affect the exit code. Bundles without `log.md` are unchanged. (#147)
- **Graph-report end-to-end suite**: `tests/test_graph_report_e2e.py` drives `run_graph_report` / `okf graph-report` against constructed Markdown fixtures so OKF-derived counts, two-run byte identity, output-tree isolation, portable outside-bundle paths, ranking tie-breaks, and fail-closed CLI exits stay an integration contract (#233).
- **`okf graph-report` / `run_graph_report` / `render_graph_summary`**: first-class CLI and library orchestrator that writes per-bundle `GRAPH_REPORT.md` / `graph.json` plus a selected-only cross-bundle `SUMMARY.md` rollup under a guarded output tree (default `wiki-graph-out/`), so maintenance stats can be generated without writing into bundle roots or `fleeting/` (#231).
- **`render_graph_report` / `render_graph_json` / `write_bundle_graph_artifacts`**: render a byte-stable per-bundle `GRAPH_REPORT.md` (volatile provenance injected by the caller) and a portable `graph.json` envelope from a `NormalizedBundleGraph` plus `BundleGraphAnalysis`, then write them under `<output>/<slug>/`, so later CLI/output-tree stages can emit Graphify-style artifacts without growing the analysis or model modules (#229).
- **`analyze_normalized_graph`**: stdlib-only structural snapshot (`BundleGraphAnalysis`) over a `NormalizedBundleGraph` — unique-edge density and degree stats, weakly connected components, linear-time articulation points, OKF PageRank/inbound rankings, and orphan/zero-degree diagnostic lists — so later report stages can consume deterministic analysis without NetworkX or recomputing OKF PageRank (#227).
- **`normalize_bundle_graph` / `acquire_normalized_graph`**: in-process composition of a `BundleGraph` and graph-annotated `BundleListing` into a portable unique-edge `NormalizedBundleGraph` (#225). Later report stages consume this library model instead of re-parsing concept bodies or shelling out to the `okf` CLI; disagreement between the two OKF fact sources, escaped-root node/problem/source paths, and wrong payload types raise `GraphModelError`. A broken or excluded target that resolves outside the bundle is kept as a portable relative path.

### Changed

- **Cache plugin and hook manager construction** (`okf_core.cache.SqliteCachePlugin`, `okf_core.hooks.get_hook_manager`): `SqliteCachePlugin(bundle, db)` now takes the `CacheDatabase` returned by `open_cache` and no longer creates directories, probes the schema, or runs DDL itself; `get_hook_manager` returns an `OkfPluginManager` (a `pluggy.PluginManager` subclass, so existing `pm.hook.*` call sites are unchanged) whose `cache_problems` tuple records why the cache plugin was not registered. `okf_core.cache.get_cache_plugin` is removed along with the private `_init_db` / `_schema_ready` / `_add_ctime_ns_column_if_missing` / `_configure_connection` helpers it wrapped; connection PRAGMAs live in `cache_db.py`. (#158)
- **`--no-refresh` does not create or rebuild `concept_fts`** (`okf search`, `okf unlinked-mentions`, `search_concepts(refresh=False)`, `find_unlinked_mentions(refresh=False)`): when no FTS index has been built yet these succeed with zero results instead of creating the `concept_fts` table, and `find_unlinked_mentions` now scans the bundle before opening its cache connection, matching `search_concepts`. The FTS index remains a derived overlay outside the versioned schema, rebuilt on the next refresh. A missing cache file is still initialized at the current schema version. (#158)
- **`okf graph-report` docs and guardrails**: README, orientation, CLI help, and graph-report docstrings now agree on the shipped flags, the gitignored `wiki-graph-out/` artifact tree, diagnostics-not-quotas reading, and the read-only/no-merge scope so generated output is not mistaken for wiki writes or onboarding criteria (#235).

### Fixed

- `parse_log` and `parse_index` no longer raise `ValueError` when an embedded link contains an autolink in its text (CCP-1048).
- **`markdown-it-py` floor raised to `>= 4.3`**: picks up 4.3.0's quadratic-time parsing security fixes. Retires `test_plan_rejects_content_that_tokenizes_differently_once_labelled`, whose fixture relied on a code-span bug 4.3.0 fixed (markdown-it-py#439) and which turned fresh CI installs red; a hypothesis search found no 4.3 replacement. (CCP-1047)
- **Search and migrate-db error channels** (`search_concepts`, `find_unlinked_mentions`, `migrate_cache`): an unreadable cache file, a leftover `concept_fts` on a SQLite build without FTS5, and a leftover `concept_fts` that cannot be queried now raise `SearchConfigError` (CLI exit 2) instead of leaking `sqlite3.Error`. `find_unlinked_mentions(refresh=False)` returns no suggestions when the persistent index is absent, instead of creating `temp.unlinked_mentions_fts`. `migrate_cache` wraps a filesystem error creating the cache directory as `CacheMigrationError`. (#158)
- **`apply_graph_report_output_file` / `run_graph_report` path-escape**: every graph-report write and stale unlink goes through one helper that `resolve()`s the final file path and refuses unless it is a strict descendant of `output_dir` and not equal to or inside a forbidden root, so a leftover `SUMMARY.md` or `<slug>/GRAPH_REPORT.md` symlink into a bundle cannot overwrite authoring files; the SUMMARY subset note is driven from the requested selection so a failed bundle is reported as omitted rather than as a user-requested subset (#231).

## [0.5.1] - 2026-08-19

### Changed

- **Supported OKF version raised to 0.2** (`SUPPORTED_OKF_VERSION` in `versions.py`): a bundle configuring or declaring `okf_version: "0.2"` is now accepted everywhere the version gate applies — `okf-core.toml` config validation and root-index write safety — and `okf index` emits a configured `"0.2"` in bundle-root frontmatter with unchanged force/preserve semantics. v0.5.0 already shipped the v0.2 write primitives (§5 provenance/trust/lifecycle stamping, §7 actor strings) while still rejecting `"0.2"` declarations as newer-than-supported, so this completes the adoption that release already documented. `"0.3"` remains rejected with the existing structured error; v0.1 bundles behave unchanged. Shape validation of hand-authored v0.2 frontmatter in `okf validate` is tracked separately (#221). (#220)

## [0.5.0] - 2026-08-19

### Added

- **`okf unlinked-mentions --apply` and `plan_link_suggestions_apply`/`apply_link_suggestions`**: writes selected `find_unlinked_mentions` link suggestions back into their source concept's body as standard inline Markdown links (`- [target_title](target_href)`), appended under a `## See also` section by default (`--heading`/`--heading-level` override it). `--select SOURCE_ID:TARGET_ID` (repeatable) restricts which discovered suggestions are applied; omitting it applies every discovered suggestion. Built on the new `plan_markdown_section_append` primitive (`patching.py`), which appends to a section's *existing* body instead of replacing it wholesale (reading the document exactly once via `plan_document_change_from_reader`, mirroring `plan_source_upsert`) and merges into an already-list-terminated section rather than opening a second, visually distinct list. A suggestion whose target already has a link in the section is skipped, so re-applying an overlapping selection is idempotent. `LinkSuggestion` gains a `target_title` field, and the new `link_suggestion_href()` computes the source-relative, percent-encoded link destination a suggestion would be written with. (#61)
- **Index drift check, wired into `okf validate`**: `diff_index(generated, committed)` (`index.py`) semantically compares a freshly regenerated index against a parsed committed `index.md`, reporting a concept added since the last regeneration, a stale entry whose concept no longer exists, a title/description that no longer matches the current concept, and a malformed hand-edited list item (consuming `parse_index`'s `IndexParseProblem` channel for the first time anywhere in the codebase). Entries are matched by `link`, not position, so a manually reordered but content-identical index reports clean. `validate_bundle()` now runs this check for every concept-bearing directory that has a committed `index.md`, using the same `entries_for_directory()`/`generate_index()` parameters `okf index` itself uses, and records findings keyed at the `index.md` path through the existing `ValidationFinding` channel -- no new output surface. Every finding is `severity="warning"`: index drift is advisory (a bundle may curate an index by hand) and never affects `okf validate`'s exit code. `_concept_directories` (private to `cli.py`'s `okf index`) is now the public `concept_directories()` in `index.py`, the directory-discovery counterpart `entries_for_directory()` (#69) already set the precedent for. (#200)
- **Per-type frontmatter field rules in profiles**: `ProfileConfig` gains `type_fields`, a `dict[str, TypeFieldsConfig]` parsed from `[profiles.<name>.type_fields.<type>]` TOML tables, letting a profile scope `required_frontmatter`/`optional_frontmatter` to a specific concept `type` rather than only globally. A type's effective required/optional field sets are the additive union of the profile-wide lists and that type's `type_fields` entry, so a type-specific entry can only add requirements or exemptions for that type -- it never drops the profile-wide baseline. `_validate_required_fields`/`_validate_no_undocumented_fields` (`documents.py`, extracted by #119) now look up the document's `type` against `profile.type_fields`; `validate_concept_document_with_profile`'s existing `is_directory_meta=True` exemption from required/unknown-field checks is unchanged. Documents of types with no `type_fields` entry, and bundles with no profile at all, validate exactly as before. (#50)
- **`plan_source_upsert`/`source_upsert` and `okf source-add`**: add or match one OKF v0.2 §5.1 `sources` provenance entry on a concept document, built directly on `plan_frontmatter_merge`'s (#195) canonical frontmatter engine and the #110 plan/apply contract. Identity is `id`, falling back to `resource`: an already-represented source is a semantic no-op -- the existing entry, and every other entry, is left completely untouched (not merged), while a genuinely new identity is appended, preserving list order and every unrelated frontmatter key (including the `usage_window` sibling). A malformed candidate entry or existing `sources` value is reported via `DocumentChangePlanningError` before any write. Replaces the v0.1 `# Citations` body-list framing this issue originally targeted, retargeted to v0.2's frontmatter-based provenance model. (#113)
- **Attribution consistency check (`check_attribution_consistency`), wired into `okf validate`**: joins each concept body's `[^label]` footnote references/definitions (spec §5.1) against its `sources[].id` frontmatter. A footnote label with no matching `sources[].id` is now reported as an `"error"` finding; a `sources[].id` no footnote ever cites is a `"warning"` finding, since an unreferenced source is legal. `ValidationFinding` gains a `line` field (the 1-based source line a finding pertains to, when known) so a finding's location is structured rather than embedded in its message text, and `okf validate`'s JSON output now includes `line` alongside `severity`/`message`/`field`. A footnote label is recognized only when it matches a restricted safe-slug shape (letters, digits, and hyphens); a `[^label]`-shaped construct outside that shape is not recognized as footnote syntax by this check at all -- see `attribution.py`'s module docstring for why this shape is required and how it makes label recognition immune to surrounding Markdown constructs (code spans, links, autolinks, HTML comments, escapes) by construction rather than by case-by-case handling. Image alt text is out of scope entirely and by design (documented limitation, not a bug): a `[^label]`-shaped construct inside `![...](...)` alt text -- exact-match or merely containing a label alongside other text -- is never recognized, since (unlike a link's text) an image's alt text lives on a nested token tree this check does not walk; a `sources[].id` cited only from image alt text always surfaces as the advisory "unreferenced source" finding as a result. (#197)
- **`log_append`/`plan_log_append` and `okf log-append`**: structure-free `log.md` append -- an agent supplies free-form prose (and an optional bold-label `kind`) and the library locates or creates the correct `## YYYY-MM-DD` section, preserves reverse chronology, and leaves every other entry untouched, so the caller never reads or parses `log.md` itself. Generalizes `plan_log_concept_move`'s (#136) fixed-shape "Moved" entry writer onto the same internals (`_insert_entry_for_date`, `_require_log_reconstructable`), now shared between both writers. Content/kind that can't be recorded as one flat, unambiguous entry -- multi-paragraph or otherwise non-flat content, an unrepresentable label, or content that would be misread as a labelled entry -- is rejected before any file is touched. Unlike the move writer, appended entries are never deduplicated. (#101)
- **Trust and lifecycle stamping**: `plan_stamp_generated`/`stamp_generated`, `plan_stamp_verified`/`stamp_verified`, `plan_stamp_status`/`stamp_status`, `plan_stamp_stale_after`/`stamp_stale_after`, and the matching `okf stamp-generated`/`okf stamp-verified`/`okf stamp-status`/`okf stamp-stale-after` CLI commands, all built on `plan_frontmatter_merge`'s (#195) canonical frontmatter engine and the #110 plan/apply contract. Each validates its actor string(s) (`<producer>/<version>` | `human:<id>` | `process:<id>`, spec §7) and ISO 8601 date/datetime value(s) before any write, raising `DocumentChangePlanningError` for a malformed one; an offset-naive datetime is also rejected, since every value this validates is compared against an offset-aware one downstream. `generated` (§5.2) and `status`/`stale_after` (§5.4/§5.5) are single-value fields whose no-op semantics come directly from the frontmatter engine's existing value-equality check. `verified` (§5.2) is append-only history: identity for its no-op decision is the exact `(by, at)` pair, not just `by` (unlike `source_upsert`'s single-field identity), since two checks by the same actor at different times are distinct events; an existing bare `{by, at}` mapping (spec's single-verifier shorthand) is normalized to a list only in memory, is never rewritten on a true no-op, and is upgraded to list form only when an event actually gets appended. `at` defaults to the real current UTC datetime when omitted, overridable for deterministic tests (the same pattern `plan_log_append`'s `date` parameter uses, #101). (#196)

### Changed

- **`logs.py`/`index.py` now parse and render through the shared `markdown_engine` module (#198's `MarkdownIt`/`mdformat.renderer.MDRenderer` engine, generalized into `src/okf_core/markdown_engine.py`) instead of each carrying its own escaping rules**: `parse_log`/`parse_index`/`render_log`/`generate_index` are behavior-preserving for well-formed input, but every previously-hand-rolled escaping path is replaced by the shared engine's own bracket/paren/backslash/quote escaping, which is more permissive and more correct than what it replaces -- `plan_log_concept_move` no longer rejects an `old` concept ID containing `[`/`]` or a `new` path with unbalanced `(`/`)` (previously `DocumentChangePlanningError`; now recorded correctly, since the shared engine re-escapes symmetrically on both read and write, unlike the retired per-module reconstitution). `src/okf_core/_markdown_inline.py` is deleted; its `render_linked_span`/`inline_token_source`/`token_line` helpers are superseded by `markdown_engine.render_span`/`token_line`. `IndexEntry`/`IndexSection`/`ParsedIndex` and `LogEntry`/`LogDateSection`/`ParsedLog` and every public function signature are unchanged. **Rollback disposition: roll-forward only past first use.** Reverting this change after a move recording a bracket-containing concept ID (e.g. `topics/old]`) or an unbalanced-paren `new` path has been logged corrupts that `log.md` entry on the pre-#199 code's next parse/render (dropped backslash, unmatched bracket) and likely breaks `_move_already_logged`'s equality-based dedup; any such entry must be manually fixed (or the log line hand-repaired) before reverting. (#199)
- **`plan_markdown_section_patch`/`plan_markdown_link_rewrite` moved to `okf-core`'s canonical Markdown output form**: both now parse the document to a `markdown-it-py` token tree, locate/mutate the target subtree (a section's body tokens, or a matching link's `href` attribute), and re-render through `mdformat.renderer.MDRenderer`, replacing the previous line-offset string splicer and the `markdown-it-py` inline/core rule instrumentation it depended on. Untargeted content survives an edit semantically (headings, lists, tables, code fences, link titles), not necessarily byte-for-byte: a document's first edit converges its whole Markdown body to canonical form (ATX headings, LF line endings, `mdformat`'s block spacing/bracket-wrapping/title-quoting conventions) per the Markdown-side amendment to `docs/decisions/0002-canonical-serialization-form.md`, the same one-time convergence-on-first-touch cost the YAML frontmatter engine already documents. A section-patch request whose body is already semantically present under the target heading remains a no-op that writes nothing. Adds `mdformat`/`mdformat-gfm` (GFM table support) as dependencies; the existing `markdown-it-py >= 3, < 5` pin is unchanged. (#198)

## [0.5.0-alpha.1] - 2026-08-10

### Fixed

- **`plan_frontmatter_merge` now canonicalizes untouched flow-style siblings on edit, not just targeted keys**: ADR-0002's "first touch canonicalizes the whole document" convergence guarantee (R-C2/R-C3) was only reaching the keys an update targeted — an untouched flow-style collection elsewhere in the same document survived unchanged indefinitely, because ruamel.yaml's round-trip loader records each mapping/sequence's original flow-vs-block style as a per-node hint that the dumper's own `default_flow_style` setting does not override. Frontmatter dumps now explicitly clear that hint across the whole loaded document before writing, so any edit brings the entire document to canonical block form as documented, while a merge that resolves to a no-op still never rewrites the file. (#195)
- **`plan_frontmatter_merge` no longer risks one document's failed merge corrupting another's**: the ruamel.yaml engine (#195) shared a single module-level `YAML` instance across every call; `YAML.dump`'s internal state is only cleared on its success path, so a dump failure on one document (e.g. an update value that slips past validation and can't be represented as YAML) left that shared instance poisoned, and the very next, unrelated document's dump silently returned `""` instead of raising — which parsed back to an empty-but-valid frontmatter mapping, producing a plan that would wipe the unrelated document's frontmatter undetected. Each frontmatter load/dump now gets its own fresh `YAML` instance, dump failures are caught and re-raised as `DocumentChangePlanningError` instead of escaping uncaught, and an update value's dumpability is pre-checked before any merge/write-path work proceeds (restoring the guard the previous span-splice engine's `_dump_yaml` pre-flight provided, which had no ruamel-engine equivalent). (#195)
- **`okf stable-id --write` and `okf index`/`move_concept`'s index refresh now go through the plan/apply safety envelope**: both previously wrote their target file directly, so a concurrent edit (or a target swapped for a symlink) between reading and writing could be silently discarded or written through. Both now refuse with a reported conflict and exit non-zero (`okf index`'s per-directory JSON result gains a `write_conflict` field) instead of overwriting unseen changes. As a side effect of routing through `apply_document_change`, `okf index` for a directory with zero entries and no pre-existing `index.md` now writes no file at all (an empty proposed body against a missing target is a no-op), where it previously always created an empty `index.md` unconditionally via `write_text`. (#194)
- **`okf index`'s per-directory result no longer misreports a refused write as a success**: when `write_conflict` is set, `entries` now reports `0` instead of the discarded, never-written body's candidate count, and the stderr summary prints only the conflict (plus a "not written" note) instead of also printing the `Wrote index.md ...` success line alongside it. (#194)

### Added

- **`log_concept_move` write primitive**: added `plan_log_concept_move`/`log_concept_move` to `logs.py`, recording a concept move as a `"Moved"`-labelled, dated `log.md` entry (`[old-concept-id](new-relative-path "moved to")`, capturing both the stable old ID and the literal new on-disk path) so a future fallback resolver (#130) can recover a concept's history after it moves. Re-logging an already-recorded move, or a no-op `old == new`, is idempotent rather than growing the log. This required extending `patching.py`'s `plan_document_change`/`apply_document_change` (#110) with an opt-in `allow_missing`/`original_exists` path so a bundle's very first move can be planned and applied against a `log.md` that doesn't exist yet, rather than requiring callers to pre-create an empty file. (#136)
- **`log.md` parsing, rendering, and loading**: added `parse_log`/`render_log`/`load_log` and the `LogEntry`/`LogDateSection`/`LogParseProblem`/`ParsedLog` dataclasses, giving callers a structured, spec-conformant view of a bundle's change-history log without hand-rolling Markdown parsing. Malformed date headings or entries are reported as `LogParseProblem`s and skipped rather than aborting the whole parse, so #136's upcoming merge/insert logic can build on a tolerant read path. (#145)
- **Markdown round-trip spike**: chose a canonical `mdformat`-based approach for the upcoming #148 patching refactor; see `docs/spikes/149-markdown-round-trip.md`. (#149)
- **Safe Markdown link target rewriting**: added `plan_markdown_link_rewrite` patch primitive to surgically rewrite inline Markdown link destinations in the concept body. (#127)
- **`okf move` CLI command and `plan_file_move`/`move_concept` primitives**: relocates a concept file within a bundle while rewriting inbound Markdown links in every referring file, preserving link-graph integrity across the move. `move_concept` also refreshes an existing `index.md` in the source and/or destination directory to reflect the move. (#69)
- **`entries_for_directory()` / `okf_version_for_index_write()`**: extracted from `okf index`'s internal logic into reusable `index.py` primitives, so other callers (e.g. `move_concept`) can regenerate a single directory's `index.md` without reimplementing its directory/subdirectory bookkeeping. (#69)
- **Cyclomatic complexity linting**: `ruff`'s `C901` (mccabe) rule enabled with `max-complexity = 14` as part of `just lint` / CI. (#125)
- **Unused-argument linting**: `ruff`'s `ARG` rule family enabled as part of `just lint` / CI, catching parameters that are declared but never read. `ignore-variadic-names` is scoped on so a `*args`/`**kwargs` catch-all in a test fake or `monkeypatch` target isn't flagged just for matching a wider real signature. (#172)
- **`hypothesis`-based round-trip property tests**: added `hypothesis` to the `test` extra, plus a shared `deadline=None` settings profile in `tests/conftest.py` (CI runners are slower and less consistent than local machines, so a locally-tuned deadline would just be a source of flaky failures, not a real regression signal). Covers `render_linked_span`/`_render_suffix_span` (`_markdown_inline.py`/`index.py`) and `_build_move_entry` (`logs.py`) against markdown-significant characters (`[`, `]`, `(`, `)`, unbalanced parens, backslashes, double quotes) beyond what hand-picked examples reach, surfacing a previously-untested representability gap: CommonMark's unencoded link-destination grammar has no way to write "empty destination, then a title", so an empty href can't carry a title through either function's output. `AGENTS.md` now requires this test pattern for any future function that interpolates a dynamic value into Markdown link/reference syntax. (#173)
- **`match`-exhaustiveness linting**: `mypy`'s `exhaustive-match` error code enabled repo-wide via `[tool.mypy] enable_error_code` in `pyproject.toml`, so a `match` statement missing a case for an enum member becomes a CI failure instead of silent runtime fallthrough. (#145)
- **`okf graph-repair` CLI command and `plan_graph_repair`/`repair_graph` primitives**: repairs broken concept links whose target moved, via a new pluggable `okf_fetch_moved_concept_path` hook; links left unresolved (no plugin registered, a registered plugin returned `None` for that concept ID, its resolved path can't be expressed in the link's original style, or a `DocumentChangePlanningError` in one referring file) are reported with a distinguishing reason rather than aborting the run. (#63)
- **`freezegun` added to the `test` extra**: `AGENTS.md`'s Testing Guidelines now require any test that exercises date/time-boundary logic to freeze time explicitly (e.g. via `freeze_time`) instead of reading the real clock at test-run time. `test_plan_uses_real_today_by_default` (`tests/test_log_writing.py`) — previously bounded against flakiness by snapshotting the real UTC date before and after the call, which suppressed failures near a day rollover without ever exercising the rollover itself — now freezes an instant in the last minute of a UTC day and asserts the plan's date matches it exactly. (#174)
- **`check_readme_exports.py` CI check**: added `.github/scripts/check_readme_exports.py`, wired into `just ci` (`check-readme-exports` recipe) and the `lint-and-format` GitHub Actions job, comparing every `okf_core` name README.md documents (via `okf_core.NAME` prose, `from okf_core import (...)` code blocks, and call-signature spans in the "Python Library API" section) against `okf_core.__all__`. This is the regression guard for the exact class of bug PR #163 fixed — a primitive documented in README.md but missing from `__all__`, so importing it as documented raised `ImportError` — catching it automatically instead of relying on a future review to notice by hand. (#175)
- **Branch coverage and a coverage-diff CI gate**: enabled `[tool.coverage.run] branch = true` in `pyproject.toml` and added a PR-only `coverage-diff` GitHub Actions job plus a matching `just coverage-diff` recipe (wired into `just ci`), running `pytest --cov-branch` and gating `diff-cover` on the PR's new/changed lines (`--fail-under=90`). Line coverage alone was repeatedly found hiding untested error branches across this milestone's postmortem (e.g. #145's `parse_log` fixes); branch coverage catches an exercised-but-unbranched `if`/`except` that line coverage reports as fully covered, and scoping the gate to diff-changed lines (rather than the whole-codebase aggregate) means it flags newly-introduced gaps without blocking on pre-existing debt. `pytest`/`just test` stay plain — coverage collection is opt-in via `just coverage-diff`, not part of every test run. (#176)
- **Postmortem delivery-loop design spike**: chose a manual-plus-milestone-close trigger, a fixed three-source evidence set (session handoff, PR review-comment history, milestone-filtered issue lists), and scoped `general-purpose` Agent dispatch (no new agent type) for a future repeatable delivery-loop postmortem process, reusing `deliver-milestone`'s "Stay thin" and diagnostic-dispatch patterns rather than a parallel approach; see `docs/spikes/177-postmortem-delivery-loop-design.md`. (#177)

### Changed

- **`plan_frontmatter_merge`'s YAML engine replaced with `ruamel.yaml` round-trip parse/mutate/dump, output moves to `okf-core`'s documented canonical form**: the previous engine spliced replacement text directly into byte spans located via PyYAML's composer, which made every formatting detail of untouched frontmatter load-bearing and left no room to fix that engine's own quirks (e.g. an inline scalar replaced with a list produced an ugly forced flow-style rewrite). The new engine loads frontmatter into a mutable round-trip document, applies targeted key updates in place, and re-serializes it, so key order and comments on untouched keys survive by construction rather than by careful span bookkeeping, output is always block-style with LF line endings (ADR-0002), and a non-canonical-but-conformant input converges to canonical form on its first edit instead of requiring a precondition reformat. `plan_frontmatter_merge`'s public contract (accepted update value types, no-op detection, alias-linked-key rejection) is unchanged. (#195)
- **ADR mechanism established; delivery-loop instructions aligned with the v0.5.0 re-plan**: added `docs/decisions/` as the project's architecture-decision-record mechanism and updated the milestone-planner/reviewer/approver instructions and `AGENTS.md` to stop enforcing the byte-identical-preservation contract the re-plan found was never actually required. (#193)
- Reduced cyclomatic complexity of `validate_concept_document_with_profile` and `build_context_pack` below the lint threshold via helper extraction; no behavior change. (#119, #123)
- Reduced cyclomatic complexity of `scan_bundle`, `build_bundle_graph`, `find_unlinked_mentions`, `generate_index`, and the `okf index` CLI command below the lint threshold by extracting staged helpers, retiring their grandfathered `noqa: C901` suppressions; no behavior change. `AGENTS.md` gains a Code Structure section codifying the extraction patterns so new code stays under the budget. (#118, #120, #121, #122, #124)

### Fixed

- `parse_log()` now reports a `LogParseProblem` for a labelled bullet with no prose after the colon (e.g. `* **Update**:`), matching the same skip-and-report behaviour already documented for label-less empty entries. The empty-text check previously only fired when no `**Word**:` label was present, so a labelled bullet with nothing after the colon silently produced a `LogEntry` with empty `.text` instead of being surfaced as malformed input. (#145)
- `parse_log()` no longer silently drops content around bullet entries: a "loose" bullet item's second and later paragraphs are now folded into that entry's `.text` instead of vanishing, and a non-bullet paragraph placed directly under a date heading or a nested sub-bullet inside an entry — both cases the flat `LogEntry` model can't represent — are now reported as `LogParseProblem`s and skipped instead of disappearing untraced. (#145)
- `parse_log()`'s stray-block detection under a date heading is now generalized from bare paragraphs to any block-level construct the flat `LogEntry` model can't represent — fenced/indented code blocks, thematic breaks, sub-headings, raw HTML blocks, and blockquotes were previously discarded with zero diagnostics (the two fixes above only caught paragraphs and nested sub-lists); each is now reported as a `LogParseProblem` instead of vanishing. Also documents a related CommonMark quirk: an HTML block with no blank line before a following bullet absorbs that bullet into the same block before `parse_log` ever sees it as a list, so the entry still cannot be recovered, but the loss is now surfaced as a `LogParseProblem` rather than silent. (#145)
- `parse_log()`'s title-capturing `h1` branch no longer bypasses the stray-block classifier above: an `h1` (ATX or setext) placed directly under an already-open `## YYYY-MM-DD` date heading used to short-circuit past the generalized stray-block check added for other block types, so it either vanished with zero `LogParseProblem`s (if a real title was already captured) or got silently misattributed as `ParsedLog.title` (if no title had been seen yet) — the latter being active data corruption, not just a missed diagnostic. `h1` is now only ever claimed as the document title while no date section has opened yet; once one has, it falls through to the same stray-block handling as any other out-of-place heading. (#145)
- `build_bundle_graph()` now percent-decodes Markdown link hrefs before resolving them against on-disk concept paths, so a link to a path containing a space or other percent-encoded character (e.g. `[old](old%20file.md)`) is no longer treated as broken. (#69)
- `parse_log()` no longer loses track of a stray `h1` that appears after a *malformed* date heading (as opposed to a valid one, fixed previously): a valid date section, a later malformed one, and the pre-first-heading preamble all collapsed onto the same `current_date is None` signal, so an `h1` in the malformed-section position was indistinguishable from legitimate preamble content and could be silently dropped or misattributed as `ParsedLog.title`. The top-level dispatch loop is now driven by an explicit three-state `_SectionState` (preamble / in a valid section / in a skipped section) over a pre-partitioned list of top-level blocks, with every (state, block-kind) combination handled by its own case — removing the class of bug where an unclaimed token silently fell through to a default no-op, not just this one instance of it. (#145)
- `parse_log()` no longer silently drops unexpected content nested *inside* a list item: the same bug class fixed above for top-level blocks under a date heading also applied one level deeper, where only a nested bullet list was ever special-cased, so an ordered sub-list, a fenced or indented code block, a thematic break, a blockquote, a heading, or raw HTML block appearing after an entry's own text vanished with zero `LogParseProblem`s. Each is now reported and skipped the same way a top-level stray block is, without corrupting the entry's own captured text or any sibling entry. (#145)
- `render_linked_span()` (shared by `parse_log`'s entry-prose rendering and `parse_index`'s description rendering) now preserves a link's optional title attribute, e.g. `[text](href "title")`, instead of silently dropping it and re-emitting only `[text](href)`. Both call sites already documented embedded links as "preserved verbatim," and the upcoming `log_concept_move` format (#136) plans a titled link (`[old-id](new-id "moved to")`), so a dropped title would have been a silent round-trip data loss once that lands. (#145)
- `plan_log_concept_move()` no longer derives its proposed `log.md` content from a separate, earlier read of the file than the one `plan_document_change` hashes as the plan's baseline: a concurrent edit landing between those two reads could pass the apply-time hash check (which only compared against the later read) while still being silently discarded, since the proposed content reflected the earlier one. `plan_document_change_from_reader`, a new sibling of `plan_document_change` in `patching.py`, closes this by having callers derive their proposed content from within the same read the plan hashes, rather than supplying an already-computed string; `plan_log_concept_move` now uses it instead. (#136)
- `plan_log_concept_move()` now refuses to plan against an existing `log.md` that `parse_log` reports any `LogParseProblem` against, raising `DocumentChangePlanningError` instead of proceeding. `render_log(parse_log(...))`'s re-render has no way to reconstruct content the parser couldn't represent (a stray block under a date heading, an unexpected nested block in an entry, a malformed date heading, ...), so silently rewriting such a log would permanently delete that content — a real risk for any `log.md` not written exclusively by this code path (hand-edited, written by an older tool, or just containing a typo). A missing or already-empty `log.md` is unaffected, since `parse_log("")` never reports problems. (#136)
- `plan_document_change_from_reader` is now re-exported from `okf_core` (`from okf_core import plan_document_change_from_reader`), matching every other `patching.py` planning primitive (`plan_document_change`, `plan_file_move`, `plan_frontmatter_merge`, `plan_markdown_link_rewrite`, `plan_markdown_section_patch`). It had been documented in README.md as part of that surface since its introduction but was missing from `okf_core/__init__.py`'s imports and `__all__`, so importing it as documented raised `ImportError`. (#136)
- `plan_log_concept_move()` now rejects an `old` concept ID containing `[` or `]` with `DocumentChangePlanningError`, rather than embedding it unescaped as the move entry's Markdown link text. `paths.py`'s concept ID validation permits both characters, but an unescaped `[`/`]` there breaks the emitted link's own delimiter matching, corrupting both `parse_log`'s later read of the entry and `_move_already_logged`'s dedup comparison. Escaping was considered and rejected in favor of rejection: `logs.py`'s parser reconstructs entry text from parsed tokens on every read and does not re-escape brackets found in already-parsed link text, so an escaped-on-write entry would stop comparing equal to itself after a read/render round trip. (#136)
- `apply_document_change()` now detects a bundle-relative ancestor directory that was swapped for a symlink between planning and apply for a plan built with `allow_missing=True` (i.e. the target didn't exist yet at planning time), the same protection `plan_document_change`'s existing-target apply path already had. Previously only `plan.path.exists()`/`.is_symlink()` were checked before creating the file, which missed the case where the swapped ancestor's resolved target has nothing at the final filename yet — letting the file be created outside the bundle root through the symlink instead of being rejected as a conflict. (#136)
- `plan_log_concept_move()` now rejects a `new` relative path containing an unbalanced `(` or `)` with `DocumentChangePlanningError`, rather than embedding it unescaped as the move entry's Markdown link destination. The `old`-side bracket check added above only ever covered link *text*; the href side had the same class of bug and, unlike the bracket case, was not hypothetical — `normalizeLink` leaves parens untouched and `path_to_concept_id`/`_resolve_move_target` don't reject them, so a real on-disk path like `topics/foo)bar.md` silently truncated the recorded destination at the first `)` while `parse_log` reported zero problems against the result. Balanced parens (e.g. `topics/foo(bar)baz.md`) are left alone, since CommonMark's link-destination grammar consumes those as one href correctly. (#136)
- `plan_document_change_from_reader()`'s `build_proposed_content` callback result is now type-checked the same way `plan_document_change()` already checks its own `proposed_content` argument: a callback that returns something other than `str` (e.g. `None` from a missing `return`) now raises `DocumentChangePlanningError` instead of a raw `AttributeError` once the value reaches UTF-8 encoding. (#136)
- `plan_document_change()`/`plan_document_change_from_reader()` called with `allow_missing=True` now reject a target whose parent directory doesn't exist (or isn't a directory), raising `DocumentChangePlanningError` at plan time instead of returning a plan `apply_document_change` can never actually apply — its `tempfile.mkstemp` call needs that directory to already exist, and previously only failed with a raw `FileNotFoundError` once a caller tried to apply the unusable plan. (#136)

## [0.4.2] - 2026-07-11

### Fixed

- `okf context` (and any `build_bundle_graph()` call made without a precomputed manifest) no longer fails intermittently with `sqlite3.OperationalError: database is locked`. The graph phase opened a write transaction and then ran a nested `scan_bundle()` on a second connection to the same cache database, which deadlocked against the first — deterministically, even against a freshly created cache. Scan and graph phases now buffer their writes and hold the write lock only for a brief flush at phase end, so the nested scan no longer contends with the enclosing graph phase.
- Reduced SQLite cache lock contention more broadly: warming an already-current cache is now read-only and takes no write lock, PageRank rows are rewritten only when their value changes, connections run in autocommit mode with `synchronous = NORMAL` and a longer `busy_timeout`, and schema initialisation performs no writes once the cache exists.

## [0.4.1] - 2026-07-04

### Added

- **`okf unlinked-mentions` CLI command**: exposes deterministic unlinked concept-title suggestions as structured CLI output. (#96)
- **`okf orient` CLI command**: provides essential onboarding guidance and discovery pointers for developers and automated agents. (#97)
- **`--recurse` flag for `okf index`**: recursively generates `index.md` files for the target directory and all nested concept-bearing subdirectories. (#94)

### Fixed

- `okf index` now reports files excluded by `reserved_filenames`, clarifying zero-entry indexes caused by reserved root files. (#93)
- `find_unlinked_mentions` no longer suggests links based only on code regions or Markdown link destinations. (#95)
- Resolved SQLite concurrent write locks by adjusting PRAGMA configuration order and write-safety retries. (#98)
- Fixed tag name reference usage in the GitHub Actions publish workflow. (#91)

---

## [0.4.0] - 2026-06-28

### Added

- **SQLite cache** (`okf_cache_dir` config key): opt-in hook-driven cache for manifest scan results and resolved link graphs. Skips file reads, YAML parsing, and link extraction on cache hits. Required by FTS5 search, PageRank, stable ID, and unlinked-mention detection. (#79)
- **FTS5 full-text search**: `search_concepts(bundle, query)` and `okf search` CLI command backed by a SQLite FTS5 index maintained in the cache database. Supports all FTS5 query operators. (#9)
- **`find_unlinked_mentions(bundle, *, refresh=True) -> UnlinkedMentionsResult`**: detects places where a concept's body mentions another concept's title in plain text without a Markdown link. Results include annotated FTS excerpts; non-fatal read/parse errors are collected in `result.problems` rather than raised. New public types: `LinkSuggestion`, `UnlinkedMentionsResult`. (#56)
- **PageRank scores and orphan detection**: `ConceptListing.pagerank` populated when a cache is available; `BundleListing.orphans` is the set of concept IDs with no inbound or outbound links. (#57)
- **Opt-in stable ID field** (`stable_id_field` bundle config): frontmatter key indexed in the cache to support rename tracking and link repair in downstream pipelines. New CLI command `okf stable-id [CONCEPT_ID] [--force] [--write]`. (#60)
- **`okf --version`** at the root CLI entry point. (#81)
- **Consistent `--quiet` / `-q` flag** on `scan`, `validate`, and `index`: suppresses all output and relies solely on exit code. (#81)
- **Search scaling benchmark** (`scripts/benchmark_search.py`, `just benchmark-search`): generates a 1,000-concept synthetic bundle and measures cold build, warm refresh, and FTS query latency. Excluded from CI. (#58)

### Changed

- `justfile` refactored to support Windows (`cmd.exe`) natively via platform-specific private recipes; no WSL or shell shebang required. (#81)

### Fixed

- `actionlint-py` split into its own `[actionlint]` optional dependency group; `just install` falls back to a system `actionlint` binary when present, avoiding binary-download failures in network-restricted environments. (#56)
- Generated `index.md` files are always written with LF line endings regardless of platform. (#81)

---

## [0.3.0] - 2026-06-25

### Added

- **`_directory.yml` sidecar support**: directory-level metadata loaded from `_directory.yml` (or `_meta.yml`) files alongside concepts. (#48, PR #65)
- **`okf validate --quiet` / `-q`**: suppress JSON output and rely on exit code. (#49, PR #66)
- **Python 3.12 and 3.13 support** with a multi-version CI test matrix. (#51, PR #67)
- **`okf list-concepts --with-content`**: include raw Markdown body in listing output for clean corpus export. (#59, PR #70)
- **`okf list-bundles`**: discover and list all configured bundles from the project config. (#71, PR #74)
- **`title` attribute on `MarkdownLink` and `ConceptLink`**: exposes the optional Markdown link title `[text](url "title")`. (#64, PR #75)
- **ruff and mypy coverage** extended to `src/`, `tests/`, and CI scripts. (#72, PR #73)

### Fixed

- `list-bundles` output sorted deterministically by bundle name. (#76, PR #77)

---

## [0.2.1] - 2026-06-24

### Added

- **`okf context` CLI command**: builds deterministic context packs from seed concept IDs. Supports repeatable `--seed`, `--depth`, `--direction` (`outbound` | `inbound` | `both`), and `--budget-chars`. Emits structured JSON with resolved seeds, entries, omitted concept IDs, and problems. (#52)

### Fixed

- `okf index` no longer clobbers a bundle whose root `index.md` declares an unsupported or unparsable future OKF version. (#47)
- `okf_version` frontmatter is preserved in root `index.md` when the config omits `okf_version` and the existing declaration is valid. (#47)
- `--force` flag added to `okf index` to intentionally overwrite a supported existing root version declaration. (#47)

---

## [0.2.0] - 2026-06-24

### Added

- **Concept graph traversal**: `build_bundle_graph()` builds a deterministic link graph from concept documents. `backlinks_to()` and `neighborhood()` support depth-limited bidirectional traversal. `okf graph` CLI command outputs full graphs or concept neighbourhoods as structured JSON, flagging broken internal links.
- **Bundle listings and seed discovery**: `list_concepts()` scans a bundle and identifies entry-point seeds. `okf list-concepts` CLI command with link/backlink counts.
- **Context pack assembly**: `build_context_pack()` assembles ordered concept content from explicit seeds with a configurable character-budget (`budget_chars`). Omitted concept IDs reported in output.
- **Scan snapshot caching**: raw Markdown cached on `ConceptManifestEntry` during scan; reused for graph construction and context assembly, reducing file reads from up to 3 to exactly 1 per run.
- **Robust index parsing**: replaced custom regex parser with a tokenized Markdown parser (`markdown-it-py`). Handles nested list depth, inline formatting (code, links, bold), and is more resilient to non-standard index layouts.

### Fixed

- Windows universal-newline translation caused character-count mismatches in raw content reads.
- `mypy` incorrectly parsed comments as type comments in some cases.
- TOML config paths with backslashes failed in tests on Windows.

---

## [0.1.1] - 2026-06-23

### Fixed

- CLI JSON serialization now handles `MappingProxyType` and `frozenset`/`set` from frozen manifest structures via a dedicated `JSONEncoder`. Affected `okf scan`, `okf validate`, and `okf index`.

---

## [0.1.0] - 2026-06-22

Initial release.

### Added

- **`load_config()` / `discover_config()`**: discovers `okf-core.toml` upward from cwd; supports `[defaults]`, `[taxonomy]`, `[profiles.<name>]`, and `[bundles.<name>]` tables. Unknown keys fail closed.
- **`parse_concept_document()` / `serialize_concept_document()`**: round-trip YAML-frontmatter Markdown; tolerates missing optional fields, rejects invalid YAML.
- **`concept_id_to_path()` / `path_to_concept_id()`**: deterministic bundle-relative addressing; rejects path traversal, reserved filenames, and invalid extensions.
- **`scan_bundle()`**: returns a deterministic `BundleManifest` with concept ID, path, SHA-256, mtime, size, and frozen frontmatter. Malformed documents reported as structured problems rather than aborting the scan.
- **`validate_concept_document()`**: base OKF conformance checks.
- **`validate_bundle()`**: whole-bundle validation with optional profile rules (required fields, taxonomy type checks).
- **`generate_index()` / `parse_index()`**: produce and parse conformant `index.md` files; entries grouped by type and sorted alphabetically; round-trips without loss.
- **CLI (`okf`)**: `scan`, `validate`, `index` commands. JSON to stdout, summary to stderr, exit 2 on config/usage errors.

[Unreleased]: https://github.com/xchewtoyx/okf-core/compare/v0.6.1...HEAD
[0.6.1]: https://github.com/xchewtoyx/okf-core/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/xchewtoyx/okf-core/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/xchewtoyx/okf-core/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/xchewtoyx/okf-core/compare/v0.5.0-alpha.1...v0.5.0
[0.5.0-alpha.1]: https://github.com/xchewtoyx/okf-core/compare/v0.4.2...v0.5.0-alpha.1
[0.4.2]: https://github.com/xchewtoyx/okf-core/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/xchewtoyx/okf-core/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/xchewtoyx/okf-core/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/xchewtoyx/okf-core/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/xchewtoyx/okf-core/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/xchewtoyx/okf-core/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/xchewtoyx/okf-core/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/xchewtoyx/okf-core/releases/tag/v0.1.0
