#!/usr/bin/env python3
"""Regenerate and check the language-neutral OKF conformance corpus.

The corpus under ``conformance/`` is the oracle for okf ports. This script
runs the installed ``okf`` binary against the fixture bundles and either
writes the recorded stdout, stderr, and exit code (``--write``) or fails
when that recording no longer matches (``--check``, the default).

Ports do not run this script. The runner contract is ``conformance/README.md``.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TOKEN = "{BUNDLE_ROOT}"
# Characters that end a path in CLI text or JSON. A following component
# character (for example "-" in "/tmp/fixture-extra") is not a boundary.
_PATH_END = frozenset("/\\\"' \t\r\n,}]):")
_TIERS = frozenset({"T1", "T2", "T3", "T4"})
_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_VERSION_RE = re.compile(r"okf, version (\S+)")
_FINDING_ARRAYS = frozenset({"problems", "cache_problems"})
_SCORE_FIELDS = frozenset({"score", "pagerank"})
_SCORE_TOLERANCE = 1e-6
_RESULT_KEYS = frozenset(
    {"id", "tier", "fixture", "argv", "exit_code", "stdout", "stderr", "tree_after"}
)
_NOT_JSON = object()

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CORPUS = _REPO_ROOT / "conformance"
_FIXTURES = _CORPUS / "fixtures"
_RECORDED = _CORPUS / "recorded"
_CASES_PATH = _CORPUS / "cases.json"
_STAMP_PATH = _CORPUS / "stamp.json"


@dataclass(frozen=True)
class Case:
    """One authored command to record against a fixture bundle."""

    id: str
    tier: str
    fixture: str
    argv: tuple[str, ...]


@dataclass(frozen=True)
class Run:
    """Tokenized output of one ``okf`` invocation."""

    exit_code: int
    stdout: str
    stderr: str


def main(argv: list[str] | None = None) -> int:
    """Check the corpus, or rewrite its recorded output from ``okf``."""

    args = _parse_args(argv)
    okf = _resolve_okf(args.okf or default_okf())
    cases = load_cases(_CASES_PATH, _FIXTURES)
    version = okf_version(okf)
    if args.write:
        write_corpus(cases, okf, version)
        return 0
    return check_corpus(cases, okf, version)


def default_okf() -> str:
    """Return the ``okf`` next to this interpreter, else the one on ``PATH``."""

    name = "okf.exe" if os.name == "nt" else "okf"
    sibling = Path(sys.executable).with_name(name)
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    found = shutil.which(name)
    if found:
        return found
    raise SystemExit(f"could not find {name}; pass --okf")


def _resolve_okf(okf: str) -> str:
    """Make a relative ``okf`` absolute before ``execute`` changes directory.

    A path with a directory component is resolved from the caller's cwd.
    A bare name stays on ``PATH``; resolving it would pin a cwd-relative file
    that ``subprocess`` would not have searched for.
    """

    if os.path.dirname(okf):
        return str(Path(okf).expanduser().resolve())
    return okf


def okf_version(okf: str) -> str:
    """Read the version line from ``okf --version``."""

    completed = subprocess.run(
        [okf, "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if completed.returncode != 0:
        raise SystemExit(
            f"{okf} --version exited {completed.returncode}: {completed.stderr}"
        )
    match = _VERSION_RE.fullmatch(completed.stdout.strip())
    if match is None:
        raise SystemExit(f"unexpected version output: {completed.stdout!r}")
    return match.group(1)


def load_cases(path: Path, fixtures: Path) -> tuple[Case, ...]:
    """Load and validate the authored case list."""

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"could not read {path}: {exc}") from exc
    return _cases_from_payload(payload, fixtures)


def write_corpus(cases: tuple[Case, ...], okf: str, version: str) -> None:
    """Replace recorded output and the version stamp from ``okf``."""

    _RECORDED.mkdir(parents=True, exist_ok=True)
    keep = set()
    for case in cases:
        _write_case(case, execute(case, okf))
        keep.add(case.id)
    for child in _RECORDED.iterdir():
        if child.name not in keep:
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
    _STAMP_PATH.write_text(
        json.dumps(stamp_payload(version), indent=2) + "\n",
        encoding="utf-8",
    )


def check_corpus(cases: tuple[Case, ...], okf: str, version: str) -> int:
    """Return 0 when the installed ``okf`` matches the committed corpus."""

    diffs = _stamp_diffs(version)
    seen = {case.id for case in cases}
    diffs.extend(_orphan_recorded(seen))
    for case in cases:
        case_diffs = _check_case(case, okf)
        if case_diffs:
            _report(case.id, case_diffs)
            diffs.extend(case_diffs)
    if diffs:
        print(
            f"conformance corpus mismatch ({len(diffs)} differences)", file=sys.stderr
        )
        return 1
    print(f"conformance corpus matches okf {version}")
    return 0


def stamp_payload(version: str) -> dict[str, str]:
    """JSON object naming the okf-core release that recorded the corpus."""

    return {
        "okf_core_version": version,
        "sqlite_version": sqlite3.sqlite_version,
        "bundle_root_token": TOKEN,
    }


def execute(case: Case, okf: str) -> Run:
    """Copy the fixture, run ``okf``, and tokenize absolute paths."""

    okf = _resolve_okf(okf)
    with tempfile.TemporaryDirectory(prefix="okf-conformance-") as tmp:
        dest = Path(tmp) / "fixture"
        shutil.copytree(_FIXTURES / case.fixture, dest)
        root = str(dest.resolve())
        argv = [part.replace(TOKEN, root) for part in case.argv]
        completed = subprocess.run(
            [okf, *argv],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        return Run(
            exit_code=completed.returncode,
            stdout=tokenize_stdout(completed.stdout, root),
            stderr=tokenize_text(completed.stderr, root),
        )


def tokenize_text(text: str, root: str, token: str = TOKEN) -> str:
    """Replace ``root`` in plain text and write following separators as ``/``."""

    for candidate in _root_spellings(root):
        text = _replace_path_prefix(text, candidate, token)
    return _normalize_backslashes_after_token(text, token)


def tokenize_stdout(text: str, root: str) -> str:
    """Tokenize JSON stdout after decoding, so escapes and ``\\`` paths match.

    ``okf`` JSON-encodes paths. On Windows that doubles backslashes and may
    escape non-ASCII as ``\\uXXXX``, so a raw text search misses the root.
    Decoding first makes the path a normal string. Separators in a replaced
    path are written as ``/`` to match the Linux recording.
    """

    parsed = _parse_json(text)
    if parsed is _NOT_JSON:
        return tokenize_text(text, root)
    normalized = _normalize_json(parsed, _root_spellings(root))
    rendered = json.dumps(normalized, indent=2)
    if text.endswith("\n"):
        rendered += "\n"
    return rendered


def stdout_diffs(expected: str, actual: str) -> list[str]:
    """Compare one command's stdout under the runner contract."""

    expected_json = _parse_json(expected)
    actual_json = _parse_json(actual)
    if expected_json is _NOT_JSON and actual_json is _NOT_JSON:
        return _text_diff(expected, actual, "stdout")
    if expected_json is _NOT_JSON or actual_json is _NOT_JSON:
        return ["stdout: one side is JSON and the other is not"]
    return compare_json(expected_json, actual_json, "$")


def compare_json(expected: Any, actual: Any, pointer: str) -> list[str]:
    """Compare JSON values. Object key order is ignored. Array order is not."""

    if isinstance(expected, bool) or isinstance(actual, bool):
        if expected is not actual:
            return [_mismatch(pointer, expected, actual)]
        return []
    if _is_number(expected) and _is_number(actual):
        if type(expected) is not type(actual) or expected != actual:
            return [_mismatch(pointer, expected, actual)]
        return []
    if isinstance(expected, dict) and isinstance(actual, dict):
        return _compare_object(expected, actual, pointer)
    if isinstance(expected, list) and isinstance(actual, list):
        return _compare_array(expected, actual, pointer)
    if expected != actual:
        return [_mismatch(pointer, expected, actual)]
    return []


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="Fail when okf output differs from the committed corpus (default).",
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="Regenerate recorded output and stamp.json from the installed okf.",
    )
    parser.add_argument(
        "--okf",
        default=None,
        help="okf binary to run (default: the one next to this Python).",
    )
    return parser.parse_args(argv)


def _cases_from_payload(payload: Any, fixtures: Path) -> tuple[Case, ...]:
    if not isinstance(payload, dict) or not isinstance(payload.get("cases"), list):
        raise SystemExit("cases.json must be an object with a cases array")
    cases = tuple(_case_from_item(item, fixtures) for item in payload["cases"])
    ids = [case.id for case in cases]
    if len(ids) != len(set(ids)):
        raise SystemExit("cases.json has duplicate case ids")
    if not cases:
        raise SystemExit("cases.json has no cases")
    return cases


def _case_from_item(item: Any, fixtures: Path) -> Case:
    if not isinstance(item, dict):
        raise SystemExit("each case must be an object")
    case_id = item.get("id")
    tier = item.get("tier")
    fixture = item.get("fixture")
    argv = item.get("argv")
    if not isinstance(case_id, str) or _ID_RE.fullmatch(case_id) is None:
        raise SystemExit(f"invalid case id: {case_id!r}")
    if tier not in _TIERS:
        raise SystemExit(f"{case_id}: tier must be one of {sorted(_TIERS)}")
    if not isinstance(fixture, str) or not (fixtures / fixture).is_dir():
        raise SystemExit(f"{case_id}: fixture {fixture!r} is not a directory")
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(part, str) for part in argv)
        or TOKEN not in " ".join(argv)
    ):
        raise SystemExit(
            f"{case_id}: argv must be a non-empty string list using {TOKEN}"
        )
    return Case(id=case_id, tier=tier, fixture=fixture, argv=tuple(argv))


def _write_case(case: Case, run: Run) -> None:
    dest = _RECORDED / case.id
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    (dest / "stdout.txt").write_text(run.stdout, encoding="utf-8")
    (dest / "stderr.txt").write_text(run.stderr, encoding="utf-8")
    result = {
        "id": case.id,
        "tier": case.tier,
        "fixture": case.fixture,
        "argv": list(case.argv),
        "exit_code": run.exit_code,
        "stdout": "stdout.txt",
        "stderr": "stderr.txt",
        "tree_after": None,
    }
    (dest / "result.json").write_text(
        json.dumps(result, indent=2) + "\n",
        encoding="utf-8",
    )


def _stamp_diffs(version: str) -> list[str]:
    if not _STAMP_PATH.is_file():
        return ["missing conformance/stamp.json"]
    try:
        stamp = json.loads(_STAMP_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"stamp.json is not JSON: {exc}"]
    diffs = []
    if not isinstance(stamp, dict):
        return ["stamp.json must be an object"]
    if stamp.get("okf_core_version") != version:
        diffs.append(
            "stamp okf_core_version "
            f"{stamp.get('okf_core_version')!r} != installed {version}"
        )
    if stamp.get("bundle_root_token") != TOKEN:
        diffs.append(f"stamp bundle_root_token must be {TOKEN}")
    recorded_sqlite = stamp.get("sqlite_version")
    if not isinstance(recorded_sqlite, str):
        diffs.append("stamp sqlite_version must be a string")
    elif recorded_sqlite != sqlite3.sqlite_version:
        print(
            f"note: sqlite {sqlite3.sqlite_version} != stamp {recorded_sqlite}",
            file=sys.stderr,
        )
    return diffs


def _orphan_recorded(case_ids: set[str]) -> list[str]:
    if not _RECORDED.is_dir():
        return ["missing conformance/recorded"]
    return [
        f"recorded/{child.name} is not in cases.json"
        for child in sorted(_RECORDED.iterdir(), key=lambda path: path.name)
        if child.name not in case_ids
    ]


def _check_case(case: Case, okf: str) -> list[str]:
    recorded = _RECORDED / case.id
    result_path = recorded / "result.json"
    if not result_path.is_file():
        return [f"missing {result_path.relative_to(_REPO_ROOT)}"]
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"{case.id}: result.json is not JSON: {exc}"]
    diffs = _result_shape_diffs(case, result)
    if not isinstance(result, dict):
        return diffs
    extra = _recorded_filename_diffs(recorded)
    diffs.extend(extra)
    if extra or not isinstance(result.get("exit_code"), int):
        return diffs
    run = execute(case, okf)
    if run.exit_code != result["exit_code"]:
        diffs.append(f"exit_code: expected {result['exit_code']}, got {run.exit_code}")
    expected_stdout = (recorded / "stdout.txt").read_text(encoding="utf-8")
    expected_stderr = (recorded / "stderr.txt").read_text(encoding="utf-8")
    diffs.extend(stdout_diffs(expected_stdout, run.stdout))
    diffs.extend(_text_diff(expected_stderr, run.stderr, "stderr"))
    return diffs


def _result_shape_diffs(case: Case, result: Any) -> list[str]:
    if not isinstance(result, dict):
        return [f"{case.id}: result.json must be an object"]
    diffs = []
    if set(result) != _RESULT_KEYS:
        diffs.append(f"{case.id}: result.json keys must be {sorted(_RESULT_KEYS)}")
    if result.get("id") != case.id or result.get("tier") != case.tier:
        diffs.append(f"{case.id}: result.json id or tier does not match cases.json")
    if result.get("fixture") != case.fixture or result.get("argv") != list(case.argv):
        diffs.append(
            f"{case.id}: result.json fixture or argv does not match cases.json"
        )
    if result.get("stdout") != "stdout.txt" or result.get("stderr") != "stderr.txt":
        diffs.append(
            f"{case.id}: stdout and stderr files must be stdout.txt and stderr.txt"
        )
    if result.get("tree_after") is not None:
        diffs.append(
            f"{case.id}: tree_after must be null until a writer case records one"
        )
    exit_code = result.get("exit_code")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        diffs.append(f"{case.id}: exit_code must be an integer")
    return diffs


def _recorded_filename_diffs(recorded: Path) -> list[str]:
    names = {path.name for path in recorded.iterdir()}
    expected = {"result.json", "stdout.txt", "stderr.txt"}
    if names == expected:
        return []
    return [f"{recorded.name}: recorded files {sorted(names)} != {sorted(expected)}"]


def _root_spellings(root: str) -> tuple[str, ...]:
    stripped = root.rstrip("/\\")
    spellings = {
        stripped,
        stripped.replace("/", "\\"),
        stripped.replace("\\", "/"),
    }
    return tuple(sorted((item for item in spellings if item), key=len, reverse=True))


def _normalize_json(value: Any, roots: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return _normalize_path_string(value, roots)
    if isinstance(value, list):
        return [_normalize_json(item, roots) for item in value]
    if isinstance(value, dict):
        return {
            _normalize_path_string(key, roots) if isinstance(key, str) else key: (
                _normalize_json(item, roots)
            )
            for key, item in value.items()
        }
    return value


def _normalize_path_string(value: str, roots: tuple[str, ...]) -> str:
    updated = value
    for root in roots:
        updated = _replace_path_prefix(updated, root, TOKEN)
    if updated == value:
        return value
    return updated.replace("\\", "/")


def _normalize_backslashes_after_token(text: str, token: str) -> str:
    pieces: list[str] = []
    start = 0
    while True:
        index = text.find(token, start)
        if index < 0:
            pieces.append(text[start:])
            return "".join(pieces)
        end = index + len(token)
        pieces.append(text[start:end])
        suffix, consumed = _slash_path_suffix(text[end:])
        pieces.append(suffix)
        start = end + consumed


def _slash_path_suffix(suffix: str) -> tuple[str, int]:
    out: list[str] = []
    index = 0
    while index < len(suffix):
        char = suffix[index]
        if char in "/\\":
            out.append("/")
            index += 1
            continue
        if char in _PATH_END:
            break
        out.append(char)
        index += 1
    return "".join(out), index


def _replace_path_prefix(text: str, root: str, token: str) -> str:
    pieces: list[str] = []
    start = 0
    while True:
        index = text.find(root, start)
        if index < 0:
            pieces.append(text[start:])
            return "".join(pieces)
        end = index + len(root)
        if end < len(text) and text[end] not in _PATH_END:
            pieces.append(text[start:end])
            start = end
            continue
        pieces.append(text[start:index])
        pieces.append(token)
        start = end


def _parse_json(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        return _NOT_JSON
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return _NOT_JSON


def _text_diff(expected: str, actual: str, label: str) -> list[str]:
    if expected == actual:
        return []
    diff = "".join(
        difflib.unified_diff(
            expected.splitlines(keepends=True),
            actual.splitlines(keepends=True),
            fromfile=f"expected {label}",
            tofile=f"actual {label}",
        )
    )
    return [diff or f"{label} differs"]


def _compare_object(
    expected: dict[str, Any], actual: dict[str, Any], pointer: str
) -> list[str]:
    diffs = _key_diffs(set(expected), set(actual), pointer, "keys")
    for key in sorted(set(expected) & set(actual), key=str):
        diffs.extend(_compare_field(str(key), expected[key], actual[key], pointer))
    return diffs


def _key_diffs(
    expected: set[Any], actual: set[Any], pointer: str, noun: str
) -> list[str]:
    diffs = []
    missing = sorted(expected - actual, key=str)
    extra = sorted(actual - expected, key=str)
    if missing:
        diffs.append(f"{pointer}: missing {noun} {missing}")
    if extra:
        diffs.append(f"{pointer}: unexpected {noun} {extra}")
    return diffs


def _compare_field(key: str, expected: Any, actual: Any, pointer: str) -> list[str]:
    child = f"{pointer}.{key}"
    if key in _FINDING_ARRAYS:
        return _compare_findings(expected, actual, child, None)
    if key == "findings":
        return _compare_findings_map(expected, actual, child)
    if key in _SCORE_FIELDS:
        return _compare_score(expected, actual, child)
    return compare_json(expected, actual, child)


def _compare_array(expected: list[Any], actual: list[Any], pointer: str) -> list[str]:
    if len(expected) != len(actual):
        return [f"{pointer}: expected {len(expected)} items, got {len(actual)}"]
    diffs: list[str] = []
    for index, (exp_item, act_item) in enumerate(zip(expected, actual)):
        diffs.extend(compare_json(exp_item, act_item, f"{pointer}[{index}]"))
    return diffs


def _compare_findings_map(expected: Any, actual: Any, pointer: str) -> list[str]:
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        return compare_json(expected, actual, pointer)
    diffs = _key_diffs(set(expected), set(actual), pointer, "paths")
    for key in sorted(set(expected) & set(actual), key=str):
        diffs.extend(
            _compare_findings(expected[key], actual[key], f"{pointer}.{key}", str(key))
        )
    return diffs


def _compare_findings(
    expected: Any,
    actual: Any,
    pointer: str,
    parent_path: str | None,
) -> list[str]:
    if not isinstance(expected, list) or not isinstance(actual, list):
        return compare_json(expected, actual, pointer)
    if not all(isinstance(item, dict) for item in [*expected, *actual]):
        return _compare_array(expected, actual, pointer)
    exp_sorted = sorted(expected, key=lambda item: _finding_sort_key(item, parent_path))
    act_sorted = sorted(actual, key=lambda item: _finding_sort_key(item, parent_path))
    diffs = []
    if len(exp_sorted) != len(act_sorted):
        diffs.append(
            f"{pointer}: expected {len(exp_sorted)} findings, got {len(act_sorted)}"
        )
    for index, (exp_item, act_item) in enumerate(zip(exp_sorted, act_sorted)):
        diffs.extend(
            _compare_one_finding(exp_item, act_item, f"{pointer}[{index}]", parent_path)
        )
    return diffs


def _compare_one_finding(
    expected: dict[str, Any],
    actual: dict[str, Any],
    pointer: str,
    parent_path: str | None,
) -> list[str]:
    exp_id = _finding_identity(expected, parent_path)
    act_id = _finding_identity(actual, parent_path)
    if exp_id != act_id:
        return [f"{pointer}: finding identity {act_id} != {exp_id}"]
    return compare_json(_without_message(expected), _without_message(actual), pointer)


def _finding_sort_key(item: dict[str, Any], parent_path: str | None) -> tuple[Any, str]:
    rest = _without_message(item)
    return (
        _finding_identity(item, parent_path),
        json.dumps(rest, sort_keys=True, default=str),
    )


def _finding_identity(item: dict[str, Any], parent_path: str | None) -> tuple[Any, ...]:
    return (_finding_path(item, parent_path), _finding_kind(item))


def _finding_path(item: dict[str, Any], parent_path: str | None) -> Any:
    path = item.get("path")
    if isinstance(path, str):
        return path
    db_path = item.get("db_path")
    if isinstance(db_path, str):
        return db_path
    return parent_path


def _finding_kind(item: dict[str, Any]) -> tuple[Any, ...]:
    if "kind" in item:
        return ("kind", item["kind"])
    return ("severity-field", item.get("severity"), item.get("field"))


def _without_message(item: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in item.items() if key != "message"}


def _compare_score(expected: Any, actual: Any, pointer: str) -> list[str]:
    if expected is None or actual is None:
        if expected is not actual:
            return [_mismatch(pointer, expected, actual)]
        return []
    if not _is_number(expected) or not _is_number(actual):
        return compare_json(expected, actual, pointer)
    if abs(float(expected) - float(actual)) > _SCORE_TOLERANCE:
        return [f"{pointer}: {actual} differs from {expected} by more than 1e-6"]
    return []


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _mismatch(pointer: str, expected: Any, actual: Any) -> str:
    return f"{pointer}: expected {expected!r}, got {actual!r}"


def _report(case_id: str, diffs: list[str]) -> None:
    print(f"{case_id}:", file=sys.stderr)
    for diff in diffs[:30]:
        print(diff, file=sys.stderr)
    if len(diffs) > 30:
        print(f"... {len(diffs) - 30} more", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
