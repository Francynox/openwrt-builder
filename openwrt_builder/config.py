from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, TypeVar
from urllib.parse import urlparse

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    model_validator,
)

from openwrt_builder.internal import DEFAULT_MIRROR, EXTRA_PACKAGE_SUFFIXES, BuildSpec

SAFE_NAME_REGEX = r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$"
VERSION_REGEX = r"^(latest|snapshot|\d+\.\d+\.\d+(-rc\d+)?)$"
OCTAL_MODE_REGEX = r"^[0-7]{3,4}$"

_SAFE_NAME_RE = re.compile(SAFE_NAME_REGEX)
_T = TypeVar("_T")


def load_yaml(config_path: str | Path) -> dict[str, Any]:
    try:
        with open(config_path) as f:
            config = yaml.safe_load(f)
        if not isinstance(config, dict):
            raise ValueError("Config file must contain a YAML mapping")
        return config
    except (FileNotFoundError, yaml.YAMLError) as e:
        raise ValueError(f"Failed to load config {config_path}: {e}") from e


def validate_safe_name(value: str, field_name: str) -> str:
    """Validate that an identifier or URL path component is safe (no traversal, no whitespace)."""
    if not _SAFE_NAME_RE.match(value):
        raise ValueError(
            f"Invalid '{field_name}': '{value}' — must start with alphanumeric and contain only "
            "alphanumeric characters, hyphens, dots, or underscores"
        )
    return value


def validate_path_safety(path: str | Path, workspace_root: Path, description: str) -> None:
    path_str = str(path)
    if ".." in Path(path_str).parts:
        raise ValueError(f"{description} path contains directory traversal: {path_str}")
    resolved = (workspace_root / path_str).resolve()
    try:
        resolved.relative_to(workspace_root.resolve())
    except ValueError as e:
        raise ValueError(f"{description} path escapes workspace root: {path_str}") from e


def extract_url_filename(url: str) -> str:
    """Extract and validate a package filename from an HTTPS URL."""
    parsed = urlparse(url)
    if parsed.path.endswith("/") or not (filename := PurePosixPath(parsed.path).name):
        raise ValueError(f"Extra package URL does not specify a filename: {url}")
    if not filename.endswith(EXTRA_PACKAGE_SUFFIXES):
        raise ValueError(f"Extra package URL must point to a {', '.join(EXTRA_PACKAGE_SUFFIXES)} file: {url}")
    return filename


def resolve_local_extra_packages(item: str, workspace_root: Path) -> list[Path]:
    """Validate and expand a local extra package path or glob within the workspace."""
    validate_path_safety(item, workspace_root, f"Extra package '{item}'")
    resolved = workspace_root / Path(item)
    matches = sorted(f for f in resolved.parent.glob(resolved.name) if f.is_file())
    if not matches:
        raise ValueError(f"No files matched extra package path: {item}")
    for match in matches:
        validate_path_safety(match, workspace_root, f"Extra package match '{match}'")
    return matches


# -- Reusable Pydantic field validators & semantic types -----------------------


def _none_to_empty_list(value: Any) -> Any:
    return [] if value is None else value


def _ensure_mode_str(value: Any) -> Any:
    if not isinstance(value, str):
        raise ValueError(
            f"'mode' must be a quoted octal string (e.g., '0755'), got {type(value).__name__}. "
            "Wrap the permission mode in quotes in your YAML."
        )
    return value


def _validate_relative_path(path: str, label: str, relative_to: str) -> str:
    normalized = path.replace("\\", "/")
    if not normalized:
        raise ValueError(f"{label} must not be empty")
    posix_path = PurePosixPath(normalized)
    if posix_path.is_absolute():
        raise ValueError(f"{label} must be relative to {relative_to}: {path}")
    if ".." in posix_path.parts:
        raise ValueError(f"{label} contains directory traversal: {path}")
    return normalized


def _validate_rootfs_path(path: str) -> str:
    return _validate_relative_path(path, "Permission path", "the firmware rootfs")


def _normalize_layer_path(path: str) -> str:
    return _validate_relative_path(path, "Layer path", "the workspace root")


def validate_mirror_url(url: str) -> str:
    """Validate and normalize an OpenWrt HTTPS mirror base URL."""
    stripped = url.strip()
    if not stripped:
        raise ValueError("Mirror URL must not be empty")
    if any(ch.isspace() for ch in stripped):
        raise ValueError(f"Mirror URL must not contain whitespace: {url}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        raise ValueError(f"Mirror URL must not contain control characters: {url}")
    parsed = urlparse(stripped)
    if parsed.scheme == "http":
        raise ValueError(f"Insecure HTTP URL not allowed for mirror: {url}. Use HTTPS.")
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"Mirror URL must be a valid HTTPS URL (e.g. '{DEFAULT_MIRROR}'): {url}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Mirror URL must not contain embedded credentials")
    if parsed.params or parsed.query or parsed.fragment:
        raise ValueError(f"Mirror URL must not contain query parameters or fragments: {url}")
    try:
        port = parsed.port
    except ValueError as e:
        raise ValueError(f"Mirror URL has an invalid port: {url}") from e
    if port == 0:
        raise ValueError(f"Mirror URL has an invalid port: {url}")
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    netloc = f"{host}:{port}" if port is not None and port != 443 else host
    normalized_path = parsed.path.rstrip("/")
    return f"https://{netloc}{normalized_path}"


def _validate_extra_package(item: str) -> str:
    if not item:
        raise ValueError("Extra package entry must not be empty")
    if item.startswith("http://"):
        raise ValueError(f"Insecure HTTP URL not allowed for extra package: {item}. Use HTTPS.")
    if item.startswith("https://"):
        extract_url_filename(item)
        return item
    return item.replace("\\", "/")


def _coerce_empty_profiles(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ({} if v is None else v) for k, v in value.items()}
    return value


SafeName = Annotated[StrictStr, Field(pattern=SAFE_NAME_REGEX)]
VersionStr = Annotated[
    StrictStr,
    BeforeValidator(lambda v: "latest" if v is None else v),
    Field(pattern=VERSION_REGEX),
]
OctalMode = Annotated[StrictStr, BeforeValidator(_ensure_mode_str), Field(pattern=OCTAL_MODE_REGEX)]
RootfsPath = Annotated[StrictStr, AfterValidator(_validate_rootfs_path)]
LayerPath = Annotated[StrictStr, AfterValidator(_normalize_layer_path)]
ExtraPackage = Annotated[StrictStr, AfterValidator(_validate_extra_package)]
MIRROR_URL_SCHEMA_PATTERN = r"^https://[^\s/?#;]+(?:/[^\s?#;]*)?$"
MirrorUrl = Annotated[
    StrictStr,
    AfterValidator(validate_mirror_url),
    Field(json_schema_extra={"format": "uri", "pattern": MIRROR_URL_SCHEMA_PATTERN}),
]
YamlList = Annotated[list[_T], BeforeValidator(_none_to_empty_list)]


# -- Schema models -------------------------------------------------------------


class PermissionRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: RootfsPath = Field(description="Path relative to the merged firmware rootfs (e.g. 'etc/init.d/app').")
    mode: OctalMode = Field(description="Quoted 3- or 4-digit octal permission mode (e.g. '0755' or '600').")


class PartitionSize(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kernel: Annotated[StrictInt, Field(gt=0, description="Kernel partition size in MB.")]
    root: Annotated[StrictInt, Field(gt=0, description="Root filesystem partition size in MB.")]


class ProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    layers: YamlList[LayerPath] = Field(default_factory=list, description="Profile-specific overlay layer directories.")
    permissions: YamlList[PermissionRule] = Field(
        default_factory=list, description="Profile-specific permission overrides."
    )


class BuildConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", title="OpenWrt Builder Configuration")

    name: SafeName = Field(description="Config name used for output directory naming (defaults to YAML filename).")
    target: SafeName = Field(description="OpenWrt target platform (e.g. 'x86', 'mediatek', 'ath79').")
    arch: SafeName = Field(description="Target architecture/subtarget (e.g. '64', 'filogic', 'mt7621').")
    image_profile: SafeName = Field(description="OpenWrt ImageBuilder device profile (e.g. 'generic').")
    version: VersionStr = Field(default="latest", description="OpenWrt release ('25.12.5'), 'latest', or 'snapshot'.")
    mirror: MirrorUrl | None = Field(
        default=None,
        description=f"Optional OpenWrt HTTPS mirror base URL (defaults to '{DEFAULT_MIRROR}').",
    )
    image_tag: SafeName | None = Field(default=None, description="Optional EXTRA_IMAGE_NAME tag for output filenames.")
    packages: YamlList[StrictStr] = Field(default_factory=list, description="Packages to include or exclude ('-pkg').")
    extra_packages: YamlList[ExtraPackage] = Field(
        default_factory=list, description="Local paths/globs or HTTPS URLs to .apk/.ipk packages."
    )
    layers: YamlList[LayerPath] = Field(default_factory=list, description="Global overlay layer directories.")
    permissions: YamlList[PermissionRule] = Field(default_factory=list, description="Global permission overrides.")
    qemu: StrictBool = Field(default=False, description="Convert generated .img.gz disk images to QEMU qcow2.")
    mod_partsize: StrictBool = Field(
        default=False, description="Enable custom partition sizing (needs partition_size)."
    )
    partition_size: PartitionSize | None = Field(default=None, description="Custom kernel and rootfs sizes in MB.")
    profiles: Annotated[dict[SafeName, ProfileConfig], BeforeValidator(_coerce_empty_profiles), Field(min_length=1)] = (
        Field(description="Mapping of build profile names to their layer and permission overrides.")
    )

    @model_validator(mode="after")
    def _validate_partition_size_consistency(self) -> BuildConfig:
        if self.mod_partsize and self.partition_size is None:
            raise ValueError("'mod_partsize' is true but 'partition_size' is missing")
        return self

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        workspace_root: str | Path,
        default_name: str = "config",
        check_exists: bool = False,
    ) -> BuildConfig:
        payload = dict(data)
        if payload.get("name") is None:
            payload["name"] = default_name
        instance = cls.model_validate(payload)
        instance.validate_workspace_paths(Path(workspace_root).resolve(), check_exists=check_exists)
        return instance

    @classmethod
    def from_file(
        cls,
        config_path: str | Path,
        workspace_root: str | Path,
        *,
        check_exists: bool = False,
    ) -> BuildConfig:
        resolved_config = Path(config_path).resolve()
        return cls.from_dict(
            load_yaml(resolved_config),
            workspace_root=workspace_root,
            default_name=resolved_config.stem,
            check_exists=check_exists,
        )

    @property
    def effective_partition_size(self) -> PartitionSize | None:
        return self.partition_size if self.mod_partsize else None

    def get_combined_layers(self, profile_name: str) -> list[str]:
        profile = self.profiles.get(profile_name)
        return self.layers + (profile.layers if profile else [])

    def get_combined_permissions(self, profile_name: str) -> list[PermissionRule]:
        profile = self.profiles.get(profile_name)
        return self.permissions + (profile.permissions if profile else [])

    def validate_workspace_paths(self, workspace_root: Path, *, check_exists: bool = False) -> None:
        all_layers = [("Global layer", layer) for layer in self.layers] + [
            (f"Profile '{pname}' layer", layer) for pname, profile in self.profiles.items() for layer in profile.layers
        ]
        for label, layer in all_layers:
            validate_path_safety(layer, workspace_root, label)
            if check_exists:
                layer_path = workspace_root / layer
                if not layer_path.exists():
                    raise ValueError(f"{label} '{layer}' does not exist: {layer_path}")
                if not layer_path.is_dir():
                    raise ValueError(f"{label} '{layer}' must be a directory: {layer_path}")

        for item in self.extra_packages:
            if item.startswith("https://"):
                continue
            if check_exists:
                resolve_local_extra_packages(item, workspace_root)
            else:
                validate_path_safety(item, workspace_root, f"Extra package '{item}'")

        if check_exists:
            self._validate_permission_targets(workspace_root)

    def _validate_permission_targets(self, workspace_root: Path) -> None:
        for pname in self.profiles:
            combined_layers = self.get_combined_layers(pname)
            for rule in self.get_combined_permissions(pname):
                for layer in reversed(combined_layers):
                    candidate = workspace_root / layer / rule.path
                    if candidate.is_symlink():
                        raise ValueError(
                            f"Profile '{pname}' permission target '{rule.path}' is a symlink in layer '{layer}'"
                        )
                    if candidate.exists():
                        break
                else:
                    raise ValueError(f"Profile '{pname}' permission target not found in any layer: '{rule.path}'")

    @classmethod
    def export_json_schema(cls) -> dict[str, Any]:
        """Generate a JSON Schema tailored for YAML config editing (yaml-language-server)."""
        schema = cls.model_json_schema()
        if "required" in schema and "name" in schema["required"]:
            schema["required"] = [field for field in schema["required"] if field != "name"]

        profiles_prop = schema.get("properties", {}).get("profiles", {})
        if "patternProperties" in profiles_prop:
            profiles_prop["patternProperties"] = {
                k: {"anyOf": [v, {"type": "null"}]} for k, v in profiles_prop["patternProperties"].items()
            }
        return schema

    def to_job_spec(
        self,
        profile_name: str,
        tarball_name: str,
        firmware_dir: str,
        *,
        extra_packages_dir: str | None = None,
        mirror: str | None = None,
        pkg_cache_dir: str | None = None,
    ) -> BuildSpec:
        if profile_name not in self.profiles:
            raise ValueError(f"Profile '{profile_name}' not found in config")
        return BuildSpec(
            target=self.target,
            profile=profile_name,
            image_profile=self.image_profile,
            image_tag=self.image_tag,
            tarball_name=tarball_name,
            firmware_dir=firmware_dir,
            extra_packages_dir=extra_packages_dir,
            mirror=mirror if mirror is not None else self.mirror,
            pkg_cache_dir=pkg_cache_dir,
            packages=list(self.packages),
            layers=self.get_combined_layers(profile_name),
            permissions=[rule.model_dump() for rule in self.get_combined_permissions(profile_name)],
            qemu=self.qemu,
            partition_size=(
                self.effective_partition_size.model_dump() if self.effective_partition_size is not None else None
            ),
        )
