# AGENTS.md

This file is contributor guidance for humans and LLM coding agents working
inside the `okf-core` repository. It is not a prompt template for projects that
consume `okf-core`.

## Developer Setup

- Always develop and run tests within a local virtual environment named `.venv` to prevent package pollution.
- Note: Developer environment bootstrapping (`just install`) requires Python 3.11+ to utilize the standard library's `tomllib` and avoid dependency workarounds in development. Runtime compatibility for consuming projects still fully supports Python 3.10+.
- Install [`just`](https://just.systems/) for a simpler command surface. If unavailable, use the manual steps below instead.
- Bootstrap the environment and dependencies using:
  ```sh
  just install
  ```
  This creates `.venv` and installs the package with test dependencies. `just` recipes invoke the venv Python directly so no manual activation is needed for `just fmt`, `just test`, etc. For interactive use (e.g. a Python shell), activate with `source .venv/bin/activate`. Equivalent manual steps:
  ```sh
  python3 -m venv .venv
  source .venv/bin/activate
  python -m pip install -e ".[test,dev]"
  ```

## Project Shape

- Implement `okf-core` as a Python package.
- Use `src/okf_core` for package code.
- Use `tests` for pytest coverage.
- Keep the package usable as a library first, with CLI behavior layered on top.
- Use `okf-core.toml` as the default project configuration convention.

## Design Constraints

- Keep `okf-core` aligned with the public OKF v0.3 specification:
  https://github.com/open-knowledge-format/open-knowledge-format/blob/main/SPEC.md
- For spec-sensitive work, cache the spec content to `.agent-cache/SPEC.md`
  if it is not already present, then consult that local copy while working.
  `.agent-cache/` is local agent/development state and must not be committed.
- Use the upstream reference path implementation as context for concept ID and
  path behavior:
  https://github.com/GoogleCloudPlatform/knowledge-catalog/blob/main/okf/src/enrichment_agent/bundle/paths.py
- Treat these OKF v0.3 sections as authoritative for current MVP behavior:
  Section 2 Terminology, Section 3 Bundle structure, Section 3.1 Reserved
  filenames, Section 4 Concept documents, Section 4.1 Frontmatter, Section 5
  Provenance/trust/lifecycle, Section 6 Cross-linking and paths, Section 7
  Actor convention, Section 8 Index files, Section 9 Log files, Section 11
  Conformance, and Section 12 Versioning.
- Behavior must always be capable of reduction to the base OKF specification.
  No extension introduced by this repository should be mandatory, or
  fundamentally change base OKF concepts such as bundle, concept ID, reserved
  files, or frontmatter tolerance.
- Keep behavior configurable and layout-agnostic so different repositories can
  use different OKF roots, document taxonomies, and path conventions.
- **Progressive Disclosure:** Design user/agent interfaces and documentation (such as the `orient` guide) to prioritize progressive disclosure. Focus orientation texts on the absolute essentials required to get started (e.g., core concept structure, discovery/listing/validation), and provide discovery pointers (such as command `--help` menus and README references) for advanced options and configuration, rather than duplicating comprehensive details inline.
- Do not reinvent mature infrastructure. Prefer well-supported Python libraries
  for parsing, validation, CLI surfaces, plugin/hook dispatch, and workflow
  orchestration when they fit the project constraints. Build `okf-core` code
  where OKF-specific behavior is the value.
- Do not add mandatory direct LLM API calls, funded API token requirements, or
  hosted model dependencies.
- Treat agent-facing examples for consuming projects as optional templates only.
  Keep them outside this root `AGENTS.md`, for example under
  `examples/agent-instructions/`.
- Preserve unknown OKF frontmatter fields unless a change explicitly targets
  them.
- Keep OKF consumption and conformance permissive even when a focused mutation
  API supports only a documented subset of replacement values. Preserve
  untargeted valid frontmatter, and report unsupported requested mutations as
  operation errors rather than document or bundle conformance failures.
- Prefer deterministic parsing, validation, indexing, graph, and patch logic
  over agent interpretation.
- Keep agent runtimes and workflow orchestrators optional. For example,
  LangGraph may be an integration target for consuming projects, but should not
  become a required core dependency unless a future issue explicitly justifies
  that tradeoff.
- Avoid over-engineering type/schema validation within core validation APIs. Core validation must focus on base OKF conformance (like the `type` string) and simple presence/non-emptiness checks for profile-required fields, leaving rich type/schema enforcement to the consuming project or custom workflow hooks.
- **Opt-in Bundle Extensions:** Any non-standard or tool-specific configuration settings (such as `stable_id_field`) must be restricted to bundle-level configuration and explicitly excluded from `ProjectDefaults`. This ensures that global defaults remain strictly compliant with the base OKF specification, and any extensions must be opted-into explicitly per bundle.
- **`pluggy` hook naming convention:** All hook names must follow the `okf_verb_noun` pattern.
  Use `start`/`end`/`abort` as the verb for whole-phase lifecycle hooks (called once at the
  beginning/end/failure of a scan or graph build transaction, e.g. `okf_start_scan`,
  `okf_end_graph`). Use `fetch` as the verb for substitution/caching hooks (which return
  a value or `None` to bypass core computation, e.g. `okf_fetch_scan_concept`,
  `okf_fetch_moved_concept_path`). Use `enter`/`exit`
  as the verb for per-item observation hooks (called symmetrically for observation/metrics,
  always firing, e.g. `okf_enter_scan_concept`, `okf_exit_resolve_links`).
- **Surface problems explicitly; never fail silently.** When a function
  encounters input it cannot process (malformed data, spec violations, missing
  required fields), expose the problem through a structured return channel.
  Preferred channels in order:
  1. **Named-dataclass return** — for functions that produce collections or
     generated output. Mirrors `scan_bundle`'s `BundleManifest` pattern: return
     a frozen dataclass with named fields (e.g. `.body` and `.problems`, or
     `.concepts` and `.problems`) so callers access results by name and the
     return type can gain fields without breaking call sites. Use when the
     caller should always see what was skipped, even if they choose not to act
     on it.
  2. **Raised exception** — for functions where any failure makes the result
     meaningless (e.g. `parse_concept_document`, `load_config`). Use a
     domain-specific exception type already established in the module.
  3. **Callback / hook** — only when the caller explicitly opts in and
     silent-skip on no-callback is documented and acceptable.
  Do not use `logging.warning()`, `warnings.warn()`, or `print()` as the
  primary problem channel — they are invisible to library callers and
  untestable without patching.

## Decision Records

Before starting design or architecture work — anything that chooses a
direction rather than just implementing an already-decided one — read
`docs/decisions/README.md` and scan the ADRs it indexes. They record
decisions that were expensive to reach once and should not be re-litigated
from scratch on every issue that touches the same territory (e.g. the
serialization-engine direction in ADR-0001/ADR-0002). An implementation that
contradicts an accepted ADR is a review finding
(`.claude/agents/milestone-reviewer.md`'s ADR-divergence check), not a
matter of implementor discretion; a `PROPOSED` (not yet `ACCEPTED`) ADR
section is documented direction, not yet binding.

**One sanctioned Markdown engine (#199):** `src/okf_core/markdown_engine.py`
is the one place where Markdown-significant-character escaping/unescaping and
Markdown-it token parsing/rendering happen. `patching.py`, `logs.py`, and
`index.py` all read/write Markdown-side content through it (its shared
`MARKDOWN` parser instance, `render_markdown_tokens`/`render_inline_children`/
`render_span`, and the `link_children`/`text_children` builders) rather than
each carrying its own escaping rule set or hand-rolled inline-token
reconstitution — the four independent implementations this replaced
(`index.py`'s `_md_escape`, the retired `_markdown_inline.py`'s
`_escape_title`, and `logs.py`'s pair of input-rejecting guards) are the
concrete "N places to re-fix one design
decision" problem this rule exists to prevent. This does not mean a single
shared block-walk across formats: `logs.py`'s date-sectioned entry state
machine and `index.py`'s heading-sectioned entry walk remain separate,
format-specific structural parsers (their shapes genuinely differ) —
`markdown_engine.py`'s scope is the parse/render/escape primitives beneath
that structural layer, not the structural layer itself. A new hand-rolled
escaping or ad-hoc Markdown-source-reconstitution helper anywhere else in
the codebase is an architecture finding in review, not a matter of
implementor discretion.

## Code Structure

These rules exist to stop cyclomatic complexity from accumulating in the first
place, rather than being refactored out later (as the v0.5.1 sweep — #118,
#120–#122, #124 — had to do). They interact with the complexity budget in
Testing Guidelines: code written this way stays under the C901 threshold
naturally.

- **Collector loops delegate per-item work.** A loop that walks a collection
  accumulating results and problems should call a per-item helper returning
  `(result | None, problem | None)` (or a small result/problems tuple); the
  loop body itself only dispatches hooks and appends. The "surface problems
  explicitly" rule above means per-item processing legitimately carries several
  `except`/validation arms — put those branches in the helper, not the loop.
  Exemplars: `_resolve_entry_links` and `_collect_linked_pairs_and_prose` in
  `graph.py`, `_find_stable_id_conflicts` in `manifest.py`.
- **A comment introducing a block is a function name in disguise.** If a block
  under a stage comment (e.g. `# Check for duplicate stable IDs`) has its own
  local state and reports into a shared `problems` list, write it as a named
  helper returning its results and let the enclosing function orchestrate.
  Structure multi-stage pipelines as orchestrator + stage helpers from the
  first draft — not as a refactor after the function is already over budget.
  Exemplars: `_group_entries` / `_load_directory_metadata` /
  `_subdirectory_entries` under `generate_index` in `index.py`.
- **CLI commands are thin adapters**: option parsing and validation, one or two
  library calls, then output formatting and exit codes. Any traversal,
  matching, or content-generation loop growing inside a `cli.py` command body
  belongs in a library module or a module-level helper with explicit
  parameters — history shows CLI-embedded logic ends up needed by the library
  anyway (`entries_for_directory` had to be extracted from `index_cmd` when
  `move_concept` needed it, #69).
- **Check complexity at draft time.** Run
  `python -m ruff check --select C901 <touched files>` as soon as a first
  draft compiles, while restructuring is cheap — do not discover it at
  `just ci` time and bolt on a `noqa`.

## Changelog

The project uses `CHANGELOG.md` at the repo root following the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) format.

- The `[Unreleased]` section at the top accumulates entries for work merged to `main` but not yet tagged. Add entries there as features and fixes land, not at release time.
- On release, rename `[Unreleased]` to the new version with its date (e.g. `## [0.5.0] - 2026-09-01`), add a fresh empty `[Unreleased]` section above it, and add a comparison link at the bottom of the file.
- Use the standard Keep a Changelog categories within each version block: `### Added`, `### Changed`, `### Deprecated`, `### Removed`, `### Fixed`, `### Security`. Only include a category heading if it has entries.
- Each entry should be a single bullet naming the feature or fix, the public API surface affected if any, and the closing issue number in parentheses.
- Do not restate what the diff already shows. An entry should give a reader enough context to understand what changed and why it matters, not describe the implementation.

## Delivery Rules

- Tests are mandatory for delivered behavior.
- User-facing behavior changes must update `README.md`, `src/okf_core/orientation.py`,
  any affected CLI command help strings, and function docstrings in the same commit.
  After editing any of these, search for all references to the changed functionality,
  commands, or parameters across `README.md`, `AGENTS.md`, `src/okf_core/orientation.py`,
  CLI help strings, and module/function docstrings to ensure nothing is left stale and
  all documentation remains explicitly aligned.
- After editing `README.md`, review the document as a whole so it stays accurate
  and internally consistent.
- After editing `AGENTS.md`, review the affected section as a whole for internal
  consistency (e.g. a sentence that says X is required should not be immediately
  followed by instructions for when X is unavailable).
- Updates to `main` must happen through pull requests only.
- Do not close story issues until the implementation PR has merged.
- **Proof.** Before you write the change, say what result would show it works.
  In the pull request, copy the card's `Door` line, then show:

  1. **It ran for real.** Run the changed thing the way its user or `main` will,
     on the commit you want merged, and show what it did. For a fix, show the
     fault first. A run against a stand-in for a real service doesn't count.
  2. **Its rules hold,** if it changes merging, retries, routing, permissions,
     deletion or the order of steps. State each rule in one sentence and check
     it formally: with a model checker such as TLA+, naming the code each step
     stands for, or over every reachable case of the real code, listing what you
     left out. Remove what protects each rule and show the check fail. Repeat
     any break it finds on the real code.
  3. **What isn't shown, and why.** If the real run can only happen after
     merging, do the closest safe run first, leave the merge to a person, and
     keep the card open until the real output is on the pull request.

  Show the evidence where the reader will see it. Put the log output,
  screenshot, recording or model results in the pull request itself, with the
  command and commit, or GitHub's own run, that produced them. Introduce each
  one, say what to notice in it, and say which conclusion it supports. Write
  full sentences that someone who hasn't seen the work can follow. The reviewer
  works as a journal's peer reviewer would: check rigorously that the data
  supports each conclusion, but don't run it again or distrust the data, unless
  falsified data is ever found. If nothing runs, as with most documents, say so.
- Write the door as one word, such as `Door: green`. Put any reason on its own
  line.
- Do not try to align pull request numbers with issue numbers. GitHub assigns
  them from one shared sequence, and issues and PRs do not have a stable
  one-to-one relationship. Link work explicitly with `Closes #N`, `Refs #N`, or
  `Part of #N` in PR bodies instead.
- A person merges a pull request, or a scheduled job kept outside this
  repository does. The job merges only a change that an agent who didn't write it
  has read and marked as needing no decision, once its checks pass and no review
  thread is open. Workflows, agent instructions, credentials and permissions
  always wait for a person.
- Answer every review finding in its thread. An author who fixed it says which
  commit did and resolves the thread. An author who disagrees replies with the
  evidence and leaves the thread open for the coordinator, who writes
  `Coordinator ruling:` followed by `fix`, `decline` or `defer` and the reason.
  The coordinator resolves the thread after `decline` or `defer`; after `fix`,
  the author does once a commit fixes it. Never write that line about your own change.

## Automated Agent Rules

> **These rules apply to automated agents (e.g. Claude, Copilot) only.**
> Human contributors are not subject to these constraints and may use normal
> Git and GitHub workflows at their discretion.

- **Do not merge pull requests.** A person or the scheduled job does. Do not call
  any merge API or CLI command on a PR.
- **Do not mark your own pull request as routine.** An agent that didn't write it
  decides that.
- **Do not force-push** (`git push --force` or `--force-with-lease`). If a
  branch needs updating, push new commits instead.
- **Start each issue on its own branch**, created fresh from `origin/main`:
  ```sh
  git fetch origin main
  git checkout -b <branch-name> origin/main
  ```
  Do not reuse or extend an existing feature branch for a different issue.

## Testing Guidelines

- **Decompose Tests**: Avoid monolithic "happy-path" tests that assert multiple independent configurations in a single test case. Decompose them into focused, single-responsibility tests to prevent assertion shadowing.
- **Utilize Parameterization**: Prefer `pytest.mark.parametrize` to cleanly cover variations of configurations, inputs, and boundaries rather than duplicating test structures.
- **Ensure Negative Coverage**: Every feature or parsing capability must have explicit negative tests verifying failure modes, such as:
  - Incorrect data/config types (e.g., list vs. string).
  - Malformed file inputs or config structures (e.g. invalid syntax).
  - Explicit error handling checks (asserting that `ConfigError` or expected domain exceptions are raised).
- **Round-Trip Property Tests for Markdown Interpolation**: Any function that interpolates a dynamic value into Markdown link/reference syntax must have a `hypothesis`-based round-trip property test — parse-generate-reparse and assert the recovered *value* matches the value that went in (a semantic/data-model comparison, not a byte-for-byte comparison of the surrounding document) — covering markdown-significant characters (`[`, `]`, `(`, `)`, unbalanced parens, backslashes, double quotes), not just hand-picked examples. Hand-picked examples miss adjacency effects between these characters that only a generated-input fuzz reliably reaches. See `tests/test_index_span.py` and `tests/test_log_writing.py` for the pattern, and grep the current codebase for `@given`/`hypothesis` usage in `tests/` for the current set of functions this rule already applies to — that set changes as code moves, so it is not enumerated here (#173; generalized by #193 so this rule survives the round-trip refactor tracked by ADR-0001/ADR-0002 without naming functions that may be renamed, merged, or replaced).
- **Characterization-First for Parsing/Serialization Deletions**: Any PR that
  deletes or replaces parsing or serialization code must land its
  characterization baseline (tests pinning the current, observable behavior
  before the change) in that same PR or an earlier one — never after the
  deletion, when there is nothing left to characterize against. The PR
  description or commit message must explicitly name which of the retired
  assertions were *drift oracles* (they verified "has behavior changed from
  a known-good snapshot," useful for catching accidental regressions during
  the transition) versus *correctness oracles* (they encoded the actual
  contract the new code must still satisfy) — collapsing that distinction is
  exactly how a byte-identity contract nobody actually required got baked in
  as if it were load-bearing (see ADR-0001 for the concrete case this rule
  generalizes from).
- **Freeze Time for Date/Time-Boundary Tests**: Any test exercising date/time-boundary logic (e.g. "what date does this default to today") must freeze time explicitly, e.g. via `freezegun.freeze_time`, rather than relying on the real `datetime.now()`/`date.today()` at test-run time — a test that snapshots the real clock before and after the call under test only suppresses flakiness near a day rollover, it doesn't verify the boundary itself; see `test_plan_uses_real_today_by_default` in `tests/test_log_writing.py` for the pattern (#174).
- **Enforce Code Formatting**: Run code formatting with `black` on the codebase prior to executing tests and before pushing/submitting code changes:
  ```sh
  just fmt
  # or without just:
  black src tests
  ```
- **Static Analysis**: During development, use `just lint` to run ruff and mypy, and `just lint-actions` to run actionlint on workflow files:
  ```sh
  just lint          # ruff + mypy
  just lint-actions  # actionlint (skipped automatically in Claude cloud instances)
  # or without just (requires venv activated or using venv binaries directly):
  python -m ruff check src tests .github/scripts/
  python -m mypy src tests .github/scripts/ --ignore-missing-imports
  .venv/bin/actionlint .github/workflows/*.yml
  ```
  `ruff` checks Python style and common bugs in the codebase and scripts, including cyclomatic complexity (`C901`, `max-complexity = 14`) and unused function/method arguments (`ARG`, with `ignore-variadic-names` so a `*args`/`**kwargs` catch-all isn't flagged); `mypy` checks types; `actionlint` validates GitHub Actions workflow YAML. `actionlint` is in the `.[actionlint]` optional dep group (installed automatically by `just install` unless a system `actionlint` is found on PATH). Note: `just lint` does not include the Black formatting check — use `just ci` before pushing.
- **Complexity budget**: New or modified functions must stay at or under cyclomatic complexity 14 (enforced by `ruff`'s `C901`). Do not add `# noqa: C901` to new code — refactor instead, following the Code Structure section above (which is designed to keep new code under this budget from the first draft). If a function's complexity is genuinely essential (e.g. a hand-rolled parser/state machine where splitting would only relocate shared mutable state, not reduce it), a `# noqa: C901` is acceptable but must carry an inline comment naming the specific constraint — a bare `# noqa: C901` is not. As of this writing there are no `# noqa: C901` suppressions in `src/` (verify with `grep -rn "noqa: C901" src/` before assuming otherwise) — the check has stayed satisfied by refactoring rather than by suppression, and any new suppression should be treated as the exception, not the norm.
- **GitHub scripts**: Python files under `.github/scripts/` must have unit tests in `tests/` where feasible. Prefer testing pure functions directly without network calls by passing a stub or fake for any `_api`-style dependency.
- **Branch coverage and the coverage-diff gate**: `pytest`/`just test` stay plain and fast — coverage is not collected on every run. `[tool.coverage.run]` in `pyproject.toml` enables branch coverage (`branch = true`, `source = ["src/okf_core"]`) for the explicit coverage runs below, which measure whether both arms of a conditional were exercised, not just that the line was reached — line coverage alone can hide an untested `except`/`else` branch. A dedicated `coverage-diff` GitHub Actions job (`.github/workflows/test.yml`, PRs only, single run on Python 3.11) runs `pytest --cov=okf_core --cov-branch --cov-report=xml` followed by `diff-cover coverage.xml --compare-branch=origin/<base-ref> --fail-under=90`. `diff-cover` scopes its check to lines the PR actually added or changed (new/changed lines in the diff against the PR's base branch), not the whole-codebase aggregate, so an old, already-uncovered file doesn't block an unrelated PR — but new code must be covered. The 90% floor is a starting point, not a fixed target; revisit it if it proves too strict or too lax in practice. Reproduce it locally with:
  ```sh
  just coverage-diff
  # or without just:
  pytest --cov=okf_core --cov-branch --cov-report=xml
  diff-cover coverage.xml --compare-branch=origin/main --fail-under=90
  ```
  `just coverage-diff` compares against `origin/main` and skips gracefully (rather than failing) when there's no comparable base to diff against, e.g. running it locally while already on `main` itself.
- **Before pushing**, always run `just ci` — it is the definitive local equivalent of the full CI pipeline:
  ```sh
  just ci
  # or without just:
  black --check src tests && python -m ruff check src tests .github/scripts/ && python -m mypy src tests .github/scripts/ --ignore-missing-imports && .venv/bin/actionlint .github/workflows/*.yml && pytest
  ```
- Use `just test-matrix` to run the full pytest suite locally across all Python versions configured in the GHA workflow matrix (e.g. 3.10, 3.11, 3.12, 3.13) via Docker:
  ```sh
  just test-matrix
  # or without just:
  python .github/scripts/run_local_matrix.py
  ```
  This parses the workflow matrix from `.github/workflows/test.yml` and spins up containerized pytest checks to detect version incompatibilities before raising a pull request.

<!-- kitchen-cook-block v19 (source: chewcorp/kitchen docs/cook-block.md; copy verbatim) -->

## Cook rules

- Post your plan, then keep building in the same session. Do not wait for a
  "go". Exception: where this repo's AGENTS.md or plan skill requires human
  sign-off for a change's tier, wait for that sign-off on that change only.
- When Codex is the cook, end every commit message with this trailer:
  `Co-authored-by: chatgpt-codex-connector[bot] <199175422+chatgpt-codex-connector[bot]@users.noreply.github.com>`.
  Preserve existing trailers. Other cooks keep their own.
- **Proof.** Before you write the change, say what result would show it works. In
  the pull request, copy the card's `Door` line, then show:

  1. **It ran for real.** Run the changed thing the way its user or `main` will, on
     the commit you want merged, and show what it did. For a fix, show the fault
     first. A run against a stand-in for a real service doesn't count.
  2. **Its rules hold,** if it changes merging, retries, routing, permissions,
     deletion or the order of steps. State each rule in one sentence and check it
     formally: with a model checker such as TLA+, naming the code each step stands
     for, or over every reachable case of the real code, listing what you left out.
     Remove what protects each rule and show the check fail. Repeat any break it
     finds on the real code.
  3. **What isn't shown, and why.** If the real run can only happen after merging,
     do the closest safe run first, leave the merge to a person, and keep the card
     open until the real output is on the pull request.

  Show the evidence where the reader will see it. Put the log output, screenshot,
  recording or model results in the pull request itself, with the command and
  commit, or GitHub's own run, that produced them. Introduce each one, say what to
  notice in it, and say which conclusion it supports. Write full sentences that
  someone who hasn't seen the work can follow. The reviewer works as a journal's
  peer reviewer would: check rigorously that the data supports each conclusion,
  but don't run it again or distrust the data, unless falsified data is ever
  found. If nothing runs, as with most documents, say so.
- Unless the change is routine or its door is green, the merge is Russell's to
  decide. Write the description so they can choose merge, send back or look closer
  in about 30 seconds. Open with your
  recommendation and the reason, put each piece of evidence under the conclusion it
  supports, and end with what each choice leads to.
  [Explaining a change](https://github.com/chewcorp/kitchen/blob/main/docs/explain-a-change.md)
  says what counts as routine, and has the principles, a worked example and how to
  add pictures. A routine or green change needs only its proof.
- Write the pull request's door as one word, such as `Door: green`. If the card
  gives a reason after it, put the reason on its own line.
- Keep each PR to 500 changed lines. Land a larger card as linked small PRs, each
  with its own proof, and list them in your plan.
- If something blocks you, comment on the PR (or the Linear card if there is no
  PR yet). Say what blocks you, the options, and which one you recommend. Then
  carry on with every part that is not blocked. Never end a session on a
  question you only asked yourself.
- Before writing a parser, encoder, or escaper, use an existing repo helper, the
  standard library, or an installed dependency. If none fits, name the closest
  API and show the input where it fails in the PR done-check.
- Treat every review finding as a claim, not a fact. First ask whether it
  matters to what the card asked for and what the repository says it is for. If
  it doesn't, decline it with that reason and write no test. If it does, check
  that it is real. Fix a real one, with a test if the fix needs one. If you
  can't tell, leave it for the rail's ruling. The held reply after the bot cap
  needs no check.
- Before fixing a finding, post one observable example of the supported
  behaviour in the PR. Replay the whole path with existing tests or fixtures:
  the failing case and one adjacent behaviour that must still work. When the
  change is a rule (who owns a card, when to retry or reassign), replay the
  rule you wrote, not only past cases: for each case give the starting state,
  the evidence the reader sees, and who owns the work afterward. Real receipts
  or a small table are enough.
- Fix a reproduced finding only when the fix is in proportion. Judge how likely
  its trigger is in this repo's real use (one user, one machine, the normal
  workflow) and what a failure costs. If the trigger is rare and the failure is
  visible and fixed by a rerun or a manual step, don't add code: reply that it
  is declined as out of proportion, name the trigger and why it is rare, and
  leave the thread for the rail's ruling. Never add locks, retries or repair
  paths for concurrency or branch states nobody has hit.
  A broken config or unsupported layout is the caller's; document the intended
  setup instead of guarding against it. When Russell calls a guard unrealistic
  or out of proportion, remove the guard and its tests, not just the test.
- A design that needs Russell to add a secret, token, permission or setting is
  his decision before you build it. Offer a design that needs no setup first.
- If dispatch rules out a new login, probe the already-authorised seat first.
  Report a missing host route instead of asking Russell to sign in again.
- Don't start a card whose Linear `blocked by` card is not Done or Canceled,
  unless you are building that blocker too. Say so on the card and stop.
- When a change builds on another unmerged PR in the same repo, link them as
  a native GitHub stack rooted at main (`gh stack submit`, or `gh stack link`
  for PRs already open): each PR bases on the branch below it, so its diff is
  only its own change. A chain of bases alone is not a stack. Mark each PR
  ready as soon as it is reviewable. The stack lands on main from its top PR
  with GitHub's stack merge, in dependency order. Never merge a child into its
  parent's branch or rely on branch deletion to retarget it.
- Before you open a pull request, draft or not, run every check GitHub will run
  on it, using the repository's check command where it has one. Open it only
  when they pass, and name the command you ran. If a check can only run on
  GitHub, open a draft, name that check, and mark it ready when it passes.
  Passing checks are the minimum for opening a pull request. They don't show
  that the work does what the card asked.
- A draft PR exists only while a check that can only run on GitHub is running.
  Before the session ends, mark it ready (green, merges into its base as it stands) or
  fix it. If it waits on something outside your stack, add that as a
  `blocked by` relation on the card and say so on the PR. Never close built
  work to tidy up, and never hand over a red PR.
- In a handoff, state separately whether checks are green, the PR is
  reviewable, it is mergeable, and live acceptance passed. If Linear or other
  automation undrafts a PR, put it back in draft only if its cook deliberately
  left it in draft because it still waits on something outside its own stack.
- Answer every review finding on the GitHub PR, as a reply in its thread. Linear
  gets one line at most.
- Resolve a thread only when you fixed what it raised. To decline, reply with
  the reason and leave the thread unresolved.
- When a review bot flags code your own review fix just added, revert that fix
  or hold the thread for the rail's ruling; do not fix the fix.
- A held reply names the next owner: the rail or you for the next action, or
  Russell for a named decision, with the reason and your recommendation.
- A rail or coordinator ruling is bounded. Follow its named check and stop
  condition. Take only the named outcome: one minimal patch for verified
  blockers, revert a repair that widened the change, or decline or defer
  without a patch. Reopen only with evidence that a later finding contradicts
  the same acceptance example. A ruling does not reset the bot review cap.
- When you add a retry after a stateful observation, replay the failed step,
  not the observation.
- If a GitHub write fails, leave the branch with the error and one retry for
  the cook or rail. Don't ask Russell to do the write by hand.
- Bot review cap: at most 3 bot rounds. A round gives every review bot on the
  PR (Bugbot, Devin Review, Graphify) one chance to review its head: the head
  when the PR opens, or the push that answered the previous round. It closes
  when each bot has reviewed that head, or an hour after the round opened for a
  bot that hasn't. Don't push mid-round: answer the whole round, every bot's
  findings, in one push. A slow bot's review of that head belongs to that
  round, not past the cap. Once round 3 has closed and is answered, by a push
  or by replies, stop pushing, and reply to any new bot finding that it is held
  for the rail's ruling. Comments from a human reviewer are always acted on and don't count
  toward the cap. Always push a fix for a failed check, even after the
  last round. It doesn't count either.
- A pull request that changes only Markdown gets one bot round. Answer it in
  one push, then stop. The rail reads later findings once. It acts only if the
  text could cause a wrong merge, deployment, deletion or spend, or skip a
  hold. It closes the rest with a one-line reason. If the rail orders a patch,
  make it, even though you have stopped. It doesn't count as a round.
- Do not merge. Where a repo has a merge gate, GitHub merges what passes it.
- If this repo's AGENTS.md lacks the marker line above, or carries an older
  version of this block, add or replace this block verbatim in the story's own
  PR. Do not open a separate PR for it.

<!-- /kitchen-cook-block -->
