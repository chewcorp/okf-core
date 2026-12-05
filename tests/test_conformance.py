"""Comparison rules for the language-neutral conformance corpus."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).parent.parent / "scripts" / "conformance.py"
_spec = importlib.util.spec_from_file_location("conformance", _SCRIPT)
assert _spec and _spec.loader
conformance = importlib.util.module_from_spec(_spec)
sys.modules["conformance"] = conformance
_spec.loader.exec_module(conformance)  # type: ignore[union-attr]


def test_stdout_ignores_object_key_order() -> None:
    expected = '{"b": 1, "a": [1, 2]}\n'
    actual = '{"a": [1, 2], "b": 1}\n'
    assert conformance.stdout_diffs(expected, actual) == []


def test_stdout_compares_array_order() -> None:
    assert conformance.stdout_diffs("[1, 2]\n", "[2, 1]\n")


def test_stdout_rejects_int_float_mix_outside_scores() -> None:
    assert conformance.stdout_diffs('{"n": 1}\n', '{"n": 1.0}\n')


def test_non_json_stdout_is_exact() -> None:
    assert conformance.stdout_diffs("plain\n", "plain\n") == []
    assert conformance.stdout_diffs("plain\n", "other\n")


def test_findings_match_on_path_and_kind_not_message_or_order() -> None:
    expected = {
        "findings": {
            "{BUNDLE_ROOT}/notes/a.md": [
                {"severity": "error", "message": "one", "field": "type", "line": None},
                {
                    "severity": "warning",
                    "message": "two",
                    "field": "status",
                    "line": 3,
                },
            ]
        }
    }
    actual = {
        "findings": {
            "{BUNDLE_ROOT}/notes/a.md": [
                {
                    "line": 3,
                    "field": "status",
                    "message": "different wording",
                    "severity": "warning",
                },
                {
                    "message": "also different",
                    "severity": "error",
                    "field": "type",
                    "line": None,
                },
            ]
        }
    }
    assert conformance.stdout_diffs(_dump(expected), _dump(actual)) == []


def test_findings_reject_a_different_kind() -> None:
    expected = {"problems": [{"path": "a", "kind": "parse-error", "message": "x"}]}
    actual = {"problems": [{"path": "a", "kind": "read-error", "message": "x"}]}
    assert conformance.stdout_diffs(_dump(expected), _dump(actual))


def test_problem_order_does_not_matter() -> None:
    expected = {
        "problems": [
            {"path": "a", "kind": "parse-error", "message": "one", "concept_id": "a"},
            {"path": "b", "kind": "read-error", "message": "two", "concept_id": "b"},
        ]
    }
    actual = {
        "problems": [
            {
                "concept_id": "b",
                "message": "rewritten",
                "kind": "read-error",
                "path": "b",
            },
            {
                "path": "a",
                "kind": "parse-error",
                "message": "also rewritten",
                "concept_id": "a",
            },
        ]
    }
    assert conformance.stdout_diffs(_dump(expected), _dump(actual)) == []


@pytest.mark.parametrize(
    ("delta", "matches"),
    [(5e-7, True), (2e-5, False)],
)
def test_score_and_pagerank_use_absolute_tolerance(delta: float, matches: bool) -> None:
    expected = {"results": [{"concept_id": "a", "score": 1.0, "pagerank": 0.25}]}
    actual = {
        "results": [{"pagerank": 0.25 + delta, "score": 1.0 + delta, "concept_id": "a"}]
    }
    diffs = conformance.stdout_diffs(_dump(expected), _dump(actual))
    assert (diffs == []) is matches


def test_null_score_does_not_match_a_number() -> None:
    expected = {"score": None}
    actual = {"score": 0.0}
    assert conformance.stdout_diffs(_dump(expected), _dump(actual))


def test_tokenize_respects_path_boundary() -> None:
    text = "/tmp/fixture/notes/a.md /tmp/fixture-extra"
    assert (
        conformance.tokenize_text(text, "/tmp/fixture")
        == "{BUNDLE_ROOT}/notes/a.md /tmp/fixture-extra"
    )


def test_tokenize_replaces_a_bare_json_path() -> None:
    text = '{"bundle_root": "/tmp/fixture"}'
    assert (
        conformance.tokenize_text(text, "/tmp/fixture")
        == '{"bundle_root": "{BUNDLE_ROOT}"}'
    )


def test_load_cases_rejects_an_unknown_fixture(tmp_path: Path) -> None:
    payload = {
        "cases": [
            {
                "id": "list-bundles",
                "tier": "T1",
                "fixture": "missing",
                "argv": ["list-bundles", "--config", "{BUNDLE_ROOT}/okf-core.toml"],
            }
        ]
    }
    with pytest.raises(SystemExit, match="fixture"):
        conformance._cases_from_payload(payload, tmp_path)


def test_committed_corpus_matches_installed_okf() -> None:
    """Re-run the oracle when this SQLite is the one that recorded search scores.

    setup-python ships its own SQLite. A different FTS5 bm25 would fail the
    score check without an okf-core change. The conformance CI job runs this
    check on Ubuntu 24.04 system Python, which matches the stamp.
    """

    stamp_path = Path(__file__).parent.parent / "conformance" / "stamp.json"
    stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
    if sqlite3.sqlite_version != stamp["sqlite_version"]:
        pytest.skip(
            f"sqlite {sqlite3.sqlite_version} != corpus {stamp['sqlite_version']}"
        )
    assert conformance.main(["--check"]) == 0


def _dump(payload: object) -> str:
    return json.dumps(payload)
