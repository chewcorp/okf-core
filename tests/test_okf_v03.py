"""OKF v0.3 behavior that v0.2 and unversioned bundles must not silently pick up."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from okf_core import (
    BundleConfig,
    ProfileConfig,
    build_bundle_graph,
    bundle_declared_okf_version,
    concept_trust_tier,
    parse_concept_document,
    parse_log,
    preserved_root_index_frontmatter,
    serialize_concept_document,
    status_is_stable,
    validate_bundle,
    validate_concept_document_with_profile,
)
from okf_core.attribution import check_attribution_consistency
from okf_core.cli import cli
from okf_core.config import load_config
from okf_core.documents import ConceptDocument
from okf_core.index import render_root_index_preserving_frontmatter
from okf_core.logs import log_conformance_findings, plan_log_append
from okf_core.patching import (
    DocumentChangePlanningError,
    _same_verification_instant,
    _validate_okf_timestamp,
)
from okf_core.validation import _provenance_lifecycle_findings


def _bundle(root: Path) -> BundleConfig:
    return BundleConfig(
        name="docs",
        bundle_root=root.resolve(strict=False),
        include=("**/*.md",),
        exclude=(),
        reserved_filenames=("index.md", "log.md"),
        concept_path_strategy="relative-path",
    )


def _concept(path: Path, body: str = "Body\n", *, frontmatter: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = f"{frontmatter}\n" if frontmatter else ""
    path.write_text(
        f"---\ntype: concept\ntitle: {path.stem}\n{extra}---\n{body}",
        encoding="utf-8",
        newline="\n",
    )


def _declare(root: Path, version: str | None) -> None:
    if version is None:
        return
    (root / "index.md").write_text(
        f"---\nokf_version: '{version}'\n---\n# Index\n",
        encoding="utf-8",
        newline="\n",
    )


@pytest.mark.parametrize("version", ["0.3", "0.2", None])
def test_bare_link_resolves_from_the_file_or_falls_back(
    tmp_path: Path, version: str | None
) -> None:
    root = tmp_path / "docs"
    _concept(root / "topics" / "note.md", body="See [other](other.md).\n")
    _concept(root / "other.md")
    _declare(root, version)

    graph = build_bundle_graph(_bundle(root))
    resolved = [link.target_concept_id for link in graph.links]

    if version == "0.3":
        assert resolved == []
        assert (
            graph.broken_links[0].target_path
            == (root / "topics" / "other.md").resolve()
        )
    else:
        assert resolved == ["other"]
        assert graph.links[0].target_path == (root / "other.md").resolve()


@pytest.mark.parametrize("version", ["0.3", "0.2", None])
def test_existing_file_relative_target_wins_over_bundle_root(
    tmp_path: Path, version: str | None
) -> None:
    root = tmp_path / "docs"
    _concept(root / "topics" / "note.md", body="See [other](other.md).\n")
    _concept(root / "topics" / "other.md")
    _concept(root / "other.md")
    _declare(root, version)

    graph = build_bundle_graph(_bundle(root))

    assert [link.target_concept_id for link in graph.links] == ["topics/other"]


def test_leading_slash_resolves_from_the_bundle_root_on_v03(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _concept(root / "topics" / "note.md", body="See [other](/other.md).\n")
    _concept(root / "other.md")
    _declare(root, "0.3")

    graph = build_bundle_graph(_bundle(root))

    assert [link.target_concept_id for link in graph.links] == ["other"]


@pytest.mark.parametrize("version", ["0.3", "0.2", None])
def test_superseded_by_uses_the_same_path_rule(
    tmp_path: Path, version: str | None
) -> None:
    root = tmp_path / "docs"
    _concept(
        root / "topics" / "old.md",
        frontmatter="status: deprecated\nsuperseded_by: replacement.md",
    )
    _concept(root / "replacement.md")
    _declare(root, version)

    graph = build_bundle_graph(_bundle(root))
    resolved = [link.target_concept_id for link in graph.links]

    if version == "0.3":
        assert resolved == []
    else:
        assert resolved == ["replacement"]


def test_verification_before_generated_at_does_not_count() -> None:
    frontmatter = {
        "generated": {"by": "agent:writer", "at": "2026-06-20T12:00:00Z"},
        "verified": [
            {"by": "human:ada", "at": "2026-06-20T11:59:59Z"},
            {"by": "process:nightly", "at": "2026-06-20T12:00:00Z"},
        ],
    }

    assert concept_trust_tier(frontmatter) == "machine-confirmed"


def test_verification_on_or_after_generated_at_can_be_human_reviewed() -> None:
    frontmatter = {
        "generated": {"by": "agent:writer", "at": "2026-06-20"},
        "verified": [{"by": "human:ada", "at": "2026-06-20T00:00:00Z"}],
    }

    assert concept_trust_tier(frontmatter) == "human-reviewed"


def test_stamp_verified_accepts_date_only_history(tmp_path: Path) -> None:
    from okf_core.patching import plan_stamp_verified

    path = tmp_path / "note.md"
    path.write_text(
        "---\n"
        "type: concept\n"
        "verified:\n"
        "  - { by: human:ada, at: 2026-06-20 }\n"
        "---\n"
        "Body\n",
        encoding="utf-8",
    )

    plan = plan_stamp_verified(
        _bundle(tmp_path), path, "process:nightly", at="2026-06-21T00:00:00Z"
    )

    assert plan.changed is True


def test_date_only_timestamp_is_start_of_day_utc() -> None:
    instant = _validate_okf_timestamp(
        Path("note.md"), "2026-06-30", field_name="generated.at"
    )

    assert instant == datetime(2026, 6, 30, tzinfo=timezone.utc)


def test_incomplete_verification_is_a_warning_and_does_not_count() -> None:
    content = "---\ntype: concept\nverified:\n  - { by: human:ada }\n---\nBody\n"
    findings = _provenance_lifecycle_findings(Path("note.md"), content)

    assert [(finding.severity, finding.field) for finding in findings] == [
        ("warning", "verified")
    ]
    assert "both" in findings[0].message
    assert (
        concept_trust_tier(parse_concept_document(content).frontmatter) == "unverified"
    )


@pytest.mark.parametrize(
    ("status", "stable"),
    [
        (None, True),
        ("", True),
        ("stable", True),
        ("draft", False),
        ("deprecated", False),
        ("wip", False),
    ],
)
def test_unknown_status_is_not_stable(status: str | None, stable: bool) -> None:
    assert status_is_stable(status) is stable


def test_unterminated_log_frontmatter_blocks_a_rewrite(tmp_path: Path) -> None:
    from okf_core.logs import plan_log_append
    from okf_core.patching import DocumentChangePlanningError

    root = tmp_path / "docs"
    root.mkdir()
    log_path = root / "log.md"
    log_path.write_text(
        "---\ntitle: Incident Notes\nx-owner: ops\n\n## 2026-06-20\n* **Update**: hi\n",
        encoding="utf-8",
    )
    original = log_path.read_text(encoding="utf-8")

    with pytest.raises(DocumentChangePlanningError, match="unparseable"):
        plan_log_append(
            _bundle(root), "Added a note.", date=datetime(2026, 6, 21).date()
        )

    assert log_path.read_text(encoding="utf-8") == original


def test_stamp_verified_keeps_extension_fields_on_date_only_history(
    tmp_path: Path,
) -> None:
    from okf_core.patching import plan_stamp_verified

    path = tmp_path / "note.md"
    path.write_text(
        "---\n"
        "type: concept\n"
        "verified:\n"
        "  - { by: human:ada, at: 2026-06-20, x-evidence: review-42 }\n"
        "---\n"
        "Body\n",
        encoding="utf-8",
    )

    plan = plan_stamp_verified(
        _bundle(tmp_path), path, "process:nightly", at="2026-06-21T00:00:00Z"
    )
    document = parse_concept_document(plan.proposed_content)
    first = document.frontmatter["verified"][0]

    assert first["at"] == datetime(2026, 6, 20).date() or str(first["at"]).startswith(
        "2026-06-20"
    )
    assert first["x-evidence"] == "review-42"


def test_malformed_source_url_does_not_abort_the_graph(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _concept(
        root / "note.md",
        body="See [other](other.md).\n",
        frontmatter="sources: { resource: 'https://[::1' }",
    )
    _concept(root / "other.md")
    _declare(root, "0.3")

    graph = build_bundle_graph(_bundle(root))

    assert [link.target_concept_id for link in graph.links] == ["other"]


def test_empty_status_list_is_not_a_validation_error(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    concept = root / "note.md"
    _concept(concept, frontmatter="status: []")
    config_path = tmp_path / "okf-core.toml"
    config_path.write_text(f'[defaults]\nbundle_root = "{root}"\n', encoding="utf-8")
    config = load_config(config_path=config_path)

    findings = validate_bundle(config.bundles["default"], config)

    assert concept.resolve() not in findings
    assert all(
        finding.field != "status"
        for path_findings in findings.values()
        for finding in path_findings
    )


def test_bare_sources_mapping_validates(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    concept = root / "note.md"
    _concept(concept, frontmatter="sources:\n  resource: https://example.com/a")
    config_path = tmp_path / "okf-core.toml"
    config_path.write_text(f'[defaults]\nbundle_root = "{root}"\n', encoding="utf-8")
    config = load_config(config_path=config_path)

    findings = validate_bundle(config.bundles["default"], config)

    assert all(
        finding.field != "sources"
        for path_findings in findings.values()
        for finding in path_findings
    )


def test_leading_thematic_break_is_not_log_frontmatter() -> None:
    content = (
        "---\n\n"
        "# Directory Update Log\n\n"
        "## 2026-05-22\n"
        "* **Update**: Added a note.\n"
    )

    parsed = parse_log(content)

    assert parsed.problems == ()
    assert log_conformance_findings(parsed) == ()


@pytest.mark.parametrize("title", ["# Log", "   # Log", "Ops Log\n======="])
def test_leading_thematic_break_with_later_break_is_not_frontmatter(title: str) -> None:
    content = (
        f"---\n{title}\n\n"
        "## 2026-11-28\n\n- did a thing\n\n"
        "---\n\n## 2026-11-27\n\n- other\n"
    )

    assert all(
        problem.message != "log.md has no frontmatter"
        for problem in parse_log(content).problems
    )


@pytest.mark.parametrize(
    "preamble", ["key: v", "#metadata\nkey: v", "Ops: Log\n========"]
)
def test_log_frontmatter_is_reported_with_a_later_thematic_break(preamble: str) -> None:
    content = f"---\n{preamble}\n---\n# Log\n\n## 2026-11-28\n\n- entry\n\n---\n"

    assert "log.md has no frontmatter" in {
        problem.message for problem in parse_log(content).problems
    }


@pytest.mark.parametrize("key", ["key", "x.owner"])
def test_log_frontmatter_key_after_a_comment_is_reported(key: str) -> None:
    content = f"---\n# metadata\n{key}: v\n\n---\n# Log\n\n## 2026-11-28\n\n- a\n"

    assert "log.md has no frontmatter" in {
        problem.message for problem in parse_log(content).problems
    }


def test_log_frontmatter_key_after_a_comment_blocks_append(tmp_path: Path) -> None:
    content = "---\n# metadata\nkey: v\n\n---\n# Log\n\n## 2026-11-28\n\n- a\n"
    log_path = tmp_path / "log.md"
    log_path.write_text(content, encoding="utf-8")

    with pytest.raises(DocumentChangePlanningError, match="unparseable"):
        plan_log_append(_bundle(tmp_path), "New entry.", date=date(2026, 11, 29))

    assert log_path.read_text(encoding="utf-8") == content


@pytest.mark.parametrize("rest", ["key: v\n", "---\n\nkey: v\n\n---\n"])
def test_log_key_outside_initial_delimiters_is_not_frontmatter(rest: str) -> None:
    content = f"---\n# Log\n\n{rest}"

    assert "log.md has no frontmatter" not in {
        problem.message for problem in parse_log(content).problems
    }


def test_quoted_string_survives_index_serialization() -> None:
    document = parse_concept_document(
        "---\nokf_version: '0.3'\nx-release: '1e3'\n---\n# Index\n"
    )
    dumped = serialize_concept_document(document)
    again = parse_concept_document(dumped)

    assert again.frontmatter["x-release"] == "1e3"


def test_explicit_binary_integer_tag_is_a_parse_error() -> None:
    from okf_core.documents import DocumentParseError

    with pytest.raises(DocumentParseError):
        parse_concept_document("---\ntype: concept\nflag: !!int 0b10\n---\nBody\n")


def test_empty_status_list_is_stable() -> None:
    assert status_is_stable([]) is True


def test_null_generated_at_is_a_warning() -> None:
    findings = _provenance_lifecycle_findings(
        Path("note.md"),
        "---\ntype: concept\ngenerated: { by: human:ada, at: null }\n---\nBody\n",
    )

    assert [(finding.severity, finding.field) for finding in findings] == [
        ("warning", "generated.at")
    ]


def test_bare_sources_mapping_is_a_path_field_edge(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _concept(
        root / "topics" / "note.md",
        frontmatter="sources:\n  resource: neighbor.md",
    )
    _concept(root / "topics" / "neighbor.md")
    _declare(root, "0.3")

    graph = build_bundle_graph(_bundle(root))

    assert [link.target_concept_id for link in graph.links] == ["topics/neighbor"]


def test_log_md_frontmatter_is_a_conformance_error() -> None:
    content = (
        "---\ntitle: notes\n---\n"
        "# Directory Update Log\n\n"
        "## 2026-05-22\n"
        "* **Update**: Added a note.\n"
    )
    parsed = parse_log(content)

    assert parsed.sections[0].date == "2026-05-22"
    findings = log_conformance_findings(parsed)
    assert findings[0].severity == "error"
    assert findings[0].message == "log.md has no frontmatter"


def test_yaml_12_core_schema_rejects_yaml_11_bools_and_octal() -> None:
    document = parse_concept_document(
        "---\n"
        "type: concept\n"
        "flag: yes\n"
        "enabled: true\n"
        "decimal: 010\n"
        "octal: 0o10\n"
        "clock: 1:23:45\n"
        "when: 2026-06-30\n"
        "---\n"
        "Body\n"
    )

    assert document.frontmatter["flag"] == "yes"
    assert document.frontmatter["enabled"] is True
    assert document.frontmatter["decimal"] == 10
    assert document.frontmatter["octal"] == 8
    assert document.frontmatter["clock"] == "1:23:45"
    assert str(document.frontmatter["when"]) == "2026-06-30"


def test_extension_keys_and_superseded_by_are_not_unknown_fields() -> None:
    document = ConceptDocument(
        frontmatter={
            "type": "concept",
            "title": "Old",
            "status": "deprecated",
            "superseded_by": "/metrics/new.md",
            "x-acme-owner": "ada",
        }
    )
    profile = ProfileConfig(required_frontmatter=(), optional_frontmatter=("title",))

    assert validate_concept_document_with_profile(document, profile) == ()


def test_v03_bundle_validates_and_writes(tmp_path: Path) -> None:
    config_path = tmp_path / "okf-core.toml"
    config_path.write_text(
        f'[defaults]\nbundle_root = "{tmp_path}"\n', encoding="utf-8"
    )
    (tmp_path / "index.md").write_text(
        "---\n"
        "okf_version: '0.3'\n"
        "title: Acme retail\n"
        "description: Sales and margin.\n"
        "license: CC-BY-4.0\n"
        "x-acme-owner: ada\n"
        "---\n"
        "# Old heading\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "old.md").write_text(
        "---\n"
        "type: concept\n"
        "status: deprecated\n"
        "superseded_by: /new.md\n"
        "x-acme-owner: ada\n"
        "generated: { by: agent:cursor, at: 2026-06-20 }\n"
        "verified:\n"
        "  - { by: human:ada, at: 2026-06-21 }\n"
        "---\n"
        "Body\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "new.md").write_text(
        "---\ntype: concept\ntitle: New\n---\nBody\n",
        encoding="utf-8",
        newline="\n",
    )
    runner = CliRunner()

    validated = runner.invoke(cli, ["validate", "--config", str(config_path)])
    assert validated.exit_code == 0, validated.stdout
    assert "0 errors" in validated.stderr

    indexed = runner.invoke(cli, ["index", "--config", str(config_path)])
    assert indexed.exit_code == 0, indexed.stdout
    regenerated = parse_concept_document(
        (tmp_path / "index.md").read_text(encoding="utf-8")
    )
    assert regenerated.frontmatter["okf_version"] == "0.3"
    assert regenerated.frontmatter["title"] == "Acme retail"
    assert regenerated.frontmatter["description"] == "Sales and margin."
    assert regenerated.frontmatter["license"] == "CC-BY-4.0"
    assert regenerated.frontmatter["x-acme-owner"] == "ada"

    stamped = runner.invoke(
        cli,
        [
            "stamp-status",
            "new.md",
            "--status",
            "stable",
            "--config",
            str(config_path),
        ],
    )
    assert stamped.exit_code == 0, stamped.stderr
    assert json.loads(stamped.stdout)["changed"] is True

    config = load_config(config_path=config_path)
    findings = validate_bundle(config.bundles["default"], config)
    assert all(
        finding.severity != "error"
        for path_findings in findings.values()
        for finding in path_findings
    )


def test_negative_integer_and_null_string_round_trip() -> None:
    document = parse_concept_document(
        "---\ntype: concept\nx-count: -010\nx-label: 'null'\n---\nBody\n"
    )
    dumped = serialize_concept_document(document)
    again = parse_concept_document(dumped)

    assert document.frontmatter["x-count"] == -10
    assert again.frontmatter["x-count"] == -10
    assert again.frontmatter["x-label"] == "null"


@pytest.mark.parametrize("content", ["---\nnot a key\n", "---\n\n"])
def test_log_preamble_without_a_key_is_not_frontmatter(content: str) -> None:
    assert parse_log(content).problems == ()


def test_impossible_calendar_date_is_rejected() -> None:
    with pytest.raises(DocumentChangePlanningError):
        _validate_okf_timestamp(Path("note.md"), "2026-13-40", field_name="verified.at")


def test_invalid_verification_instant_is_not_a_duplicate() -> None:
    assert _same_verification_instant("2026-06-20", "2026-13-40") is False


def test_stamp_verified_keeps_an_integer_keyed_extension(tmp_path: Path) -> None:
    from okf_core.patching import plan_stamp_verified

    path = tmp_path / "note.md"
    path.write_text(
        "---\n"
        "type: concept\n"
        "verified:\n"
        "  - by: human:ada\n"
        "    at: 2026-06-20\n"
        "    x-evidence: {2026: review-42}\n"
        "---\n"
        "Body\n",
        encoding="utf-8",
    )

    plan = plan_stamp_verified(
        _bundle(tmp_path), path, "process:nightly", at="2026-06-21T00:00:00Z"
    )
    document = parse_concept_document(plan.proposed_content)
    history = document.frontmatter["verified"]

    assert plan.changed is True
    assert history[1]["by"] == "process:nightly"
    assert "review-42" in history[0]["x-evidence"].values()


def test_setext_title_after_a_thematic_break_is_not_frontmatter() -> None:
    content = (
        "---\n\n"
        "Ops: Incident Notes\n"
        "===================\n\n"
        "## 2026-06-20\n"
        "* **Update**: Added a note.\n"
    )

    parsed = parse_log(content)

    assert parsed.problems == ()
    assert parsed.title == "Ops: Incident Notes"


def test_bare_sources_mapping_matches_a_footnote() -> None:
    findings = check_attribution_consistency(
        {"sources": {"id": "src", "resource": "https://example.com/a"}},
        "See the note.[^src]\n\n[^src]: details\n",
    )

    assert findings == ()


def test_trust_tier_ignores_generated_and_verified_values_that_are_not_events() -> None:
    human = {"by": "human:ada", "at": "2026-06-20"}

    assert (
        concept_trust_tier({"generated": "nope", "verified": [human]}) == "unverified"
    )
    assert (
        concept_trust_tier({"generated": {"by": "agent:writer"}, "verified": [human]})
        == "unverified"
    )
    assert concept_trust_tier({"verified": human}) == "human-reviewed"
    assert concept_trust_tier({"verified": "nope"}) == "unverified"
    assert (
        concept_trust_tier({"verified": [{"by": "human:ada", "at": "yesterday"}]})
        == "unverified"
    )


def test_path_fields_follow_only_concept_paths(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _concept(
        root / "topics" / "old.md",
        body="See [other](other.md).\n",
        frontmatter=(
            "superseded_by: other.md\n"
            "executor: nightly\n"
            "attester:\n"
            "  resource: /other.md\n"
            "computation: quarterly report\n"
            "resource: ./local.md\n"
            "sources:\n"
            "  - { resource: neighbor }\n"
            "  - { resource: '#local' }\n"
        ),
    )
    _concept(root / "topics" / "other.md")
    _concept(root / "topics" / "local.md")
    _concept(root / "other.md")
    _declare(root, "0.3")

    graph = build_bundle_graph(_bundle(root))
    resolved = [
        link.target_concept_id
        for link in graph.links
        if link.target_concept_id is not None
    ]

    assert len(resolved) == len(graph.links)
    assert sorted(resolved) == ["other", "topics/local", "topics/other"]


def test_citation_with_a_web_address_is_not_a_path_field_edge(
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    _concept(
        root / "topics" / "note.md",
        frontmatter=(
            "sources:\n" "  - { resource: 'Some prose — https://example.com/a.md' }\n"
        ),
    )
    _declare(root, "0.3")

    graph = build_bundle_graph(_bundle(root))

    assert graph.links == ()
    assert graph.broken_links == ()


def test_path_fields_still_follow_note_paths_with_spaces(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _concept(
        root / "topics" / "note.md",
        frontmatter=(
            "sources:\n"
            "  - { resource: neighbor.md }\n"
            "  - { resource: /other.md }\n"
            "  - { resource: 'my note.md' }\n"
        ),
    )
    _concept(root / "topics" / "neighbor.md")
    _concept(root / "other.md")
    _concept(root / "topics" / "my note.md")
    _declare(root, "0.3")

    graph = build_bundle_graph(_bundle(root))
    resolved = sorted(
        link.target_concept_id
        for link in graph.links
        if link.target_concept_id is not None
    )

    assert graph.broken_links == ()
    assert resolved == ["other", "topics/my note", "topics/neighbor"]


def test_root_index_helpers_tolerate_a_bad_declaration(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    bundle = _bundle(root)
    nested = root / "topics"

    assert bundle_declared_okf_version(bundle) is None
    assert preserved_root_index_frontmatter(bundle, root) == {}
    assert preserved_root_index_frontmatter(bundle, nested) == {}

    rendered = render_root_index_preserving_frontmatter(
        "# Index\n",
        bundle,
        root,
        "---\nokf_version: 0.3\ntitle: Kept\n---\n# Index\n",
        force=False,
    )
    kept = parse_concept_document(rendered)
    assert kept.frontmatter["title"] == "Kept"
    assert "okf_version" not in kept.frontmatter

    unreadable = render_root_index_preserving_frontmatter(
        "# Index\n", bundle, root, "---\n: [\n", force=False
    )
    assert parse_concept_document(unreadable).frontmatter == {}

    index = root / "index.md"
    index.write_text(
        "---\nokf_version: '0.3'\ntitle: Kept\n---\n# Index\n", encoding="utf-8"
    )
    assert preserved_root_index_frontmatter(bundle, root) == {"title": "Kept"}
    assert bundle_declared_okf_version(bundle) == (0, 3)

    index.write_text("---\nokf_version: 'nope'\n---\n# Index\n", encoding="utf-8")
    assert bundle_declared_okf_version(bundle) is None

    index.write_bytes(b"\xff")
    assert preserved_root_index_frontmatter(bundle, root) == {}
    assert bundle_declared_okf_version(bundle) is None
