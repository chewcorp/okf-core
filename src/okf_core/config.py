"""Project configuration loading for OKF repositories."""

from __future__ import annotations

try:
    import tomllib
except ImportError:
    import tomli as tomllib  # type: ignore[no-redef]
import re
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from okf_core.versions import OkfVersionError, validate_supported_okf_version

CONFIG_FILENAME = "okf-core.toml"


class ConfigError(Exception):
    """Raised when OKF configuration cannot be loaded or validated."""


class TaxonomyConfig(BaseModel):
    """Taxonomy hints for OKF concept documents."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    known_types: tuple[str, ...] = ()
    allowed_types: tuple[str, ...] = ()


class TypeFieldsConfig(BaseModel):
    """Per-concept-type required/optional frontmatter fields for a profile.

    Applied additively on top of the profile's own ``required_frontmatter``
    and ``optional_frontmatter``: a type-scoped entry adds constraints or
    exemptions for that concept ``type``, it never drops the profile-wide
    baseline for that type.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    required_frontmatter: tuple[str, ...] = ()
    optional_frontmatter: tuple[str, ...] = ()


class ProfileConfig(BaseModel):
    """Optional local validation profile settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    required_frontmatter: tuple[str, ...] = ()
    optional_frontmatter: tuple[str, ...] = ()
    taxonomy: TaxonomyConfig = Field(default_factory=TaxonomyConfig)
    type_fields: dict[str, TypeFieldsConfig] = Field(default_factory=dict)


class ProjectDefaults(BaseModel):
    """Project-wide defaults inherited by bundle configs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    bundle_root: Path = Path(".")
    include: tuple[str, ...] = ("**/*.md",)
    exclude: tuple[str, ...] = ()
    reserved_filenames: tuple[str, ...] = ("index.md", "log.md")
    concept_path_strategy: str = "relative-path"
    listing_fields: tuple[str, ...] = ()
    directory_metadata_file: str = "_directory.yml"
    okf_version: str | None = None

    @field_validator("okf_version")
    @classmethod
    def _validate_okf_version(cls, v: str | None) -> str | None:
        return _validate_optional_okf_version(v)

    @field_validator("directory_metadata_file")
    @classmethod
    def _validate_metadata_file(cls, v: str) -> str:
        res = _validate_metadata_filename(v)
        assert res is not None
        return res


_FULL_COMMIT_SHA = re.compile(r"^[0-9a-fA-F]{40}$")
_REF_FORBIDDEN = frozenset(" ~^:?*[\\")


class BundleSource(BaseModel):
    """Upstream a bundle is pulled from.

    ``url`` is the git URL. ``ref`` is a branch name, a tag name, or a full
    40-character commit SHA. Omit ``ref`` to mean the upstream's default
    branch; that branch is not resolved here. ``subpath`` is an optional
    relative path inside the upstream repository. An empty or whitespace-only
    ``ref``, ``url``, or ``subpath`` is rejected, as is a scheme URL with no
    host (``file://`` must name a path instead). Loading this model does not
    fetch or pin.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    ref: str | None = None
    subpath: str | None = None

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        return _validate_source_url(value)

    @field_validator("ref")
    @classmethod
    def _validate_ref(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_source_ref(value)

    @field_validator("subpath")
    @classmethod
    def _validate_subpath(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_source_subpath(value)


class BundleConfig(BaseModel):
    """Resolved configuration for one OKF bundle.

    ``source`` is the optional ``[bundles.<name>.source]`` table. It is
    bundle-level only and is never inherited from project defaults.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    bundle_root: Path
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    reserved_filenames: tuple[str, ...]
    concept_path_strategy: str
    listing_fields: tuple[str, ...] = ()
    okf_version: str | None = None
    profile: str | None = None
    directory_metadata_file: str = "_directory.yml"
    okf_cache_dir: Path | None = None
    stable_id_field: str | None = None
    enable_id_history: bool = Field(default=False, strict=True)
    plugins: tuple[str, ...] = ()
    source: BundleSource | None = None
    # Resolved project context only. Not a setting in _BundleInput.
    other_source_roots: tuple[Path, ...] = Field(default=(), exclude=True, repr=False)

    @property
    def sourced_roots(self) -> tuple[Path, ...]:
        """Roots protected even before their first pull, including nested bundles."""
        return ((self.bundle_root,) if self.source else ()) + self.other_source_roots

    @field_validator("stable_id_field")
    @classmethod
    def _validate_stable_id_field(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        if not stripped:
            raise ValueError("stable_id_field must not be empty or whitespace")
        return stripped

    @field_validator("bundle_root", mode="after")
    @classmethod
    def _normalize_paths(cls, v: Path) -> Path:
        return v.expanduser().resolve(strict=False)

    @field_validator("okf_version")
    @classmethod
    def _validate_okf_version(cls, v: str | None) -> str | None:
        return _validate_optional_okf_version(v)

    @field_validator("directory_metadata_file")
    @classmethod
    def _validate_metadata_file(cls, v: str) -> str:
        res = _validate_metadata_filename(v)
        assert res is not None
        return res

    @field_validator("okf_cache_dir", mode="after")
    @classmethod
    def _normalize_optional_path(cls, v: Path | None) -> Path | None:
        if v is None:
            return None
        return v.expanduser().resolve(strict=False)


class OkfConfig(BaseModel):
    """Resolved OKF project configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    project_root: Path
    config_path: Path | None = None
    defaults: ProjectDefaults
    taxonomy: TaxonomyConfig = Field(default_factory=TaxonomyConfig)
    profiles: dict[str, ProfileConfig] = Field(default_factory=dict)
    bundles: dict[str, BundleConfig]

    @model_validator(mode="after")
    def _validate_profile_references(self) -> OkfConfig:
        for name, bundle in self.bundles.items():
            if bundle.profile is not None and bundle.profile not in self.profiles:
                raise ValueError(
                    f"bundle '{name}' references profile '{bundle.profile}' which does not exist"
                )
        return self


class ConfigOverrides(BaseModel):
    """Explicit Python API overrides applied after file and bundle settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    bundle_root: Path | None = None
    include: tuple[str, ...] | None = None
    exclude: tuple[str, ...] | None = None
    reserved_filenames: tuple[str, ...] | None = None
    concept_path_strategy: str | None = None
    listing_fields: tuple[str, ...] | None = None
    directory_metadata_file: str | None = None
    okf_version: str | None = None
    okf_cache_dir: Path | None = None
    stable_id_field: str | None = None

    @field_validator("okf_version")
    @classmethod
    def _validate_okf_version(cls, v: str | None) -> str | None:
        return _validate_optional_okf_version(v)

    @field_validator("directory_metadata_file")
    @classmethod
    def _validate_metadata_file(cls, v: str | None) -> str | None:
        return _validate_metadata_filename(v)


class _BundleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    bundle_root: Path | None = None
    include: tuple[str, ...] | None = None
    exclude: tuple[str, ...] | None = None
    reserved_filenames: tuple[str, ...] | None = None
    concept_path_strategy: str | None = None
    listing_fields: tuple[str, ...] | None = None
    okf_version: str | None = None
    profile: str | None = None
    directory_metadata_file: str | None = None
    okf_cache_dir: Path | None = None
    stable_id_field: str | None = None
    enable_id_history: bool = Field(default=False, strict=True)
    plugins: tuple[str, ...] = ()
    source: BundleSource | None = None

    @field_validator("okf_version")
    @classmethod
    def _validate_okf_version(cls, v: str | None) -> str | None:
        return _validate_optional_okf_version(v)

    @field_validator("directory_metadata_file")
    @classmethod
    def _validate_metadata_file(cls, v: str | None) -> str | None:
        return _validate_metadata_filename(v)


class _ConfigFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    defaults: ProjectDefaults = Field(default_factory=ProjectDefaults)
    taxonomy: TaxonomyConfig = Field(default_factory=TaxonomyConfig)
    profiles: dict[str, ProfileConfig] = Field(default_factory=dict)
    bundles: dict[str, _BundleInput] = Field(default_factory=dict)


def discover_config(start_path: str | Path | None = None) -> Path | None:
    """Search upward from ``start_path`` for ``okf-core.toml``."""

    current = _resolve_search_root(start_path)

    for directory in (current, *current.parents):
        candidate = directory / CONFIG_FILENAME
        if candidate.is_file():
            return candidate
    return None


def load_config(
    config_path: str | Path | None = None,
    project_root: str | Path | None = None,
    overrides: ConfigOverrides | dict[str, Any] | None = None,
) -> OkfConfig:
    """Load and resolve OKF project configuration.

    A ``[bundles.<name>.source]`` table is validated and stored on that
    bundle. Unknown source keys and invalid source values raise
    ``ConfigError``. Loading does not fetch the upstream or pin a commit.
    """

    explicit_config_path = Path(config_path) if config_path is not None else None
    resolved_config_path = _resolve_config_path(explicit_config_path, project_root)
    resolved_project_root = _resolve_project_root(project_root, resolved_config_path)

    file_config = _read_config_file(resolved_config_path)
    resolved_overrides = _coerce_overrides(overrides)
    defaults = _apply_overrides(file_config.defaults, resolved_overrides)
    defaults = _normalize_defaults(defaults, resolved_project_root)

    bundles = _resolve_bundles(
        raw_bundles=file_config.bundles,
        defaults=defaults,
        overrides=resolved_overrides,
        project_root=resolved_project_root,
    )

    try:
        return OkfConfig(
            project_root=resolved_project_root,
            config_path=resolved_config_path,
            defaults=defaults,
            taxonomy=file_config.taxonomy,
            profiles=file_config.profiles,
            bundles=bundles,
        )
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(exc)) from exc


def _resolve_config_path(
    config_path: Path | None,
    project_root: str | Path | None,
) -> Path | None:
    if config_path is not None:
        resolved = config_path.expanduser().resolve(strict=False)
        if not resolved.is_file():
            raise ConfigError(f"Config file does not exist: {resolved}")
        return resolved

    return discover_config(project_root)


def _resolve_project_root(
    project_root: str | Path | None,
    config_path: Path | None,
) -> Path:
    if config_path is not None:
        return config_path.parent.resolve(strict=False)
    if project_root is not None:
        return _resolve_search_root(project_root)
    return Path.cwd().resolve(strict=False)


def _read_config_file(config_path: Path | None) -> _ConfigFile:
    if config_path is None:
        return _ConfigFile()

    try:
        with config_path.open("rb") as handle:
            raw_config = tomllib.load(handle)
    except OSError as exc:
        raise ConfigError(f"Could not read config file {config_path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {config_path}: {exc}") from exc

    try:
        return _ConfigFile.model_validate(raw_config)
    except ValidationError as exc:
        raise ConfigError(
            f"Invalid OKF configuration in {config_path}: "
            f"{_format_validation_details(exc)}"
        ) from exc


def _coerce_overrides(
    overrides: ConfigOverrides | dict[str, Any] | None,
) -> ConfigOverrides:
    if overrides is None:
        return ConfigOverrides()
    if isinstance(overrides, ConfigOverrides):
        return overrides
    try:
        return ConfigOverrides.model_validate(overrides)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(exc)) from exc


def _apply_overrides(
    defaults: ProjectDefaults,
    overrides: ConfigOverrides,
) -> ProjectDefaults:
    defaults_fields = type(defaults).model_fields
    update = {
        name: value
        for name, value in overrides.model_dump().items()
        if value is not None and name in defaults_fields
    }
    if not update:
        return defaults
    try:
        return defaults.model_copy(update=update)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(exc)) from exc


def _normalize_defaults(
    defaults: ProjectDefaults,
    project_root: Path,
) -> ProjectDefaults:
    update = {
        "bundle_root": _normalize_path(defaults.bundle_root, project_root),
    }
    return defaults.model_copy(update=update)


def _resolve_bundles(
    raw_bundles: dict[str, _BundleInput],
    defaults: ProjectDefaults,
    overrides: ConfigOverrides,
    project_root: Path,
) -> dict[str, BundleConfig]:
    if not raw_bundles:
        resolved_bundle_root = defaults.bundle_root
        okf_cache_dir = overrides.okf_cache_dir
        return {
            "default": BundleConfig(
                name="default",
                bundle_root=resolved_bundle_root,
                include=defaults.include,
                exclude=defaults.exclude,
                reserved_filenames=defaults.reserved_filenames,
                concept_path_strategy=defaults.concept_path_strategy,
                listing_fields=defaults.listing_fields,
                okf_version=defaults.okf_version,
                directory_metadata_file=defaults.directory_metadata_file,
                okf_cache_dir=(
                    _normalize_path(okf_cache_dir, resolved_bundle_root)
                    if okf_cache_dir is not None
                    else None
                ),
                stable_id_field=overrides.stable_id_field,
                source=None,
            )
        }

    bundles = {
        name: _resolve_bundle(name, bundle, defaults, overrides, project_root)
        for name, bundle in raw_bundles.items()
    }

    sources = {name: b.bundle_root for name, b in bundles.items() if b.source}
    for name, bundle in bundles.items():
        others = tuple(root for key, root in sources.items() if key != name)
        if others:
            bundles[name] = bundle.model_copy(update={"other_source_roots": others})
    return bundles


def _resolve_bundle(
    name: str,
    raw_bundle: _BundleInput,
    defaults: ProjectDefaults,
    overrides: ConfigOverrides,
    project_root: Path,
) -> BundleConfig:
    bundle_root = _select_config_value(
        overrides.bundle_root,
        raw_bundle.bundle_root,
        defaults.bundle_root,
    )
    include = _select_config_value(
        overrides.include,
        raw_bundle.include,
        defaults.include,
    )
    exclude = (
        overrides.exclude
        if overrides.exclude is not None
        else raw_bundle.exclude if raw_bundle.exclude is not None else defaults.exclude
    )
    reserved_filenames = _select_config_value(
        overrides.reserved_filenames,
        raw_bundle.reserved_filenames,
        defaults.reserved_filenames,
    )
    concept_path_strategy = _select_config_value(
        overrides.concept_path_strategy,
        raw_bundle.concept_path_strategy,
        defaults.concept_path_strategy,
    )
    listing_fields = _select_config_value(
        overrides.listing_fields,
        raw_bundle.listing_fields,
        defaults.listing_fields,
    )
    okf_version = _select_config_value(
        overrides.okf_version,
        raw_bundle.okf_version,
        defaults.okf_version,
    )
    directory_metadata_file = _select_config_value(
        overrides.directory_metadata_file,
        raw_bundle.directory_metadata_file,
        defaults.directory_metadata_file,
    )
    okf_cache_dir = _select_config_value(
        overrides.okf_cache_dir,
        raw_bundle.okf_cache_dir,
        None,
    )
    stable_id_field = _select_config_value(
        overrides.stable_id_field,
        raw_bundle.stable_id_field,
        None,
    )

    resolved_bundle_root = _normalize_path(bundle_root, project_root)

    return BundleConfig(
        name=name,
        bundle_root=resolved_bundle_root,
        include=include,
        exclude=exclude,
        reserved_filenames=reserved_filenames,
        concept_path_strategy=concept_path_strategy,
        listing_fields=listing_fields,
        okf_version=okf_version,
        profile=raw_bundle.profile,
        directory_metadata_file=directory_metadata_file,
        okf_cache_dir=(
            _normalize_path(okf_cache_dir, resolved_bundle_root)
            if okf_cache_dir is not None
            else None
        ),
        stable_id_field=stable_id_field,
        enable_id_history=raw_bundle.enable_id_history,
        plugins=raw_bundle.plugins,
        source=raw_bundle.source,
    )


def _select_config_value(
    override_value: Any | None,
    file_value: Any | None,
    default_value: Any,
) -> Any:
    if override_value is not None:
        return override_value
    if file_value is not None:
        return file_value
    return default_value


def _normalize_path(path: Path, project_root: Path) -> Path:
    expanded = Path(path).expanduser()
    if expanded.is_absolute():
        return expanded.resolve(strict=False)
    return (project_root / expanded).resolve(strict=False)


def _validate_optional_okf_version(version: str | None) -> str | None:
    if version is None:
        return None
    try:
        return validate_supported_okf_version(version)
    except OkfVersionError as exc:
        raise ValueError(str(exc)) from exc


def _validate_source_url(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("url must not be empty or whitespace")
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in stripped):
        raise ValueError(
            "url must be a git URL without whitespace or control characters"
        )
    _reject_malformed_git_url(stripped)
    return stripped


def _reject_malformed_git_url(value: str) -> None:
    if "://" in value:
        _reject_malformed_scheme_url(value)
        return
    _reject_malformed_scp_url(value)


def _reject_malformed_scheme_url(value: str) -> None:
    parts = urlsplit(value)
    if parts.scheme.lower() == "file":
        if parts.path in {"", "/"}:
            raise ValueError("url must be a file URL with a path")
        return
    if not parts.hostname:
        raise ValueError("url must include a host")


def _reject_malformed_scp_url(value: str) -> None:
    # Git treats a colon after a slash as a local path, not scp syntax.
    # A bracketed host puts "[" before that colon; a "[" later is path text.
    if _is_local_git_path(value):
        return
    colon = value.find(":")
    if "[" in value[:colon]:
        user, host, path = _split_bracket_scp(value)
    else:
        user, host = _split_scp_user(value[:colon])
        path = value[colon + 1 :]
    if _scp_parts_are_invalid(user, host, path):
        raise ValueError("url must be an scp-style git location with a host and a path")


def _is_local_git_path(value: str) -> bool:
    if _has_drive_prefix(value):
        return True
    slash = value.find("/")
    colon = value.find(":")
    return colon < 0 or (slash >= 0 and slash < colon)


def _split_scp_user(authority: str) -> tuple[str | None, str]:
    if "@" not in authority:
        return None, authority
    user, _, host = authority.partition("@")
    return user, host


def _split_bracket_scp(value: str) -> tuple[str | None, str, str]:
    open_bracket = value.find("[")
    close_bracket = value.find("]", open_bracket + 1)
    if close_bracket < 0:
        return None, "", ""
    host = value[open_bracket + 1 : close_bracket]
    rest = value[close_bracket + 1 :]
    path = rest[1:] if rest.startswith(":") else ""
    return _user_before_bracket(value[:open_bracket]), host, path


def _user_before_bracket(prefix: str) -> str | None:
    if not prefix:
        return None
    if prefix.endswith("@"):
        return prefix[:-1]
    return ""


def _scp_parts_are_invalid(user: str | None, host: str, path: str) -> bool:
    if user is not None and (not user or "/" in user):
        return True
    return not host or "/" in host or not path


def _validate_source_ref(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("ref must not be empty or whitespace")
    if _FULL_COMMIT_SHA.fullmatch(stripped) or _is_branch_or_tag_name(stripped):
        return stripped
    raise ValueError(
        "ref must be a branch name, a tag name, or a full 40-character commit SHA"
    )


def _is_branch_or_tag_name(name: str) -> bool:
    if _ref_has_forbidden_form(name):
        return False
    return all(_is_ref_component(part) for part in name.split("/"))


def _ref_has_forbidden_form(name: str) -> bool:
    if name.startswith(("-", "/")) or name in {"@", "."} or name.endswith(("/", ".")):
        return True
    if "//" in name or ".." in name or "@{" in name:
        return True
    return any(_is_forbidden_ref_char(char) for char in name)


def _is_forbidden_ref_char(char: str) -> bool:
    return ord(char) < 32 or ord(char) == 127 or char in _REF_FORBIDDEN


def _is_ref_component(part: str) -> bool:
    return bool(part) and not part.startswith(".") and not part.endswith(".lock")


def _validate_source_subpath(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("subpath must not be empty or whitespace")
    if _subpath_is_unsafe(stripped):
        raise ValueError(
            "subpath must be a relative path inside the upstream repository"
        )
    return stripped


def _subpath_is_unsafe(value: str) -> bool:
    if "\\" in value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return True
    if _has_drive_prefix(value):
        return True
    path = PurePosixPath(value)
    # A lone "." collapses to no parts; that is the repository root, which is
    # expressed by omitting subpath.
    return path.is_absolute() or not path.parts or ".." in path.parts


def _has_drive_prefix(value: str) -> bool:
    head = value.split("/", 1)[0]
    return len(head) >= 2 and head[0].isalpha() and head[1] == ":"


def _validate_metadata_filename(v: str | None) -> str | None:
    if v is not None:
        p = Path(v)
        if p.name != v or p.is_absolute():
            raise ValueError(
                f"directory_metadata_file {v!r} must be a simple filename, not a path"
            )
    return v


def _resolve_search_root(start_path: str | Path | None) -> Path:
    start = Path.cwd() if start_path is None else Path(start_path).expanduser()
    current = start if not start.exists() or start.is_dir() else start.parent
    return current.resolve(strict=False)


def _format_validation_error(exc: ValidationError) -> str:
    return "Invalid OKF configuration: " + _format_validation_details(exc)


def _format_validation_details(exc: ValidationError) -> str:
    errors = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"]) or "config"
        errors.append(f"{location}: {error['msg']}")
    return "; ".join(errors)
