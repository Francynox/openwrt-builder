"""Tests for openwrt_builder.internal — InternalBuilder operations, safety, and CLI."""

from __future__ import annotations

import io
import json
import stat
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from openwrt_builder.internal import BuildError, BuildSpec, ConfigError, InternalBuilder, load_spec, main


def _make_spec(workspace, **overrides) -> BuildSpec:
    data = {
        "target": "x86",
        "profile": "demo",
        "image_profile": "generic",
        "tarball_name": "tarball.tar.zst",
        "firmware_dir": str(workspace / "output"),
        "packages": ["curl"],
        "layers": [],
        "permissions": [],
        "qemu": False,
        "partition_size": None,
    }
    data.update(overrides)
    return BuildSpec.from_dict(data)


# -- load_spec ----------------------------------------------------------------


class TestLoadSpec:
    def test_load_spec_from_file(self, tmp_path):
        spec_file = tmp_path / "spec.json"
        spec_file.write_text(
            json.dumps(
                {
                    "target": "x86",
                    "profile": "demo",
                    "image_profile": "generic",
                    "tarball_name": "sdk.tar.zst",
                    "firmware_dir": "/app/output/demo",
                }
            )
        )
        spec = load_spec(str(spec_file))
        assert spec.target == "x86"
        assert spec.profile == "demo"

    def test_load_spec_from_stdin(self):
        payload = json.dumps(
            {
                "target": "mediatek",
                "profile": "sala",
                "image_profile": "zyxel",
                "tarball_name": "sdk.tar.zst",
                "firmware_dir": "/app/output/sala",
            }
        )
        with patch("sys.stdin", io.StringIO(payload)):
            spec = load_spec("-")
        assert spec.target == "mediatek"
        assert spec.profile == "sala"

    def test_load_spec_invalid_json_raises(self, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{not json")
        with pytest.raises(ConfigError, match="Failed to load build spec"):
            load_spec(str(bad))

    def test_load_spec_missing_required_fields_raises(self):
        with (
            patch("sys.stdin", io.StringIO(json.dumps({"target": "x86"}))),
            pytest.raises(ConfigError, match="missing"),
        ):
            load_spec("-")


# -- Layer merging & symlink safety -------------------------------------------


class TestLayerMergingAndSymlinks:
    def test_safe_relative_symlink(self, tmp_path):
        workspace = tmp_path / "workspace"
        layer = workspace / "layer"
        layer.mkdir(parents=True)
        (layer / "target.txt").write_text("hello")
        (layer / "link.txt").symlink_to("target.txt")

        builder = InternalBuilder(firmware_output_dir=workspace / "output", workspace_root=workspace)
        inject_dir = tmp_path / "inject"
        inject_dir.mkdir()

        builder._merge_layers(inject_dir, ["layer"])
        assert (inject_dir / "link.txt").is_symlink()
        assert (inject_dir / "link.txt").readlink().name == "target.txt"

    def test_unsafe_relative_symlink_escapes_workspace(self, tmp_path):
        workspace = tmp_path / "workspace"
        layer = workspace / "layer"
        layer.mkdir(parents=True)
        (layer / "unsafe_link.txt").symlink_to("../../../etc/passwd")

        builder = InternalBuilder(firmware_output_dir=workspace / "output", workspace_root=workspace)
        inject_dir = tmp_path / "inject"
        inject_dir.mkdir()

        with pytest.raises(ConfigError, match="Symlink escapes workspace root"):
            builder._merge_layers(inject_dir, ["layer"])

    def test_absolute_symlink_allowed(self, tmp_path):
        workspace = tmp_path / "workspace"
        layer = workspace / "layer"
        layer.mkdir(parents=True)
        (layer / "absolute_link.txt").symlink_to("/etc/resolv.conf")

        builder = InternalBuilder(firmware_output_dir=workspace / "output", workspace_root=workspace)
        inject_dir = tmp_path / "inject"
        inject_dir.mkdir()

        builder._merge_layers(inject_dir, ["layer"])
        assert (inject_dir / "absolute_link.txt").is_symlink()

    def test_later_layer_overrides_symlink_with_symlink_and_file(self, tmp_path):
        workspace = tmp_path / "workspace"
        layer1 = workspace / "layer1" / "etc"
        layer2 = workspace / "layer2" / "etc"
        layer1.mkdir(parents=True)
        layer2.mkdir(parents=True)

        (layer1 / "a").symlink_to("/old/target")
        (layer1 / "b").symlink_to("/old/file")
        (layer1 / "c").write_text("regular")

        (layer2 / "a").symlink_to("/new/target")
        (layer2 / "b").write_text("now regular")
        (layer2 / "c").symlink_to("/now/link")

        builder = InternalBuilder(firmware_output_dir=workspace / "output", workspace_root=workspace)
        inject_dir = tmp_path / "inject"
        inject_dir.mkdir()

        builder._merge_layers(inject_dir, ["layer1", "layer2"])
        assert str((inject_dir / "etc" / "a").readlink()) == "/new/target"
        assert not (inject_dir / "etc" / "b").is_symlink()
        assert (inject_dir / "etc" / "b").read_text() == "now regular"
        assert (inject_dir / "etc" / "c").is_symlink()

    def test_missing_layer_raises_config_error(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        builder = InternalBuilder(firmware_output_dir=workspace / "output", workspace_root=workspace)
        with pytest.raises(ConfigError, match="Layer path not found"):
            builder._merge_layers(tmp_path / "inject", ["layers/missing"])

    def test_file_layer_raises_config_error(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "not_a_dir").write_text("hi")
        builder = InternalBuilder(firmware_output_dir=workspace / "output", workspace_root=workspace)
        with pytest.raises(ConfigError, match="not a directory"):
            builder._merge_layers(tmp_path / "inject", ["not_a_dir"])


# -- Permissions, line endings, patches, VM conversion ------------------------


class TestFilesystemTransforms:
    def test_enforce_permissions_normalizes_and_applies_custom(self, tmp_path):
        inject = tmp_path / "inject"
        sub = inject / "etc" / "init.d"
        sub.mkdir(parents=True)
        script = sub / "myservice"
        script.write_text("#!/bin/sh\n")
        other = inject / "etc" / "conf"
        other.write_text("cfg")
        other.chmod(0o777)

        InternalBuilder.enforce_permissions(inject, [{"path": "etc/init.d/myservice", "mode": "0755"}])

        assert stat.S_IMODE(sub.stat().st_mode) == 0o755
        assert stat.S_IMODE(other.stat().st_mode) == 0o644
        assert stat.S_IMODE(script.stat().st_mode) == 0o755

    def test_enforce_permissions_missing_file_raises(self, tmp_path):
        inject = tmp_path / "inject"
        inject.mkdir()
        with pytest.raises(ConfigError, match="File for permission change not found"):
            InternalBuilder.enforce_permissions(inject, [{"path": "etc/missing", "mode": "0755"}])

    def test_enforce_permissions_rejects_symlink(self, tmp_path):
        outside = tmp_path / "outside.txt"
        outside.write_text("secret")
        outside.chmod(0o600)

        inject = tmp_path / "inject"
        inject.mkdir()
        (inject / "link").symlink_to(outside)

        with pytest.raises(ConfigError, match="Cannot set permissions on symlink"):
            InternalBuilder.enforce_permissions(inject, [{"path": "link", "mode": "0777"}])
        assert stat.S_IMODE(outside.stat().st_mode) == 0o600

    def test_normalize_line_endings_text_vs_binary(self, tmp_path):
        text_file = tmp_path / "script.sh"
        text_file.write_bytes(b"#!/bin/sh\r\necho hi\r\n")
        bin_file = tmp_path / "blob.bin"
        bin_content = b"\x00\x01\r\n\x02\x03"
        bin_file.write_bytes(bin_content)

        InternalBuilder.normalize_line_endings(tmp_path)

        assert text_file.read_bytes() == b"#!/bin/sh\necho hi\n"
        assert bin_file.read_bytes() == bin_content

    def test_apply_patches_replaces_existing_in_place(self, tmp_path):
        cfg = tmp_path / ".config"
        cfg.write_text(
            "CONFIG_FOO=y\nCONFIG_TARGET_KERNEL_PARTSIZE=16\n# CONFIG_TARGET_ROOTFS_PARTSIZE is not set\nCONFIG_BAR=n\n"
        )
        InternalBuilder.apply_patches({"kernel": 64, "root": 512}, tmp_path)
        result = cfg.read_text()
        assert result.count("CONFIG_TARGET_KERNEL_PARTSIZE") == 1
        assert result.count("CONFIG_TARGET_ROOTFS_PARTSIZE") == 1
        assert "CONFIG_TARGET_KERNEL_PARTSIZE=64\n" in result
        assert "CONFIG_TARGET_ROOTFS_PARTSIZE=512\n" in result

    def test_apply_patches_appends_when_missing_keys(self, tmp_path):
        cfg = tmp_path / ".config"
        cfg.write_text("CONFIG_FOO=y\n")
        InternalBuilder.apply_patches({"kernel": 32, "root": 256}, tmp_path)
        result = cfg.read_text()
        assert "CONFIG_TARGET_KERNEL_PARTSIZE=32\n" in result
        assert "CONFIG_TARGET_ROOTFS_PARTSIZE=256\n" in result

    def test_apply_patches_missing_dot_config_raises(self, tmp_path):
        with pytest.raises(BuildError, match="base configuration file missing"):
            InternalBuilder.apply_patches({"kernel": 64, "root": 512}, tmp_path)

    def test_convert_vm_raises_when_no_images(self, tmp_path):
        with pytest.raises(BuildError, match="No raw disk images"):
            InternalBuilder.convert_vm(tmp_path, "qcow2")

    def test_convert_vm_raises_and_cleans_temp_on_failure(self, tmp_path):
        (tmp_path / "openwrt.img.gz").write_bytes(b"fake")

        def fake_run(cmd, **kwargs):
            if cmd[0] == "qemu-img":
                raise subprocess.CalledProcessError(returncode=1, cmd=cmd)

        with (
            patch("subprocess.run", side_effect=fake_run),
            pytest.raises(BuildError, match="Failed to convert VM image"),
        ):
            InternalBuilder.convert_vm(tmp_path, "qcow2")

        assert not (tmp_path / "qemu" / "openwrt.img").exists()

    def test_apply_mirror_rewrites_apk_and_opkg_repositories(self, tmp_path):
        apk_repo = tmp_path / "repositories"
        apk_repo.write_text(
            "https://downloads.openwrt.org/releases/25.12.7/packages/x86_64/base/packages.adb\n"
            "https://downloads.openwrt.org/releases/25.12.7/packages/x86_64/routing/packages.adb\n"
        )
        opkg_repo = tmp_path / "repositories.conf"
        opkg_repo.write_text(
            "src/gz openwrt_base https://downloads.openwrt.org/releases/24.10.0/packages/x86_64/base\n"
        )

        InternalBuilder.apply_mirror("https://openwrt.mirror.garr.it/openwrt/", tmp_path)

        assert apk_repo.read_text() == (
            "https://openwrt.mirror.garr.it/openwrt/releases/25.12.7/packages/x86_64/base/packages.adb\n"
            "https://openwrt.mirror.garr.it/openwrt/releases/25.12.7/packages/x86_64/routing/packages.adb\n"
        )
        assert opkg_repo.read_text() == (
            "src/gz openwrt_base https://openwrt.mirror.garr.it/openwrt/releases/24.10.0/packages/x86_64/base\n"
        )

    def test_apply_mirror_noop_for_default_or_none(self, tmp_path):
        apk_repo = tmp_path / "repositories"
        original = "https://downloads.openwrt.org/releases/25.12.7/packages/x86_64/base/packages.adb\n"
        apk_repo.write_text(original)

        InternalBuilder.apply_mirror(None, tmp_path)
        InternalBuilder.apply_mirror("https://downloads.openwrt.org/", tmp_path)
        assert apk_repo.read_text() == original

    def test_apply_mirror_warns_when_no_urls_rewritten(self, tmp_path, caplog):
        apk_repo = tmp_path / "repositories"
        apk_repo.write_text("https://downloads.openwrt.org.evil.com/releases/25.12.7/packages.adb\n")

        with caplog.at_level("WARNING"):
            InternalBuilder.apply_mirror("https://openwrt.mirror.garr.it/openwrt", tmp_path)

        assert apk_repo.read_text() == "https://downloads.openwrt.org.evil.com/releases/25.12.7/packages.adb\n"
        assert "no 'https://downloads.openwrt.org/' URLs were found" in caplog.text

    def test_pkg_cache_stage_and_sync_preserves_files_and_skips_temp_or_empty(self, tmp_path):
        cache_dir = tmp_path / "pkg-cache"
        cache_dir.mkdir()
        (cache_dir / "existing.apk").write_bytes(b"cached-pkg")
        (cache_dir / ".lock").write_text("")
        (cache_dir / ".DS_Store").write_bytes(b"junk")
        (cache_dir / ".tmp.deadbeef.orphan.apk").write_bytes(b"stale")
        (cache_dir / ".hidden").mkdir()
        (cache_dir / ".hidden" / "ignored.apk").write_bytes(b"hidden")

        staged_dir = tmp_path / "staged-dl"
        InternalBuilder._stage_pkg_cache(cache_dir, staged_dir)
        assert (staged_dir / "existing.apk").read_bytes() == b"cached-pkg"
        assert not (staged_dir / ".lock").exists()
        assert not (staged_dir / ".DS_Store").exists()
        assert not (staged_dir / ".tmp.deadbeef.orphan.apk").exists()
        assert not (staged_dir / ".hidden").exists()

        (staged_dir / "new.apk").write_bytes(b"new-pkg")
        (staged_dir / "nested").mkdir()
        (staged_dir / "nested" / "index.adb").write_bytes(b"idx")
        (staged_dir / "empty.apk").write_bytes(b"")
        (staged_dir / "partial.apk.part").write_bytes(b"incomplete")
        (staged_dir / ".apk-temp-123").write_bytes(b"hidden-temp")
        (staged_dir / ".hidden_dir").mkdir()
        (staged_dir / ".hidden_dir" / "temp.apk").write_bytes(b"hidden-dir-file")

        InternalBuilder._sync_pkg_cache(staged_dir, cache_dir)
        assert (cache_dir / "new.apk").read_bytes() == b"new-pkg"
        assert (cache_dir / "nested" / "index.adb").read_bytes() == b"idx"
        assert not (cache_dir / "empty.apk").exists()
        assert not (cache_dir / "partial.apk.part").exists()
        assert not (cache_dir / ".apk-temp-123").exists()
        assert not (cache_dir / ".hidden_dir").exists()
        assert not (cache_dir / ".tmp.deadbeef.orphan.apk").exists()

    def test_sync_pkg_cache_warns_and_continues_when_parent_mkdir_fails(self, tmp_path, caplog):
        staged_dir = tmp_path / "staged-dl"
        (staged_dir / "conflict").mkdir(parents=True)
        (staged_dir / "conflict" / "index.adb").write_bytes(b"idx")
        (staged_dir / "ok.apk").write_bytes(b"good")

        cache_dir = tmp_path / "pkg-cache"
        cache_dir.mkdir()
        # A regular file blocks creating a subdirectory with the same name.
        (cache_dir / "conflict").write_bytes(b"blocking-file")

        with caplog.at_level("WARNING"):
            InternalBuilder._sync_pkg_cache(staged_dir, cache_dir)

        assert (cache_dir / "ok.apk").read_bytes() == b"good"
        assert "Failed to persist cache file" in caplog.text

    def test_sync_pkg_cache_cleans_up_tmp_file_on_interrupt(self, tmp_path):
        staged_dir = tmp_path / "staged-dl"
        staged_dir.mkdir()
        (staged_dir / "pkg.apk").write_bytes(b"payload")
        cache_dir = tmp_path / "pkg-cache"

        def abort_copy(_src, dst):
            Path(dst).write_bytes(b"half")
            raise KeyboardInterrupt

        with (
            patch("shutil.copy2", side_effect=abort_copy),
            pytest.raises(KeyboardInterrupt),
        ):
            InternalBuilder._sync_pkg_cache(staged_dir, cache_dir)

        assert not (cache_dir / "pkg.apk").exists()
        assert not list(cache_dir.glob(".tmp.*"))


# -- Full run & main ----------------------------------------------------------


class TestInternalBuilderRunAndMain:
    def test_run_compiles_with_extra_packages_and_image_tag(self, tmp_path):
        workspace = tmp_path / "workspace"
        (workspace / "build" / "sdk-cache").mkdir(parents=True)
        (workspace / "build" / "sdk-cache" / "tarball.tar.zst").write_bytes(b"archive")
        layer = workspace / "layers" / "base" / "etc"
        layer.mkdir(parents=True)
        (layer / "hello").write_text("hi\r\n")
        extra_dir = workspace / "build" / "extra"
        extra_dir.mkdir(parents=True)
        (extra_dir / "custom.apk").write_bytes(b"pkg")
        (extra_dir / "ignored.txt").write_text("nope")

        spec = _make_spec(
            workspace,
            image_tag="my-tag",
            extra_packages_dir=str(extra_dir),
            layers=["layers/base"],
            permissions=[{"path": "etc/hello", "mode": "0600"}],
        )

        builder = InternalBuilder(firmware_output_dir=spec.firmware_dir, workspace_root=workspace)
        commands: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            commands.append(cmd)

        with patch("subprocess.run", side_effect=fake_run):
            builder.run(spec)

        assert commands[0][0] == "tar"
        make_cmd = commands[1]
        assert make_cmd[:2] == ["make", "image"]
        assert "PROFILE=generic" in make_cmd
        assert "PACKAGES=curl" in make_cmd
        assert "EXTRA_IMAGE_NAME=my-tag" in make_cmd
        assert not any(arg.startswith("DL_DIR=") for arg in make_cmd)
        assert (workspace / "output" / "build.log").exists()

    def test_run_uses_sdk_dl_dir_and_syncs_on_success(self, tmp_path):
        workspace = tmp_path / "workspace"
        (workspace / "build" / "sdk-cache").mkdir(parents=True)
        (workspace / "build" / "sdk-cache" / "tarball.tar.zst").write_bytes(b"archive")
        pkg_cache = workspace / "build" / "pkg-cache" / "25.12.7-x86-64"
        pkg_cache.mkdir(parents=True)
        (pkg_cache / "already.apk").write_bytes(b"cached")

        spec = _make_spec(
            workspace,
            mirror="https://openwrt.mirror.garr.it/openwrt",
            pkg_cache_dir=str(pkg_cache),
        )
        builder = InternalBuilder(firmware_output_dir=spec.firmware_dir, workspace_root=workspace)

        def fake_run(cmd, **kwargs):
            if cmd[0] == "tar":
                sdk_dir = Path(cmd[cmd.index("-C") + 1])
                (sdk_dir / "repositories").write_text(
                    "https://downloads.openwrt.org/releases/25.12.7/packages/x86_64/base/packages.adb\n"
                )
            elif cmd[:2] == ["make", "image"]:
                assert not any(arg.startswith("DL_DIR=") for arg in cmd)
                sdk_dir = kwargs["cwd"]
                dl_path = sdk_dir / "dl"
                assert (dl_path / "already.apk").read_bytes() == b"cached"
                assert "openwrt.mirror.garr.it/openwrt" in (sdk_dir / "repositories").read_text()
                (dl_path / "downloaded.apk").write_bytes(b"fresh-pkg")

        with patch("subprocess.run", side_effect=fake_run):
            builder.run(spec)

        assert (pkg_cache / "downloaded.apk").read_bytes() == b"fresh-pkg"

    def test_run_does_not_sync_pkg_cache_on_make_failure(self, tmp_path):
        workspace = tmp_path / "workspace"
        (workspace / "build" / "sdk-cache").mkdir(parents=True)
        (workspace / "build" / "sdk-cache" / "tarball.tar.zst").write_bytes(b"archive")
        pkg_cache = workspace / "build" / "pkg-cache" / "25.12.7-x86-64"
        pkg_cache.mkdir(parents=True)
        (pkg_cache / "already.apk").write_bytes(b"cached")

        spec = _make_spec(workspace, pkg_cache_dir=str(pkg_cache))
        builder = InternalBuilder(firmware_output_dir=spec.firmware_dir, workspace_root=workspace)

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["make", "image"]:
                dl_path = kwargs["cwd"] / "dl"
                (dl_path / "truncated.apk").write_bytes(b"corrupted-partial")
                raise subprocess.CalledProcessError(returncode=2, cmd=cmd)

        with (
            patch("subprocess.run", side_effect=fake_run),
            pytest.raises(subprocess.CalledProcessError),
        ):
            builder.run(spec)

        assert (pkg_cache / "already.apk").read_bytes() == b"cached"
        assert not (pkg_cache / "truncated.apk").exists()

    def test_main_returns_1_on_build_failure(self, tmp_path):
        spec_file = tmp_path / "spec.json"
        spec_file.write_text(
            json.dumps(
                {
                    "target": "x86",
                    "profile": "demo",
                    "image_profile": "generic",
                    "tarball_name": "tarball.tar.zst",
                    "firmware_dir": str(tmp_path / "firmware"),
                }
            )
        )
        error = subprocess.CalledProcessError(returncode=2, cmd=["make", "image"])

        with (
            patch("sys.argv", ["internal.py", "--spec", str(spec_file)]),
            patch("openwrt_builder.internal.InternalBuilder.run", side_effect=error),
            patch("logging.Logger.error") as mock_log_err,
        ):
            assert main() == 1
            mock_log_err.assert_any_call("Build command failed with exit code 2")
