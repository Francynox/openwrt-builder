"""Tests for openwrt_builder.config — YAML loading and Pydantic config validation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from openwrt_builder.config import (
    BuildConfig,
    extract_url_filename,
    load_yaml,
    validate_mirror_url,
    validate_safe_name,
)


def validate_config(config: dict[str, Any], workspace_root: Path | None = None) -> BuildConfig:
    return BuildConfig.from_dict(config, workspace_root=workspace_root or Path.cwd())


# -- load_yaml ----------------------------------------------------------------


class TestLoadYaml:
    def test_valid_yaml(self, tmp_path):
        f = tmp_path / "test.yaml"
        f.write_text("target: x86\narch: '64'\n")
        result = load_yaml(f)
        assert result == {"target": "x86", "arch": "64"}

    def test_file_not_found(self, tmp_path):
        with pytest.raises(ValueError, match="Failed to load config"):
            load_yaml(tmp_path / "nonexistent.yaml")

    def test_invalid_yaml_syntax(self, tmp_path):
        f = tmp_path / "bad.yaml"
        f.write_text("key: [unmatched")
        with pytest.raises(ValueError, match="Failed to load config"):
            load_yaml(f)

    def test_non_mapping_raises(self, tmp_path):
        f = tmp_path / "list.yaml"
        f.write_text("- item1\n- item2\n")
        with pytest.raises(ValueError, match="must contain a YAML mapping"):
            load_yaml(f)


# -- validate_safe_name & extract_url_filename --------------------------------


class TestHelpers:
    @pytest.mark.parametrize("val", ["x86", "64", "ramips", "mt7621", "ath79", "mediatek", "filogic", "x86.64"])
    def test_valid_safe_names(self, val):
        assert validate_safe_name(val, "target") == val

    @pytest.mark.parametrize("val", ["../etc", "64/../../passwd", "", "x86 64", "-leading"])
    def test_invalid_safe_names(self, val):
        with pytest.raises(ValueError, match="Invalid 'target'"):
            validate_safe_name(val, "target")

    def test_extract_url_filename_with_query(self):
        assert extract_url_filename("https://example.com/pkgs/foo-1.0.apk?token=abc") == "foo-1.0.apk"

    def test_extract_url_filename_trailing_slash_rejected(self):
        with pytest.raises(ValueError, match="does not specify a filename"):
            extract_url_filename("https://example.com/pkgs/")

    def test_extract_url_filename_wrong_extension_rejected(self):
        with pytest.raises(ValueError, match=r"\.apk, \.ipk"):
            extract_url_filename("https://example.com/pkgs/archive.tar.gz")

    def test_validate_mirror_url_normalizes_scheme_host_and_trailing_slash(self):
        assert (
            validate_mirror_url("https://openwrt.mirror.garr.it/openwrt/") == "https://openwrt.mirror.garr.it/openwrt"
        )
        assert validate_mirror_url("HTTPS://Downloads.OpenWrt.org///") == "https://downloads.openwrt.org"
        assert validate_mirror_url("https://downloads.openwrt.org:443/") == "https://downloads.openwrt.org"
        assert (
            validate_mirror_url("https://mirror.example.com:8443/openwrt/") == "https://mirror.example.com:8443/openwrt"
        )
        assert validate_mirror_url("https://[::1]:8443/openwrt/") == "https://[::1]:8443/openwrt"
        assert validate_mirror_url("https://[::1]:443/openwrt/") == "https://[::1]/openwrt"

    @pytest.mark.parametrize(
        ("url", "match"),
        [
            ("", "must not be empty"),
            ("   ", "must not be empty"),
            ("http://openwrt.mirror.garr.it/openwrt", "Insecure HTTP URL not allowed"),
            ("HTTP://openwrt.mirror.garr.it/openwrt", "Insecure HTTP URL not allowed"),
            ("ftp://mirror.example.com/openwrt", "valid HTTPS URL"),
            ("https://:443/openwrt", "valid HTTPS URL"),
            ("https://user:pass@mirror.example.com/openwrt", "embedded credentials"),
            ("https://user@mirror.example.com/openwrt", "embedded credentials"),
            ("https://mirror.example.com/openwrt?foo=bar", "query parameters or fragments"),
            ("https://mirror.example.com/openwrt#frag", "query parameters or fragments"),
            ("https://mirror.example.com/openwrt;param=1", "query parameters or fragments"),
            ("https://mirror.example.com:0/openwrt", "invalid port"),
            ("https://mirror.example.com:99999/openwrt", "invalid port"),
            ("https://mirror.example.com/openwrt extra", "must not contain whitespace"),
            ("https://mirror.example.com/\x00openwrt", "control characters"),
        ],
    )
    def test_validate_mirror_url_rejects_invalid(self, url, match):
        with pytest.raises(ValueError, match=match):
            validate_mirror_url(url)


# -- Required fields & unknown keys -------------------------------------------


class TestRequiredFieldsAndSchema:
    def test_valid_minimal(self, sample_minimal_config):
        bc = validate_config(sample_minimal_config)
        assert bc.name == "config"
        assert bc.version == "latest"
        assert bc.qemu is False
        assert bc.mod_partsize is False

    def test_valid_full(self, sample_full_config):
        bc = validate_config(sample_full_config)
        assert bc.name == "example"
        assert bc.image_tag == "custom-tag"
        assert bc.get_combined_layers("demo") == ["layers/example", "layers/demo"]
        assert len(bc.get_combined_permissions("demo")) == 2

    @pytest.mark.parametrize("field", ["target", "arch", "profiles", "image_profile"])
    def test_missing_required_field(self, sample_minimal_config, field):
        del sample_minimal_config[field]
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_unknown_top_level_key_rejected(self, sample_minimal_config):
        sample_minimal_config["unknown_option"] = True
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            validate_config(sample_minimal_config)

    def test_unknown_profile_key_rejected(self, sample_minimal_config):
        sample_minimal_config["profiles"] = {"demo": {"output_format": "itb"}}
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            validate_config(sample_minimal_config)

    def test_input_dict_not_mutated(self, sample_minimal_config):
        sample_minimal_config["layers"] = ["layers\\example"]
        bc = validate_config(sample_minimal_config)
        assert bc.layers == ["layers/example"]
        assert sample_minimal_config["layers"] == ["layers\\example"]


# -- Profiles -----------------------------------------------------------------


class TestProfiles:
    def test_profiles_not_dict(self, sample_minimal_config):
        sample_minimal_config["profiles"] = ["demo"]
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_profiles_empty(self, sample_minimal_config):
        sample_minimal_config["profiles"] = {}
        with pytest.raises(ValidationError, match="at least 1 item"):
            validate_config(sample_minimal_config)

    def test_profile_not_mapping(self, sample_minimal_config):
        sample_minimal_config["profiles"] = {"demo": "invalid"}
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_profile_none_is_valid(self, sample_minimal_config):
        sample_minimal_config["profiles"] = {"demo": None}
        bc = validate_config(sample_minimal_config)
        assert bc.profiles["demo"].layers == []

    def test_invalid_profile_name_rejected(self, sample_minimal_config):
        sample_minimal_config["profiles"] = {"../escape": None}
        with pytest.raises(ValidationError, match="string_pattern_mismatch"):
            validate_config(sample_minimal_config)


# -- Packages and layers ------------------------------------------------------


class TestPackagesAndLayers:
    def test_packages_not_list(self, sample_minimal_config):
        sample_minimal_config["packages"] = "curl"
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_packages_non_string_item_rejected(self, sample_minimal_config):
        sample_minimal_config["packages"] = ["curl", 123]
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_extra_packages_not_list(self, sample_minimal_config):
        sample_minimal_config["extra_packages"] = "https://example.com/pkg.ipk"
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_extra_packages_non_string_rejected(self, sample_minimal_config):
        sample_minimal_config["extra_packages"] = [None]
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_layers_not_list(self, sample_minimal_config):
        sample_minimal_config["layers"] = "layers/example"
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_layers_non_string_item_rejected(self, sample_minimal_config):
        sample_minimal_config["layers"] = ["layers/ok", 42]
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_none_lists_coerced_to_empty(self, sample_minimal_config):
        sample_minimal_config["packages"] = None
        sample_minimal_config["extra_packages"] = None
        sample_minimal_config["layers"] = None
        sample_minimal_config["permissions"] = None
        bc = validate_config(sample_minimal_config)
        assert bc.packages == []
        assert bc.extra_packages == []
        assert bc.layers == []
        assert bc.permissions == []

    def test_profile_layers_backslash_normalization(self, sample_minimal_config):
        sample_minimal_config["profiles"] = {"demo": {"layers": ["layers\\demo"]}}
        bc = validate_config(sample_minimal_config)
        assert bc.profiles["demo"].layers == ["layers/demo"]


# -- Permissions --------------------------------------------------------------


class TestPermissions:
    @pytest.mark.parametrize("mode", ["600", "755", "0644", "0755", "4755"])
    def test_valid_permissions(self, sample_minimal_config, mode):
        sample_minimal_config["permissions"] = [{"path": "etc/test", "mode": mode}]
        validate_config(sample_minimal_config)

    def test_permissions_not_list(self, sample_minimal_config):
        sample_minimal_config["permissions"] = {"path": "etc/test", "mode": "0644"}
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_permission_missing_path(self, sample_minimal_config):
        sample_minimal_config["permissions"] = [{"mode": "0644"}]
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_permission_missing_mode(self, sample_minimal_config):
        sample_minimal_config["permissions"] = [{"path": "etc/test"}]
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_permission_mode_not_string(self, sample_minimal_config):
        sample_minimal_config["permissions"] = [{"path": "etc/test", "mode": 644}]
        with pytest.raises(ValidationError, match="quoted octal string"):
            validate_config(sample_minimal_config)

    @pytest.mark.parametrize("mode", ["999", "-755", "77777", "75", "abc"])
    def test_permission_invalid_octal(self, sample_minimal_config, mode):
        sample_minimal_config["permissions"] = [{"path": "etc/test", "mode": mode}]
        with pytest.raises(ValidationError, match="string_pattern_mismatch"):
            validate_config(sample_minimal_config)

    def test_permission_absolute_path_rejected(self, sample_minimal_config):
        sample_minimal_config["permissions"] = [{"path": "/etc/test", "mode": "0644"}]
        with pytest.raises(ValidationError, match="relative to the firmware rootfs"):
            validate_config(sample_minimal_config)

    def test_permission_traversal_rejected(self, sample_minimal_config):
        sample_minimal_config["permissions"] = [{"path": "../traversal.txt", "mode": "0755"}]
        with pytest.raises(ValidationError, match="directory traversal"):
            validate_config(sample_minimal_config)


# -- Partition size & QEMU ----------------------------------------------------


class TestPartitionSizeAndQemu:
    def test_mod_partsize_valid(self, sample_minimal_config):
        sample_minimal_config["mod_partsize"] = True
        sample_minimal_config["partition_size"] = {"kernel": 64, "root": 512}
        validate_config(sample_minimal_config)

    def test_mod_partsize_string_rejected(self, sample_minimal_config):
        sample_minimal_config["mod_partsize"] = "false"
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_mod_partsize_missing_partition_size(self, sample_minimal_config):
        sample_minimal_config["mod_partsize"] = True
        with pytest.raises(ValidationError, match="partition_size.*missing"):
            validate_config(sample_minimal_config)

    def test_mod_partsize_missing_kernel(self, sample_minimal_config):
        sample_minimal_config["mod_partsize"] = True
        sample_minimal_config["partition_size"] = {"root": 512}
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_mod_partsize_bool_or_non_positive_rejected(self, sample_minimal_config):
        sample_minimal_config["mod_partsize"] = True
        sample_minimal_config["partition_size"] = {"kernel": True, "root": 512}
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

        sample_minimal_config["partition_size"] = {"kernel": 0, "root": 512}
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)

    def test_qemu_bool(self, sample_minimal_config):
        sample_minimal_config["qemu"] = True
        assert validate_config(sample_minimal_config).qemu is True

    def test_qemu_not_bool(self, sample_minimal_config):
        sample_minimal_config["qemu"] = "yes"
        with pytest.raises(ValidationError):
            validate_config(sample_minimal_config)


# -- Version & safe identifier fields -----------------------------------------


class TestVersionAndIdentifiers:
    @pytest.mark.parametrize("version", ["25.12.5", "latest", "snapshot", "24.10.0-rc1"])
    def test_valid_versions(self, sample_minimal_config, version):
        sample_minimal_config["version"] = version
        assert validate_config(sample_minimal_config).version == version

    def test_version_none_defaults_to_latest(self, sample_minimal_config):
        sample_minimal_config["version"] = None
        assert validate_config(sample_minimal_config).version == "latest"

    def test_invalid_version(self, sample_minimal_config):
        sample_minimal_config["version"] = "not-a-version"
        with pytest.raises(ValidationError, match="string_pattern_mismatch"):
            validate_config(sample_minimal_config)

    def test_mirror_valid_and_normalized(self, sample_minimal_config):
        sample_minimal_config["mirror"] = "https://openwrt.mirror.garr.it/openwrt/"
        assert validate_config(sample_minimal_config).mirror == "https://openwrt.mirror.garr.it/openwrt"

    def test_mirror_http_rejected(self, sample_minimal_config):
        sample_minimal_config["mirror"] = "http://openwrt.mirror.garr.it/openwrt"
        with pytest.raises(ValidationError, match="Insecure HTTP URL not allowed"):
            validate_config(sample_minimal_config)

    @pytest.mark.parametrize("field", ["name", "target", "arch", "image_profile", "image_tag"])
    def test_unsafe_identifier_rejected(self, sample_minimal_config, field):
        sample_minimal_config[field] = "../escape"
        with pytest.raises(ValidationError, match="string_pattern_mismatch"):
            validate_config(sample_minimal_config)


# -- Workspace path safety, existence checks & job spec -----------------------


class TestWorkspaceSafetyAndJobSpec:
    def test_layer_traversal_rejected(self, sample_minimal_config, tmp_path):
        sample_minimal_config["layers"] = ["../unsafe_layer"]
        with pytest.raises(ValidationError, match="Layer path contains directory traversal"):
            BuildConfig.from_dict(sample_minimal_config, workspace_root=tmp_path)

    def test_layer_absolute_path_rejected(self, sample_minimal_config, tmp_path):
        sample_minimal_config["layers"] = ["/etc"]
        with pytest.raises(ValidationError, match="Layer path must be relative to the workspace root"):
            BuildConfig.from_dict(sample_minimal_config, workspace_root=tmp_path)

    def test_layer_absolute_path_inside_workspace_rejected(self, sample_minimal_config, tmp_workspace):
        sample_minimal_config["layers"] = [str(tmp_workspace / "layers" / "example")]
        with pytest.raises(ValidationError, match="Layer path must be relative to the workspace root"):
            BuildConfig.from_dict(sample_minimal_config, workspace_root=tmp_workspace)

    def test_layer_symlink_escaping_workspace_rejected(self, sample_minimal_config, tmp_workspace):
        escape_link = tmp_workspace / "layers" / "escape"
        escape_link.symlink_to("/etc")
        sample_minimal_config["layers"] = ["layers/escape"]
        with pytest.raises(ValueError, match="layer path escapes workspace root"):
            BuildConfig.from_dict(sample_minimal_config, workspace_root=tmp_workspace)

    def test_extra_packages_traversal_rejected(self, sample_minimal_config, tmp_path):
        sample_minimal_config["extra_packages"] = ["../unsafe_package.ipk"]
        with pytest.raises(ValueError, match="Extra package.*directory traversal"):
            BuildConfig.from_dict(sample_minimal_config, workspace_root=tmp_path)

    def test_extra_packages_escaping_workspace_rejected(self, sample_minimal_config, tmp_path):
        sample_minimal_config["extra_packages"] = ["/etc/unsafe_package.ipk"]
        with pytest.raises(ValueError, match="Extra package.*escapes workspace root"):
            BuildConfig.from_dict(sample_minimal_config, workspace_root=tmp_path)

    def test_extra_packages_http_url_rejected(self, sample_minimal_config, tmp_path):
        sample_minimal_config["extra_packages"] = ["http://example.com/unsafe_package.ipk"]
        with pytest.raises(ValidationError, match="Insecure HTTP URL not allowed"):
            BuildConfig.from_dict(sample_minimal_config, workspace_root=tmp_path)

    def test_check_exists_rejects_missing_layer(self, sample_minimal_config, tmp_workspace):
        sample_minimal_config["layers"] = ["layers/does-not-exist"]
        with pytest.raises(ValueError, match="does not exist"):
            BuildConfig.from_dict(sample_minimal_config, workspace_root=tmp_workspace, check_exists=True)

    def test_check_exists_rejects_file_as_layer(self, sample_minimal_config, tmp_workspace):
        file_layer = tmp_workspace / "layers" / "a-file"
        file_layer.write_text("not a dir")
        sample_minimal_config["layers"] = ["layers/a-file"]
        with pytest.raises(ValueError, match="must be a directory"):
            BuildConfig.from_dict(sample_minimal_config, workspace_root=tmp_workspace, check_exists=True)

    def test_check_exists_rejects_missing_permission_target(self, sample_minimal_config, tmp_workspace):
        sample_minimal_config["layers"] = ["layers/example"]
        sample_minimal_config["permissions"] = [{"path": "etc/missing", "mode": "0600"}]
        with pytest.raises(ValueError, match="permission target not found in any layer"):
            BuildConfig.from_dict(sample_minimal_config, workspace_root=tmp_workspace, check_exists=True)

    def test_check_exists_rejects_symlink_permission_target(self, sample_minimal_config, tmp_workspace):
        link = tmp_workspace / "layers" / "example" / "etc" / "link"
        link.symlink_to("/etc/passwd")
        sample_minimal_config["layers"] = ["layers/example"]
        sample_minimal_config["permissions"] = [{"path": "etc/link", "mode": "0600"}]
        with pytest.raises(ValueError, match="is a symlink in layer"):
            BuildConfig.from_dict(sample_minimal_config, workspace_root=tmp_workspace, check_exists=True)

    def test_check_exists_rejects_unmatched_local_extra_package(self, sample_minimal_config, tmp_workspace):
        sample_minimal_config["extra_packages"] = ["packages/*.apk"]
        with pytest.raises(ValueError, match="No files matched extra package path"):
            BuildConfig.from_dict(sample_minimal_config, workspace_root=tmp_workspace, check_exists=True)

    def test_check_exists_accepts_valid_full_workspace(self, sample_full_config, tmp_workspace):
        bc = BuildConfig.from_dict(sample_full_config, workspace_root=tmp_workspace, check_exists=True)
        spec = bc.to_job_spec(
            "demo",
            "sdk.tar.zst",
            "/app/output/example/demo",
            extra_packages_dir="/app/build/extra-packages/example",
        )
        assert spec.profile == "demo"
        assert spec.layers == ["layers/example", "layers/demo"]
        assert spec.permissions == [
            {"path": "etc/test", "mode": "0644"},
            {"path": "etc/demo", "mode": "0755"},
        ]
        assert spec.partition_size == {"kernel": 64, "root": 512}

    def test_from_file_loads_correctly(self, sample_minimal_config, tmp_path):
        config_file = tmp_path / "myconfig.yaml"
        with open(config_file, "w") as f:
            yaml.dump(sample_minimal_config, f)

        bc = BuildConfig.from_file(config_file, tmp_path)
        assert bc.name == "myconfig"
        assert bc.target == "x86"
        assert bc.get_combined_layers("demo") == []

    def test_repo_example_config_is_valid(self):
        repo_root = Path(__file__).resolve().parent.parent
        bc = BuildConfig.from_file(repo_root / "configs" / "example.yaml", repo_root, check_exists=True)
        assert bc.name == "example"
        assert "demo" in bc.profiles

    def test_export_json_schema_structure(self):
        schema = BuildConfig.export_json_schema()
        assert schema["title"] == "OpenWrt Builder Configuration"
        assert schema["additionalProperties"] is False
        assert "name" not in schema["required"]
        assert {"target", "arch", "image_profile", "profiles"}.issubset(set(schema["required"]))
        pattern_props = schema["properties"]["profiles"]["patternProperties"]
        assert len(pattern_props) == 1
        profile_schema = next(iter(pattern_props.values()))
        assert {"type": "null"} in profile_schema["anyOf"]
        mirror_schema = schema["properties"]["mirror"]
        string_variant = next(item for item in mirror_schema["anyOf"] if item.get("type") == "string")
        assert string_variant["format"] == "uri"
        assert string_variant["pattern"].startswith("^https://")
