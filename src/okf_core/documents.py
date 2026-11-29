"""Markdown concept document parsing and serialization."""

from __future__ import annotations

import re
from collections.abc import Hashable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from okf_core.config import ProfileConfig, TaxonomyConfig, TypeFieldsConfig

import yaml
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode, ScalarNode

# YAML 1.2 core schema (OKF v0.3 §4). PyYAML's SafeLoader is YAML 1.1:
# yes/no/on/off are booleans, leading-zero integers are octal, and
# sexagesimal values are numbers. Core schema keeps only true/false, decimal
# integers (leading zeros included), 0o/0x integers, and the core float forms.
# Native timestamps stay: OKF §5 requires consumers to accept them.
_YAML12_BOOL = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
_YAML12_INT = re.compile(r"^(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$")
_YAML12_FLOAT = re.compile(
    r"^(?:[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?"
    r"|[-+]?\.(?:inf|Inf|INF)"
    r"|\.(?:nan|NaN|NAN))$"
)
_YAML11_SCHEMA_TAGS = frozenset(
    {
        "tag:yaml.org,2002:bool",
        "tag:yaml.org,2002:int",
        "tag:yaml.org,2002:float",
    }
)


class DocumentParseError(Exception):
    """Raised when a concept document cannot be parsed."""


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects repeated explicit mapping keys."""

    def construct_mapping(
        self,
        node: yaml.Node,
        deep: bool = False,
    ) -> dict[Any, Any]:
        if isinstance(node, MappingNode):
            seen: set[Hashable] = set()
            for key_node, _ in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    continue
                key = self.construct_object(key_node, deep=deep)
                if isinstance(key, Hashable) and key in seen:
                    raise ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"found duplicate key {key!r}",
                        key_node.start_mark,
                    )
                if isinstance(key, Hashable):
                    seen.add(key)
        return super().construct_mapping(node, deep=deep)


def _construct_yaml12_int(loader: yaml.SafeLoader, node: ScalarNode) -> int:
    """Parse a YAML 1.2 core integer.

    PyYAML's own int constructor treats a leading zero as octal. Core schema
    decimal integers keep that zero (``010`` is ten) and use ``0o`` for octal.
    A value the tag cannot parse becomes a constructor error, which the
    document parser reports, instead of an uncaught ``ValueError``.
    """

    value = str(loader.construct_scalar(node))
    sign = -1 if value[:1] == "-" else 1
    if value[:1] in "+-":
        value = value[1:]
    try:
        if value[:2].lower() in {"0o", "0x"}:
            return sign * int(value, 0)
        return sign * int(value, 10)
    except ValueError as exc:
        raise ConstructorError(
            None,
            None,
            f"invalid YAML 1.2 integer: {value!r}",
            node.start_mark,
        ) from exc


def _yaml12_plain_scalar_is_not_a_string(value: str) -> bool:
    """Return whether a plain scalar would not load back as a string.

    The reader uses YAML 1.2 core plus native timestamps. A dumped string
    must be quoted when that reader would otherwise turn it into a number,
    boolean, null, or timestamp.
    """

    if value in {"~", "null", "Null", "NULL"}:
        return True
    if (
        _YAML12_BOOL.fullmatch(value)
        or _YAML12_INT.fullmatch(value)
        or _YAML12_FLOAT.fullmatch(value)
    ):
        return True
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[Tt ].*)?", value))


def _represent_yaml12_str(dumper: yaml.SafeDumper, data: str) -> yaml.Node:
    node = yaml.representer.SafeRepresenter.represent_str(dumper, data)
    if node.style is None and _yaml12_plain_scalar_is_not_a_string(data):
        node.style = "'"
    return node


class _Yaml12SafeDumper(yaml.SafeDumper):
    """Safe dumper that quotes strings the v0.3 reader would not keep as strings."""


_Yaml12SafeDumper.add_representer(str, _represent_yaml12_str)


def _install_yaml12_core(loader_cls: type[yaml.SafeLoader]) -> None:
    copied: dict[str | None, list[tuple[str, re.Pattern[str]]]] = {}
    for key, entries in loader_cls.yaml_implicit_resolvers.items():
        kept = [
            (tag, regexp) for tag, regexp in entries if tag not in _YAML11_SCHEMA_TAGS
        ]
        if kept:
            copied[key] = kept
    loader_cls.yaml_implicit_resolvers = copied
    loader_cls.add_implicit_resolver(
        "tag:yaml.org,2002:bool", _YAML12_BOOL, list("tTfF")
    )
    loader_cls.add_implicit_resolver(
        "tag:yaml.org,2002:int", _YAML12_INT, list("-+0123456789")
    )
    loader_cls.add_implicit_resolver(
        "tag:yaml.org,2002:float",
        _YAML12_FLOAT,
        list("-+0123456789."),
    )
    loader_cls.add_constructor("tag:yaml.org,2002:int", _construct_yaml12_int)


_install_yaml12_core(_UniqueKeySafeLoader)


@dataclass(frozen=True)
class ValidationFinding:
    """A validation problem (error or warning) discovered in a concept document."""

    severity: str  # "error" | "warning"
    message: str
    field: str | None = None
    # 1-based source line the finding pertains to, when known (e.g. a
    # footnote occurrence's line in the body); None for findings with no
    # single source line (e.g. a frontmatter-only or whole-document finding).
    line: int | None = None


@dataclass
class ConceptDocument:
    """A parsed OKF concept document."""

    frontmatter: dict[str, Any] = field(default_factory=dict)
    body: str = ""


def parse_concept_document(markdown: str) -> ConceptDocument:
    """Parse Markdown into frontmatter and body, rejecting duplicate YAML keys."""

    yaml_source, body = _split_frontmatter(markdown)
    if yaml_source is None:
        return ConceptDocument(frontmatter={}, body=body)

    frontmatter = _parse_frontmatter(yaml_source)
    return ConceptDocument(frontmatter=frontmatter, body=body)


def _split_frontmatter(markdown: str) -> tuple[str | None, str]:
    """Split *markdown* into its raw YAML frontmatter source and body.

    Returns ``(yaml_source, body)``. ``yaml_source`` is ``None`` when the
    document has no opening ``---`` delimiter line at all, in which case
    ``body`` is the entire document, unchanged. Otherwise ``yaml_source`` is
    the raw text between the opening and closing ``---`` delimiter lines
    (empty when the block itself is empty) and ``body`` is everything after
    the closing delimiter line.

    This is the single scan for the frontmatter delimiter block; both
    ``parse_concept_document`` and ``patching.py``'s frontmatter merge share
    it rather than each re-implementing the same line scan.
    """

    lines = markdown.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        return None, markdown

    closing_index = _find_frontmatter_close(lines)
    if closing_index is None:
        raise DocumentParseError("Unterminated YAML frontmatter")

    yaml_source = "".join(lines[1:closing_index])
    body = "".join(lines[closing_index + 1 :])
    return yaml_source, body


def serialize_concept_document(document: ConceptDocument) -> str:
    """Serialize a concept document to Markdown."""

    if not document.frontmatter:
        return document.body

    yaml_source = yaml.dump(
        document.frontmatter,
        Dumper=_Yaml12SafeDumper,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
    )
    return f"---\n{yaml_source}---\n{document.body}"


def validate_concept_document(
    document: ConceptDocument,
) -> tuple[ValidationFinding, ...]:
    """Return base OKF conformance findings for a parsed document."""

    concept_type = document.frontmatter.get("type")
    if concept_type is None:
        return (
            ValidationFinding(
                severity="error",
                message="Missing required frontmatter field: type",
                field="type",
            ),
        )
    if not isinstance(concept_type, str) or not concept_type.strip():
        return (
            ValidationFinding(
                severity="error",
                message="Frontmatter field 'type' must be a non-empty string",
                field="type",
            ),
        )
    return ()


def validate_concept_document_with_profile(
    document: ConceptDocument,
    profile: ProfileConfig,
    project_taxonomy: TaxonomyConfig | None = None,
    *,
    is_directory_meta: bool = False,
) -> tuple[ValidationFinding, ...]:
    """Validate a concept document against base OKF rules and a custom profile."""
    findings = list(validate_concept_document(document))
    concept_type = document.frontmatter.get("type")
    concept_type_str = (
        concept_type.strip()
        if isinstance(concept_type, str) and concept_type.strip()
        else None
    )

    if concept_type_str is not None:
        is_system_type = is_directory_meta and concept_type_str.startswith("_")
        if not is_system_type:
            findings.extend(
                _validate_taxonomy(concept_type_str, profile, project_taxonomy)
            )

    if not is_directory_meta:
        findings.extend(_validate_required_fields(document, profile, concept_type_str))
        findings.extend(
            _validate_no_undocumented_fields(document, profile, concept_type_str)
        )

    return tuple(findings)


def _validate_taxonomy(
    concept_type: str,
    profile: ProfileConfig,
    project_taxonomy: TaxonomyConfig | None,
) -> tuple[ValidationFinding, ...]:
    """Check a concept type against profile/project taxonomy allow- and known-type lists."""
    allowed_types: tuple[str, ...] = ()
    if profile.taxonomy.allowed_types:
        allowed_types = profile.taxonomy.allowed_types
    elif project_taxonomy is not None and project_taxonomy.allowed_types:
        allowed_types = project_taxonomy.allowed_types

    known_types: tuple[str, ...] = ()
    if profile.taxonomy.known_types:
        known_types = profile.taxonomy.known_types
    elif project_taxonomy is not None and project_taxonomy.known_types:
        known_types = project_taxonomy.known_types

    if allowed_types:
        if concept_type not in allowed_types:
            return (
                ValidationFinding(
                    severity="error",
                    message=f"Concept type '{concept_type}' is not allowed by this profile",
                    field="type",
                ),
            )
    elif known_types and concept_type not in known_types:
        return (
            ValidationFinding(
                severity="warning",
                message=f"Concept type '{concept_type}' is not recognized as a known type",
                field="type",
            ),
        )

    return ()


def _effective_type_fields(
    profile: ProfileConfig, concept_type: str | None
) -> TypeFieldsConfig | None:
    """Look up the profile's ``type_fields`` entry for ``concept_type``, if any."""
    if concept_type is None:
        return None
    return profile.type_fields.get(concept_type)


def _validate_required_fields(
    document: ConceptDocument,
    profile: ProfileConfig,
    concept_type: str | None = None,
) -> tuple[ValidationFinding, ...]:
    """Check that required frontmatter fields (except 'type') are present and
    non-empty when the value is a string.

    The effective required-field set is the additive union of the profile's
    own ``required_frontmatter`` and, when ``concept_type`` has a matching
    ``type_fields`` entry, that type's ``required_frontmatter`` — a
    type-scoped entry adds requirements, it never drops the profile-wide
    baseline for that type.
    """
    findings: list[ValidationFinding] = []
    type_fields = _effective_type_fields(profile, concept_type)
    required_fields = profile.required_frontmatter
    if type_fields is not None:
        required_fields = tuple(
            dict.fromkeys(required_fields + type_fields.required_frontmatter)
        )
    for field_name in required_fields:
        if field_name == "type":
            continue
        if (
            field_name not in document.frontmatter
            or document.frontmatter[field_name] is None
        ):
            findings.append(
                ValidationFinding(
                    severity="error",
                    message=f"Missing required frontmatter field: {field_name}",
                    field=field_name,
                )
            )
        elif (
            isinstance(document.frontmatter[field_name], str)
            and not document.frontmatter[field_name].strip()
        ):
            findings.append(
                ValidationFinding(
                    severity="error",
                    message=f"Required frontmatter field '{field_name}' must be a non-empty string",
                    field=field_name,
                )
            )
    return tuple(findings)


def _validate_no_undocumented_fields(
    document: ConceptDocument,
    profile: ProfileConfig,
    concept_type: str | None = None,
) -> tuple[ValidationFinding, ...]:
    """Warn about frontmatter fields not in the standard set, the profile's
    required/optional field lists, or (additively) the concept type's
    ``type_fields`` required/optional lists."""
    standard_fields = {
        "type",
        "title",
        "description",
        "resource",
        "tags",
        "timestamp",
        "status",
        "generated",
        "verified",
        "stale_after",
        "sources",
        "usage_window",
        "superseded_by",
    }
    defined_fields = standard_fields.union(profile.required_frontmatter).union(
        profile.optional_frontmatter
    )
    type_fields = _effective_type_fields(profile, concept_type)
    if type_fields is not None:
        defined_fields = defined_fields.union(type_fields.required_frontmatter).union(
            type_fields.optional_frontmatter
        )
    findings: list[ValidationFinding] = []
    for field_name in document.frontmatter:
        if field_name.startswith("x-"):
            continue
        if field_name not in defined_fields:
            findings.append(
                ValidationFinding(
                    severity="warning",
                    message=f"Unknown frontmatter field: {field_name}",
                    field=field_name,
                )
            )
    return tuple(findings)


def _find_frontmatter_close(lines: list[str]) -> int | None:
    for index, line in enumerate(lines[1:], start=1):
        if line.rstrip("\r\n") == "---":
            return index
    return None


def _parse_frontmatter(yaml_source: str) -> dict[str, Any]:
    try:
        loaded = yaml.load(yaml_source, Loader=_UniqueKeySafeLoader)
    except yaml.YAMLError as exc:
        raise DocumentParseError(f"Invalid YAML frontmatter: {exc}") from exc

    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise DocumentParseError("YAML frontmatter must be a mapping")

    non_string_keys = [key for key in loaded if not isinstance(key, str)]
    if non_string_keys:
        raise DocumentParseError("YAML frontmatter keys must be strings")

    return loaded
