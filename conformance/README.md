# OKF conformance corpus

This directory is the language-neutral oracle for the okf ports (okf-go, okf-rs, okf-ts). okf-core records it. A port runs its own `okf` binary against the fixtures and compares. The comparison does not need Python.

Parity rules are P2 and P3 in `docs/ports/PARITY-REQUIREMENTS.md`. This file is the runner contract for those rules. Tier T1 is recorded now. Later tiers add cases; they do not change this contract.

## What a port reads

Ignore `cases.json`. That file is the authoring list `scripts/conformance.py` uses to regenerate the corpus.

Read:

- `stamp.json` — `okf_core_version` is the okf-core release that recorded the corpus. `sqlite_version` is the SQLite that produced `search` scores (FTS5 bm25). `bundle_root_token` is the path token below.
- `fixtures/<fixture>/` — one bundle, including its `okf-core.toml`.
- `recorded/<id>/result.json` — the case: `tier`, `fixture`, `argv`, `exit_code`, `stdout`, `stderr`, `tree_after`.
- `recorded/<id>/stdout.txt` and `recorded/<id>/stderr.txt` — okf-core's output, already tokenized.

A release of okf-core attaches `okf-conformance-<tag>.tar.gz`, which is this directory. Pin that asset the way a consumer pins a skills repo.

## Run one case

1. Copy `fixtures/<fixture>/` to an empty temporary directory. Do not run inside the corpus tree: `search` and other commands may create `.okf-cache/okf-cache.db`.
2. Resolve that copy to an absolute path with no trailing slash. Call it the bundle root.
3. Build the argument list from `argv`. Replace every `{BUNDLE_ROOT}` in each argument with the bundle root.
4. Run `<your-okf> <argv...>` with the working directory set to the bundle root. Capture stdout, stderr, and the exit code. Do not add a config-discovery step of your own; the arguments name `--config`.
5. Replace the bundle root with `{BUNDLE_ROOT}`, then write every separator in that path as `/`. The recorded files use `/` even when the command ran on Windows.
   - **stdout that is JSON.** Decode it first (`json.loads`), then replace the root inside string values and object keys. Decoding is what sees a Windows path: the raw text stores `\` as `\\` and may store non-ASCII as `\uXXXX`. A boundary is the end of the string, or a following character that does not continue the last path component (a separator, or anything that is not a path character). Leave a longer path alone (`/tmp/fixture-extra` is not `/tmp/fixture`).
   - **stderr, and stdout that is not JSON.** Replace the root text in either separator style, at the same kind of boundary. A bare root inside JSON text such as `"bundle_root": "/tmp/fixture"` becomes `"bundle_root": "{BUNDLE_ROOT}"`. Turn `\` separators that follow the token into `/`, so `C:\bundle\okf-core.toml` becomes `{BUNDLE_ROOT}/okf-core.toml`.
6. Compare, using the rules below.

`tree_after` is `null` for every case in this corpus. Skip the tree. Writer tiers will set it to `"after"` and store the fixture tree after the command in `recorded/<id>/after/`. The runner will then compare file bytes at relative POSIX paths and will ignore a top-level `.okf-cache/` directory. That check is not part of T1.

Fixture files do not contain the token `{BUNDLE_ROOT}`.

## Compare

**Exit code.** Exact. `0` success, `1` errors or validation failures, `2` config or usage error. `graph --broken` stays `0` when the bundle has broken links. `recorded/graph-broken` is that case. `recorded/validate-error` is exit 1. `recorded/list-bundles-bad-config` is exit 2.

**stderr.** Exact text after token replacement and separator normalization, including the trailing newline. This is the one-line summary, or the configuration-error line.

**stdout, when it is not JSON.** Exact text after token replacement. Empty stdout matches empty stdout. `json.loads` decides: leading and trailing whitespace is ignored, and any other parse failure means the text is not JSON.

**stdout, when it is JSON.**

- Objects have the same keys. Key order is not compared. Values are compared recursively.
- Arrays have the same length and the same order, except finding arrays below.
- `true`, `false`, `null`, and strings match exactly.
- Numbers match exactly, and an integer is not a float (`1` is not `1.0`), except `score` and `pagerank`.
- A number named `score` or `pagerank` matches when the absolute difference is at most `1e-6`. `null` matches only `null`. This is the search-score rule, and the same tolerance covers PageRank on `list-concepts --with-graph-counts`. On this small fixture the recorded search scores are near `1e-6`, so result order is the stronger check; each score still has to fall within the tolerance.

**Findings.** These arrays are not compared by index:

- the value of `problems`
- the value of `cache_problems`
- each array that is a value of the `findings` object (`okf validate`)

Match them as a multiset. The identity of a finding is:

- **path** — the finding's `path` when that is a string, otherwise its `db_path` when that is a string, otherwise the `findings` key the finding sits under
- **kind** — the finding's `kind` when the field is present, otherwise the pair (`severity`, `field`)

`okf validate` findings have no `kind`. (`severity`, `field`) is their kind. `message` is not compared. Every other field is compared with the JSON rules above. Two findings with the same identity are paired by their remaining fields.

## Regenerate

From a checkout, with the package installed:

```sh
python scripts/conformance.py --write   # record stdout, stderr, exit codes, stamp.json
python scripts/conformance.py --check   # fail if the installed okf has drifted
```

`just conformance` checks. `just conformance-write` records. `--write` reads `okf --version` from the installed binary and stores that version in `stamp.json`. The self-check fails when the installed version and the stamp disagree, and when stdout, stderr, or the exit code disagree.

Search scores come from SQLite FTS5 bm25. Record and check the corpus with the system Python on Ubuntu 24.04 so the SQLite version in the stamp stays the one CI uses. A different SQLite can change scores by more than `1e-6` without an okf-core change.
