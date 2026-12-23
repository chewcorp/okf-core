"""Tests for .github/scripts/merge_gate.py."""

from __future__ import annotations

import importlib.util
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).parent.parent
_spec = importlib.util.spec_from_file_location(
    "merge_gate", ROOT / ".github" / "scripts" / "merge_gate.py"
)
assert _spec and _spec.loader
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

HEAD = "a" * 40
NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
BODY = "Fixes the thing.\n\nDoor: green\n"


def check(
    name: str, conclusion: str | None = "success", **extra: Any
) -> dict[str, Any]:
    app = "github-actions" if name.startswith(("pytest", "lint", "judge")) else "bot"
    return {
        "name": name,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "started_at": (NOW - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
        "app": {"slug": app},
        "output": {"title": None, "summary": None},
        **extra,
    }


def review(login: str, state: str, commit: str = HEAD) -> dict[str, Any]:
    return {"user": {"login": login}, "state": state, "commit_id": commit}


def commit(
    name: str = "Russell", message: str = "Fix", parents: int = 1
) -> dict[str, Any]:
    return {
        "sha": HEAD,
        "parents": [{}] * parents,
        "commit": {
            "author": {"name": name, "email": "x@example.com"},
            "committer": {"date": "2026-12-22T12:00:00Z"},
            "message": message,
        },
    }


def pull(**extra: Any) -> dict[str, Any]:
    repo = {"full_name": "o/r"}
    return {
        "draft": False,
        "head": {"sha": HEAD, "ref": "claude/fix", "repo": repo},
        "base": {"repo": repo},
        "labels": [],
        "additions": 10,
        "deletions": 5,
        "changed_files": 1,
        "body_text": BODY,
        "updated_at": "2026-12-22T11:00:00Z",
        "mergeable_state": "clean",
        **extra,
    }


BOTS = [check("Cursor Bugbot"), check("Graphify"), check("pytest (3.11)")]
APPROVED = [review("devin-review[bot]", "APPROVED")]


@pytest.mark.parametrize(
    ("text", "holds"),
    [
        (BODY, []),
        ("Fixes it.\nDoor: Green.\n\n\nCloses #1", []),
        ("Door: amber", ["door is amber"]),
        ("Door: green\nDoor: red", ["door is red"]),
        ("Door: green\nDoor: red (merging)", ["door is red (merging)"]),
        ("Door: green or red", ["door is green or red"]),
        ("Door: green\nSome textDoor: red", ["door is red"]),
        (
            "Text Door: green",
            ["no 'Door:' line saying green, amber or red, as on the card"],
        ),
        ("Door:", ["door is blank"]),
        ("", ["no 'Door:' line saying green, amber or red, as on the card"]),
    ],
)
def test_door_holds(text: str, holds: list[str]) -> None:
    assert gate.door_holds(text) == holds


def test_the_unfilled_template_is_held() -> None:
    template = (ROOT / ".github" / "pull_request_template.md").read_text("utf-8")
    shown = re.sub(r"<!--.*?-->", "", template, flags=re.DOTALL)
    assert gate.door_holds(shown) == ["door is blank"]
    assert not gate.door_holds(shown.replace("Door:", "Door: green"))


@pytest.mark.parametrize(
    ("branch", "commits", "expected"),
    [
        ("claude/fix", [commit()], {"claude"}),
        ("fix", [commit("Cursor Agent")], {"cursor"}),
        ("fix", [commit(message="X\n\nCo-Authored-By: Devin AI <x@y>")], {"devin"}),
        ("fix", [commit(message="Mention devin in prose")], set()),
        ("fix", [commit("Devin AI", parents=2)], set()),
    ],
)
def test_writers(
    branch: str, commits: list[dict[str, Any]], expected: set[str]
) -> None:
    assert gate.writers(branch, commits) == expected


@pytest.mark.parametrize(
    ("change", "path", "hold"),
    [
        ({}, "src/okf_core/graph.py", None),
        ({}, "tests/test_authoring.py", None),
        ({"draft": True}, "a.py", "draft"),
        ({"labels": [{"name": "hold"}]}, "a.py", "hold label"),
        ({"additions": 496}, "a.py", "over 500 changed lines"),
        ({"changed_files": 101}, "a.py", "over 100 files"),
        ({"head": {"sha": HEAD, "ref": "x", "repo": None}}, "a.py", "fork"),
        ({}, ".github/workflows/test.yml", "a person merges"),
        ({}, "AGENTS.md", "a person merges"),
        ({}, "pyproject.toml", "a person merges"),
        ({}, "src/auth.py", "a person merges"),
        ({}, "src/authorization.py", "a person merges"),
    ],
)
def test_content_holds(change: dict[str, Any], path: str, hold: str | None) -> None:
    holds = gate.content_holds(pull(**change), [{"filename": path}])
    assert len(holds) == (hold is not None)
    assert hold is None or hold in holds[0]


def test_content_holds_a_rename_out_of_a_held_path() -> None:
    files = [{"filename": "x.md", "previous_filename": "AGENTS.md"}]
    assert gate.content_holds(pull(), files)


@pytest.mark.parametrize(
    ("wrote", "reviews", "checks", "hold"),
    [
        ({"claude"}, APPROVED, BOTS, None),
        ({"cursor"}, APPROVED, BOTS, None),
        ({"devin"}, APPROVED, BOTS, None),
        (set(), APPROVED, BOTS, "can't tell"),
        ({"claude"}, [review("devin-review[bot]", "COMMENTED")], BOTS, "Devin hasn't"),
        (
            {"claude"},
            [*APPROVED, review("devin-review[bot]", "DISMISSED")],
            BOTS,
            "Devin hasn't",
        ),
        ({"devin", "cursor"}, APPROVED, BOTS, "both wrote it"),
        (
            {"devin"},
            APPROVED,
            [check("Cursor Bugbot", "neutral"), *BOTS[1:]],
            "Bugbot hasn't passed",
        ),
        ({"claude"}, APPROVED, [*BOTS[:1], check("Graphify", None)], "still reviewing"),
        (
            {"claude"},
            APPROVED,
            [BOTS[0], BOTS[2]],
            "waiting up to an hour for Graphify",
        ),
    ],
)
def test_review_holds(
    wrote: set[str],
    reviews: list[dict[str, Any]],
    checks: list[dict[str, Any]],
    hold: str | None,
) -> None:
    holds = gate.review_holds(wrote, HEAD, reviews, checks, NOW)
    assert len(holds) == (hold is not None)
    assert hold is None or hold in holds[0]


def test_an_approval_of_an_older_commit_does_not_count() -> None:
    old = [review("devin-review[bot]", "APPROVED", "b" * 40)]
    assert gate.review_holds({"claude"}, HEAD, old, BOTS, NOW)


def test_a_person_named_like_a_bot_does_not_count() -> None:
    assert gate.review_holds(
        {"claude"}, HEAD, [review("devin-fan", "APPROVED")], BOTS, NOW
    )


def test_an_absent_reviewer_stops_holding_after_an_hour() -> None:
    later = NOW + timedelta(hours=1)
    assert gate.review_holds({"claude"}, HEAD, APPROVED, BOTS[2:], later) == []


def test_devin_written_work_still_needs_bugbot_after_an_hour() -> None:
    later = NOW + timedelta(hours=1)
    assert gate.review_holds({"devin"}, HEAD, APPROVED, BOTS[1:], later)


@pytest.mark.parametrize(
    ("checks", "holds"),
    [
        (BOTS, []),
        ([*BOTS, check("judge-open-prs", None)], []),
        ([check("Graphify")], ["no tests have run"]),
        ([check("lint")], ["no tests have run"]),
        ([check("pytest", "failure")], ["pytest hasn't passed"]),
        ([check("pytest", None)], ["pytest hasn't passed"]),
    ],
)
def test_ci_holds(checks: list[dict[str, Any]], holds: list[str]) -> None:
    assert gate.ci_holds(checks) == holds


SIGNED = "Done.\n\n---\n_Generated by [Claude Code](x)_"


@pytest.mark.parametrize(
    ("kind", "body", "person"),
    [
        ("User", "Please change this", True),
        ("User", SIGNED, False),
        ("User", SIGNED + "\n\nI disagree, don't merge this", True),
        ("User", "> _Generated by [Claude Code](x)_", True),
        ("User", "", False),
        ("User", None, False),
        ("Bot", "Summary", False),
    ],
)
def test_from_person(kind: str, body: str | None, person: bool) -> None:
    assert gate.from_person({"user": {"type": kind}, "body": body}) is person


def thread(*replies: str) -> list[dict[str, Any]]:
    """A finding raised before ``commit()`` was pushed, and replies to it."""
    finding = {"id": 1, "body": "Bug", "created_at": "2026-12-22T11:00:00Z"}
    return [{**finding, "html_url": "URL"}] + [
        {
            "id": 2 + n,
            "in_reply_to_id": 1,
            "user": {"type": "User"},
            "author_association": "MEMBER",
            "body": body,
            "created_at": f"2026-12-22T13:0{n}:00Z",
        }
        for n, body in enumerate(replies)
    ]


@pytest.mark.parametrize(
    ("replies", "held", "rulings"),
    [
        ([], True, 0),
        (["Declined: out of proportion."], True, 0),
        (["Partly fixed in aaaaaaa, declined the rest"], True, 0),
        (["Reproduced.\nFixed in aaaaaaa, with a test"], False, 0),
        (["Fixed in `aaaaaaa`."], False, 0),
        (["Fixed in bbbbbbb"], True, 0),
        (["Declined.", "Coordinator ruling: decline, the trigger is rare"], False, 1),
        (["Coordinator ruling: defer to CARD-1"], False, 1),
        (["> Coordinator ruling: decline\n\nIs this ruled?"], True, 0),
        (["Fixed in aaaaaaa", "Coordinator ruling: fix, it still fails"], True, 0),
        (["Coordinator ruling: decline", "No, please fix this"], True, 0),
        (["Coordinator ruling: decline", SIGNED], False, 1),
        (["````\n```\nFixed in aaaaaaa\n```\n````"], True, 0),
        (["```\n``` not a close\nFixed in aaaaaaa\n```"], True, 0),
        (["```\n1 passed\n```\nFixed in aaaaaaa"], False, 0),
        (
            ["Fixed in aaaaaaa", "Still fails:\n```text\nFixed in aaaaaaa\n```"],
            True,
            0,
        ),
    ],
)
def test_finding_holds(replies: list[str], held: bool, rulings: int) -> None:
    holds, ruled = gate.finding_holds(thread(*replies), [commit()])
    assert bool(holds) is held
    assert len(ruled) == rulings


@pytest.mark.parametrize(
    ("kind", "association", "body", "held"),
    [
        ("Bot", "CONTRIBUTOR", "Coordinator ruling: decline", True),
        ("Bot", "CONTRIBUTOR", "Fixed in aaaaaaa", False),
        ("User", "NONE", "Coordinator ruling: decline", True),
        ("User", "NONE", "Fixed in aaaaaaa", True),
    ],
)
def test_who_may_answer(kind: str, association: str, body: str, held: bool) -> None:
    threads = thread(body)
    threads[1].update(user={"type": kind}, author_association=association)
    assert bool(gate.finding_holds(threads, [commit()])[0]) is held


def test_a_commit_older_than_the_finding_did_not_fix_it() -> None:
    threads = thread("Fixed in aaaaaaa")
    threads[0]["created_at"] = "2026-12-22T12:30:00Z"
    holds, _ = gate.finding_holds(threads, [commit()])
    assert holds


def test_a_crashed_reviewer_is_named() -> None:
    checks = [check("Graphify", "timed_out"), BOTS[0]]
    assert gate.crashed_reviewers(checks) == [
        "Graphify ended as timed_out, so it reviewed nothing"
    ]


@pytest.mark.parametrize(
    ("state", "held"),
    [("clean", False), ("unstable", False), ("blocked", True), ("unknown", True)],
)
def test_merge_state_holds(state: str, held: bool) -> None:
    assert bool(gate.merge_state_holds(state)) is held


@pytest.mark.parametrize(
    ("body", "apply", "off", "refused", "title", "tried"),
    [
        (BODY, True, [], False, "Merged", True),
        (BODY, True, [], True, "Held for a person: the gate failed", True),
        (BODY, False, [], False, "Would merge", False),
        (BODY, True, [{"number": 1}], False, "Would merge", False),
        (BODY.replace("green", "amber"), True, [], False, "Held for a person", False),
    ],
)
def test_judge_all_merges_only_what_nothing_holds(
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    apply: bool,
    off: list[dict[str, Any]],
    refused: bool,
    title: str,
    tried: bool,
) -> None:
    writes: list[tuple[str, dict[str, Any]]] = []

    def api(path: str, method: str = "GET", data: dict[str, Any] | None = None) -> Any:
        if data is not None:
            writes.append((f"{method} {path}", data))
            if refused and method == "PUT":
                raise RuntimeError("405 not mergeable")
            return {}
        return pull(body_text=body)

    def pages(path: str, _key: str | None = None) -> list[dict[str, Any]]:
        lists = {
            "check-runs": BOTS,
            "comments": [],
            "commits": [commit()],
            "files": [{"filename": "src/a.py"}],
            "reviews": APPROVED,
        }
        if "/issues?" in path:
            return off
        name = path.split("?")[0].rsplit("/", 1)[-1]
        return lists.get(name, [{"number": 7, "head": {"sha": HEAD}}])

    monkeypatch.setattr(gate, "api", api)
    monkeypatch.setattr(gate, "pages", pages)
    monkeypatch.setattr(gate, "REVIEW_WAIT", timedelta(0))
    assert gate.judge_all("o/r", apply) == int(refused)
    assert writes[-1][1]["output"]["title"].startswith(title)
    merges = [write for write in writes if write[0].startswith("PUT")]
    assert merges == (
        [("PUT repos/o/r/pulls/7/merge", {"sha": HEAD, "merge_method": "merge"})]
        if tried
        else []
    )


def test_judge_all_carries_on_after_one_it_cannot_judge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shown: list[tuple[str, str]] = []

    def judge(_repo: str, number: int) -> tuple[dict[str, Any], list[str], list[str]]:
        if number == 1:
            raise TypeError("'>' not supported")
        return pull(), ["draft"], []

    monkeypatch.setattr(gate, "judge", judge)
    monkeypatch.setattr(
        gate, "record", lambda _repo, head, title, _detail: shown.append((head, title))
    )
    monkeypatch.setattr(
        gate,
        "pages",
        lambda _path: [{"number": n, "head": {"sha": str(n)}} for n in (1, 2)],
    )
    assert gate.judge_all("o/r", apply=False) == 1
    assert shown == [
        ("1", "Held for a person: the gate failed on it"),
        (HEAD, "Held for a person: draft"),
    ]


@pytest.mark.parametrize("late", ["updated_at", "off switch"])
def test_a_stop_that_arrives_while_judging_is_honoured(
    monkeypatch: pytest.MonkeyPatch, late: str
) -> None:
    calls: list[str] = []

    def api(path: str, *_: Any) -> dict[str, Any]:
        calls.append(path)
        return pull(updated_at="later") if late == "updated_at" else pull()

    monkeypatch.setattr(gate, "judge", lambda *_: (pull(), [], []))
    monkeypatch.setattr(gate, "api", api)
    monkeypatch.setattr(gate, "switched_off", lambda _repo: late == "off switch")
    assert gate.decide("o/r", 7, apply=True)[1].startswith("Held until the next run")
    assert not any(path.endswith("/merge") for path in calls)
