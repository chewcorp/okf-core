"""Check a pull request's proof, and merge the ones that need no person.

``proof`` checks the ``## Proof`` section of one pull request body. It is a
required check. ``merge`` looks at every open pull request, records on each why
it is held, and with ``--apply`` merges those with nothing holding them.
A held pull request is not blocked: a person can still merge it.

The merge job runs this file from the default branch, never from the pull
request it is judging.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CHECK = "merge-gate"
JOB = "judge-open-prs"
OFF_LABEL = "merge-gate-off"
FIELDS = ("Door", "Check", "Before", "After", "Runs after merge")
DOORS = ("green", "amber", "red")
MAX_LINES = 500
MAX_FILES = 100
REVIEW_WAIT = timedelta(hours=1)
# Deployment, credentials, permissions, workflows, agent instructions, accepted
# decisions, and releases and dependencies (pyproject.toml) stay with a person.
HELD_PATHS = re.compile(
    r"(^|/)(\.github|\.claude|\.cursor|\.agents|ansible|terraform)/"
    r"|(^|/)(AGENTS|CLAUDE|APPROVAL_POLICY)\.md$|^docs/decisions/|^pyproject\.toml$"
    r"|deploy|secret|credential|release|oauth|token|permission|auth(?!or)",
    re.IGNORECASE,
)
PLATFORMS = ("devin", "cursor", "claude", "codex")


# --- proof -----------------------------------------------------------------


def parse_proof(body: str) -> dict[str, str]:
    """Return the fields of the ``## Proof`` section, or an empty dict."""
    text = re.sub(r"<!--.*?-->", "", body.replace("\r\n", "\n"), flags=re.DOTALL)
    section = re.search(
        r"^#{2,3} Proof[ \t]*\n(.*?)(?=^#{1,2} |\Z)", text, re.DOTALL | re.MULTILINE
    )
    if section is None:
        return {}
    names = "|".join(FIELDS)
    parts = re.split(rf"^[-*] \**({names}):\**", section[1], flags=re.MULTILINE)
    return {name: value.strip() for name, value in zip(parts[1::2], parts[2::2])}


def proof_problems(body: str) -> list[str]:
    """Return what the ``## Proof`` section still lacks."""
    proof = parse_proof(body)
    if not proof:
        return ["add a '## Proof' section; the pull request template shows it"]
    empty = {"", "tbd", "todo", "n/a", "none", "-"}
    problems = [
        f"fill in '{name}'"
        for name in FIELDS
        if proof.get(name, "").strip("`. ").lower() in empty
    ]
    if proof.get("Door") and proof["Door"].lower() not in DOORS:
        problems.append("'Door' must be green, amber or red, as on the card")
    return problems


# --- merge -----------------------------------------------------------------


def writers(branch: str, commits: list[dict[str, Any]]) -> set[str]:
    """Return the agent platforms that wrote the pull request."""
    text = [branch.split("/")[0]]
    for commit in commits:
        if len(commit["parents"]) > 1:
            continue
        detail = commit["commit"]
        text += [detail["author"]["name"], detail["author"]["email"]]
        text += re.findall(
            r"(?im)^(?:co-authored-by|claude-session):.*$", detail["message"]
        )
    joined = " ".join(text).lower()
    return {platform for platform in PLATFORMS if platform in joined}


def content_holds(pull: dict[str, Any], files: list[dict[str, Any]]) -> list[str]:
    """Return holds that come from what the pull request changes."""
    holds = []
    if pull["draft"]:
        holds.append("draft")
    if pull["head"]["repo"] is None or (
        pull["head"]["repo"]["full_name"] != pull["base"]["repo"]["full_name"]
    ):
        holds.append("comes from a fork")
    if any(label["name"] == "hold" for label in pull["labels"]):
        holds.append("has the hold label")
    if pull["additions"] + pull["deletions"] > MAX_LINES:
        holds.append(f"over {MAX_LINES} changed lines")
    if pull["changed_files"] > MAX_FILES:
        holds.append(f"over {MAX_FILES} files")
    paths = [
        path for f in files for path in (f["filename"], f.get("previous_filename", ""))
    ]
    held = sorted(path for path in paths if HELD_PATHS.search(path))
    if held:
        holds.append(f"changes {held[0]}, which a person merges")
    return holds


def proof_holds(body: str) -> list[str]:
    """Return holds that come from the proof section."""
    if proof_problems(body):
        return ["proof is incomplete"]
    proof = parse_proof(body)
    holds = []
    if proof["Door"].lower() != "green":
        holds.append(f"door is {proof['Door'].lower()}")
    if proof["Runs after merge"].lower().startswith("not yet run"):
        holds.append("a step that runs after merging hasn't been run")
    return holds


def _verdict(reviews: list[dict[str, Any]], name: str, head: str) -> str | None:
    """Return the platform's latest verdict on ``head``."""
    states = [
        review["state"]
        for review in reviews
        if name in (review["user"] or {}).get("login", "").lower()
        and review["user"]["login"].endswith("[bot]")
        and review["commit_id"] == head
    ]
    decided = [state for state in states if state != "COMMENTED"]
    return (decided or states or [None])[-1]


def review_holds(
    wrote: set[str],
    head: str,
    reviews: list[dict[str, Any]],
    checks: list[dict[str, Any]],
    now: datetime,
) -> list[str]:
    """Return holds until a platform that didn't write the change has passed it."""
    by_name = {check["name"]: check for check in checks}
    bugbot, graphify = by_name.get("Cursor Bugbot"), by_name.get("Graphify")
    devin = _verdict(reviews, "devin", head)
    holds = [
        f"{check['name']} is still reviewing"
        for check in (bugbot, graphify)
        if check and check["status"] != "completed"
    ]
    absent = [
        name
        for name, seen in (
            ("Cursor Bugbot", bugbot),
            ("Graphify", graphify),
            ("Devin Review", devin),
        )
        if not seen
    ]
    started = [check["started_at"] for check in checks if check["started_at"]]
    if absent and (
        not started
        or now - datetime.fromisoformat(min(started).replace("Z", "+00:00"))
        < REVIEW_WAIT
    ):
        holds.append(f"waiting up to an hour for {' and '.join(absent)}")
    if not wrote:
        holds.append("can't tell which platform wrote it")
    elif "devin" not in wrote:
        if devin != "APPROVED":
            holds.append("Devin hasn't approved this commit")
    elif "cursor" in wrote:
        holds.append("Devin and Cursor both wrote it, so neither can approve it")
    elif not bugbot or bugbot["conclusion"] != "success":
        holds.append("Devin wrote it and Bugbot hasn't passed this commit")
    return holds


def comment_holds(
    comments: list[dict[str, Any]], commits: list[dict[str, Any]]
) -> list[str]:
    """Hold when a person has commented since the last commit.

    ``comments`` holds conversation comments and reviews. A comment on a line
    opens a thread, which GitHub itself blocks on until it is resolved.
    """
    pushed = max(commit["commit"]["committer"]["date"] for commit in commits)
    # Agents post under a person's login, and Claude Code signs what it posts.
    if any(
        (comment["user"] or {}).get("type") == "User"
        and "_Generated by [Claude Code]" not in comment["body"]
        and comment["body"]  # a reply on a thread makes a review with no body
        and (comment.get("created_at") or comment["submitted_at"]) > pushed
        for comment in comments
    ):
        return ["a person commented after the last commit"]
    return []


def ci_holds(checks: list[dict[str, Any]]) -> list[str]:
    """Return holds from GitHub Actions checks, required or not."""
    ours = [
        check
        for check in checks
        if check["app"]["slug"] == "github-actions"
        and check["name"] not in (CHECK, JOB)
    ]
    bad = sorted(
        check["name"]
        for check in ours
        if check["conclusion"] not in ("success", "neutral", "skipped")
    )
    if not ours:
        return ["no tests have run"]
    return [f"{bad[0]} hasn't passed"] if bad else []


def merge_state_holds(state: str) -> list[str]:
    """Return holds from GitHub's own view of whether the branch can merge."""
    reasons = {
        "behind": "branch is behind main",
        "dirty": "conflicts with main",
        "blocked": "GitHub blocks it: an open review comment or a required check",
    }
    if state in ("clean", "unstable"):
        return []
    return [reasons.get(state, f"GitHub reports it as {state}")]


# --- GitHub ----------------------------------------------------------------


def api(path: str, method: str = "GET", data: dict[str, Any] | None = None) -> Any:
    """Call the GitHub REST API with the ``gh`` command."""
    command = ["gh", "api", path, "--method", method]
    if data is not None:
        command += ["--input", "-"]
    result = subprocess.run(
        command,
        input=None if data is None else json.dumps(data),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"{method} {path}: {result.stderr.strip()}")
    return json.loads(result.stdout)


def pages(path: str, key: str | None = None) -> list[dict[str, Any]]:
    """Read every page of a GitHub list."""
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        data = api(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
        batch = data[key] if key else data
        items += batch
        if len(batch) < 100:
            return items
        page += 1


def judge(
    repo: str, number: int
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """Return the pull request, its checks and everything holding it."""
    path = f"repos/{repo}/pulls/{number}"
    pull = api(path)
    if pull["mergeable_state"] == "unknown":  # GitHub computes it on first read
        time.sleep(5)
        pull = api(path)
    head = pull["head"]["sha"]
    checks = pages(f"repos/{repo}/commits/{head}/check-runs", "check_runs")
    commits = pages(f"{path}/commits")
    reviews = pages(f"{path}/reviews")
    wrote = writers(pull["head"]["ref"], commits)
    holds = (
        content_holds(pull, pages(f"{path}/files"))
        + proof_holds(pull["body"] or "")
        + comment_holds(
            pages(f"repos/{repo}/issues/{number}/comments") + reviews, commits
        )
        + ci_holds(checks)
        + review_holds(wrote, head, reviews, checks, datetime.now(timezone.utc))
        + merge_state_holds(pull["mergeable_state"])
    )
    return pull, checks, holds


def record(
    repo: str, head: str, checks: list[dict[str, Any]], title: str, detail: str
) -> None:
    """Show the verdict on the pull request, without repeating an unchanged one."""
    if any(c["name"] == CHECK and c["output"]["title"] == title for c in checks):
        return
    api(
        f"repos/{repo}/check-runs",
        "POST",
        {
            "name": CHECK,
            "head_sha": head,
            "status": "completed",
            "conclusion": "neutral",
            "output": {"title": title, "summary": detail},
        },
    )


def judge_all(repo: str, apply: bool) -> int:
    """Judge every open pull request into main; return 1 if any call failed."""
    failed = 0
    if apply and pages(f"repos/{repo}/issues?state=open&labels={OFF_LABEL}"):
        print(f"An open {OFF_LABEL} issue turns merging off")
        apply = False
    for item in pages(f"repos/{repo}/pulls?state=open&base=main"):
        number = item["number"]
        try:
            pull, checks, holds = judge(repo, number)
            head = pull["head"]["sha"]
            detail = "\n".join(f"- {hold}" for hold in holds) or "Nothing holds it."
            if holds:
                title = f"Held for a person: {holds[0]}"[:250]
            elif not apply:
                title = "Would merge: automatic merging is off"
            else:
                title = "Merged: nothing held it"
                try:
                    # GitHub refuses if the head has moved since it was judged.
                    api(
                        f"repos/{repo}/pulls/{number}/merge",
                        "PUT",
                        {"sha": head, "merge_method": "merge"},
                    )
                except RuntimeError as error:
                    title, detail = "GitHub refused the merge", str(error)
                    failed = 1
            print(f"#{number} {title}\n{detail}")
            record(repo, head, checks, title, detail)
        except RuntimeError as error:
            print(f"#{number} could not be judged: {error}", file=sys.stderr)
            failed = 1
    return failed


def main(argv: list[str] | None = None) -> int:
    """Run the ``proof`` or ``merge`` command."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("proof", "merge"))
    parser.add_argument("--apply", action="store_true", help="merge what passes")
    args = parser.parse_args(argv)
    if args.command == "merge":
        return judge_all(os.environ["GITHUB_REPOSITORY"], args.apply)
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text("utf-8"))
    problems = proof_problems(event["pull_request"]["body"] or "")
    for problem in problems:
        print(f"::error::{problem}")
    if problems:
        template = Path(".github/pull_request_template.md").read_text("utf-8")
        print(f"\nEdit the pull request description to include this:\n\n{template}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
