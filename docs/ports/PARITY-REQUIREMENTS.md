# OKF ports: what the knowledge pipeline needs from okf

4 December 2026. Written by the knowledge-management project, which sets the
requirements for okf-go, okf-rs and okf-ts. It says what "equivalent to
okf-core" means for the pipeline, and how a port proves it. It does not say how
to build a port: that is for the kitchen cooks in each repo.

Checked against okf-core 0.7.0 (chewcorp/okf-core main at `afe221a`) and the
consumer repos on 4 December 2026.

## 1. Who uses okf today, and how

The pipeline calls the `okf` binary as a subprocess and reads its stdout. Only
one consumer imports the Python library, and only to load config.

| Consumer | Calls | Reads |
|---|---|---|
| bundle-curation-skills `helpers/verify_run.py` | `okf validate --bundle S`, `okf graph --broken --bundle S` | exit code, then JSON |
| bundle-curation-skills `skills/curate/SKILL.md` (curators) | `okf similar`, `okf search`, `okf context` | text and JSON, read by a model |
| rgh-sme `scripts/ci_okf_validate.py` | `okf validate`, `okf graph --broken` | exit code, and `broken_links` from JSON (graph exits 0 even with broken links) |
| rgh-sme and rgh-pre `scripts/build-plugin.py` | `okf list-concepts --with-graph-counts`, `okf graph` | `concepts[]`, `in_degree`, `links[]`, `source`, `target` |
| rgh-sme `scripts/setup.sh` | `okf migrate-db --bundle B` | exit code |
| agentic-engineering-wiki `.github/workflows/site.yml` | `okf validate`, `okf graph --broken`, `okf index --recurse` | `broken_links`, and the files `index` writes |
| agentic-engineering-wiki `skills/agentic-wiki` and rgh-sme `consult` | `okf search --limit`, `okf list-concepts`, `okf context --seed --depth --budget-chars` | JSON, read by a model or `jq` |
| rgh-pre tests | `from okf_core.config import load_config` | Python object |

Usage counts across those repos (grep of commands, skills and scripts, 4 December 2026): search 176,
validate 162, graph 161, list-concepts 157, similar 16, context 16, index 11,
migrate-db 5, list-bundles 5, unlinked-mentions 4, move 2. No other command
of the 25 is used today.

## 2. What "equivalent" means

These are the requirements. Each port is judged against the same list.

**P1. Same CLI surface.** Same command names, flags, defaults, and positional
arguments as the okf-core version the port pins. `okf --version` names the port
and the okf-core version it matches.

**P2. Same output.** By default each command writes JSON to stdout and a
one-line summary to stderr. `similar` and `graph-report` write text unless
`--json` is given. Field names, nesting, value types and array order match
okf-core; object key order is not compared. Absolute `path` values are
compared after replacing the bundle root. Validation findings match on path and
kind, not on message wording. Search and `similar` return the same results in
the same order; scores match to 1e-6 (okf-core ranks with SQLite FTS5 bm25).


**P3. Same exit codes.** `0` success, `1` errors or validation failures, `2`
config or usage error. This includes okf-core's quirks, such as `graph
--broken` exiting 0 when links are broken. A quirk is fixed in okf-core first,
then in the ports.

**P4. Same config.** Reads `okf-core.toml` with the same discovery rule (upward
from cwd, `--config` wins), the same tables and keys, and fails closed on
unknown keys with exit 2.

**P5. Consistent, idempotent writes; not byte-identical.** Russell decided
on 5 December 2026 (O1): byte-identical output is not a goal. Commands that
write (`index`, `move`, `log-append`, `source-add`, `stamp-*`,
`graph-repair`, `stable-id`) must:

- make the change the command asks for, with the same resulting data as
  okf-core (frontmatter values, link targets, log entries, index entries);
- write a document every implementation accepts as valid, so no tool flags or
  rewrites another tool's output for no reason;
- touch only the documents the command is asked to change;
- be consistent within the tool: one documented output form, and running the
  same write again on its own output changes nothing (idempotent).

Formatting choices such as paragraph wrapping or key order may differ between
implementations; each only has to be consistent with itself.

**P6. Same cache rules.** Honours `okf_cache_dir`. Whether a port must share
okf-core's SQLite cache file is open (O2 below).

**P7. Drop-in.** A consumer swaps the binary on its PATH, or in place of
`.venv/bin/okf`, and changes nothing else. The consumers' own CI stays green.

## 3. Tiers

A port reaches parity tier by tier. Each tier is usable by the pipeline on
its own.

| Tier | Commands | Why this order |
|---|---|---|
| T1 Read and gate | `list-bundles`, `list-concepts` (incl. `--with-graph-counts`), `validate`, `graph` (incl. `--broken`), `search`, `context` | Covers about 95% of today's calls: every CI gate, every consult skill, the plugin builds |
| T2 Curation helpers | `similar`, `index` (incl. `--recurse`), `migrate-db`, `unlinked-mentions`, `scan` | The rest of what curation and CI call, plus the cache |
| T3 Writers | `move`, `log-append`, `source-add`, `stamp-generated`, `stamp-verified`, `stamp-status`, `stamp-stale-after`, `graph-repair`, `stable-id` | Needed before a port can replace okf-core in a curation run |
| T4 The rest | `graph-report`, `orient`, `serve` | Not used by the pipeline today |

Not in parity scope unless Russell decides otherwise: the Python library API
and its pluggy hooks (`okf_core.hooks`). A port offers its own library API in
its own idiom. The one Python import in use (`load_config` in rgh-pre tests)
stays on okf-core.

## 4. How a port proves it: the conformance corpus

One language-neutral corpus, homed in chewcorp/okf-core, so the one-home rule
holds and okf-core stays the oracle:

- fixture bundles (with their `okf-core.toml`), including bad ones for exit 1
  and 2;
- for each fixture, the command lines to run, and okf-core's stdout, stderr
  summary, and exit code, recorded with the bundle root replaced by a token;
- for writers, the fixture tree before and after, compared on the resulting
  data and validity (P5), not on bytes;
- a version stamp naming the okf-core release that recorded it;
- a plain runner contract (run a binary, compare), so each port's test suite
  can consume the corpus without Python.

okf-core regenerates the corpus on release. A port pins a corpus version, as
consumers pin bundle-curation-skills.

## 5. What the pipeline needs beyond parity

These are why single-binary ports are worth having for the agent install race.
They are requirements for okf-go and okf-rs, and nice-to-haves for okf-ts.

- **R1 One file to install.** A single binary with no runtime (no Python, no
  venv, no shared libraries beyond the OS). Today an okf-core venv is about 35
  MB and needs Python 3.10+.
- **R2 Platforms.** linux x86_64 and aarch64, macOS arm64 and x86_64, Windows
  x86_64. These are where cooks, cloud sessions and Russell's machines run.
- **R3 One-line install** that an agent can run unattended, from GitHub release
  assets, with checksums. No new registry account or secret unless Russell
  agrees one.
- **R4 Start-up.** `okf --version` and a T1 query on a 200-note bundle feel
  instant. Today, on the cloud container: `--version` 0.40 s, `search` on rgh-sme
  observability (212 notes) 0.49 s, `validate` 0.76 s. A target number is
  Russell's call.
- **R5 Same name.** The binary is called `okf`, so consumer scripts and skills
  do not change.

## 6. Open calls for Russell

- **O1 Write fidelity.** Decided 5 December 2026: consistency and
  idempotence, not byte-identical output. See P5.
- **O2 Shared cache.** (a) Ports read and write okf-core's SQLite schema, so
  mixed use on one bundle works. (b) Each port keeps its own cache file; simpler,
  but a bundle used by two implementations builds two caches.
- **O3 Which port the pipeline switches to first**, and whether okf-core stays
  the reference in CI after a port reaches T1.
- **O4 Moving target.** okf-core is still adding features (P-CCP-34 sources and
  refresh, P-CCP-35 strata). Ports could chase main, or pin to a release and
  catch up per release.
