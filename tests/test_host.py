from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

import pytest
from rich.console import Console

from openwrt_builder.host import DOCKER_IMAGE, HostBuilder
from openwrt_builder.internal import BuildError

# -- download_extra_packages --------------------------------------------------


class TestDownloadExtraPackages:
    def test_local_file_copy(self, tmp_workspace):
        builder = HostBuilder(workspace_root=tmp_workspace)
        extra_dir = tmp_workspace / "build" / "extra-packages" / "test"

        pkg_dir = tmp_workspace / "packages"
        pkg_dir.mkdir()
        (pkg_dir / "my-pkg.ipk").write_bytes(b"fake package")

        builder.download_extra_packages(extra_dir, ["packages/my-pkg.ipk"])
        assert (extra_dir / "my-pkg.ipk").exists()

    def test_missing_local_file_raises(self, tmp_workspace):
        builder = HostBuilder(workspace_root=tmp_workspace)
        extra_dir = tmp_workspace / "build" / "extra-packages" / "test"
        with pytest.raises(ValueError, match="No files matched extra package path"):
            builder.download_extra_packages(extra_dir, ["packages/*.ipk"])

    def test_empty_packages_noop(self, tmp_workspace):
        builder = HostBuilder(workspace_root=tmp_workspace)
        extra_dir = tmp_workspace / "build" / "extra-packages" / "test"
        builder.download_extra_packages(extra_dir, None)
        assert extra_dir.exists()

    def test_https_url_with_query_downloads_clean_filename(self, tmp_workspace):
        builder = HostBuilder(workspace_root=tmp_workspace)
        extra_dir = tmp_workspace / "build" / "extra-packages" / "test"

        with patch.object(builder.sdk_manager, "download_file") as mock_dl:
            builder.download_extra_packages(extra_dir, ["https://example.com/my-pkg.apk?token=xyz"])

        mock_dl.assert_called_once_with(
            "https://example.com/my-pkg.apk?token=xyz",
            extra_dir / "my-pkg.apk",
        )


# -- clean & check ------------------------------------------------------------


class TestHostBuilderCleanAndCheck:
    def test_clean_removes_build_and_output(self, tmp_workspace):
        (tmp_workspace / "build" / "dummy").write_text("x")
        (tmp_workspace / "output" / "dummy").write_text("y")
        builder = HostBuilder(workspace_root=tmp_workspace)
        builder.clean()
        assert not (tmp_workspace / "build").exists()
        assert not (tmp_workspace / "output").exists()

    def test_clean_output_only_preserves_cache(self, tmp_workspace):
        (tmp_workspace / "build" / "sdk-cache" / "sdk.tar.zst").write_text("sdk")
        (tmp_workspace / "output" / "fw.bin").write_text("fw")
        builder = HostBuilder(workspace_root=tmp_workspace)
        builder.clean(output=True)
        assert (tmp_workspace / "build" / "sdk-cache" / "sdk.tar.zst").exists()
        assert not (tmp_workspace / "output").exists()

    def test_clean_cache_only_preserves_output(self, tmp_workspace):
        (tmp_workspace / "build" / "sdk-cache" / "sdk.tar.zst").write_text("sdk")
        (tmp_workspace / "output" / "fw.bin").write_text("fw")
        builder = HostBuilder(workspace_root=tmp_workspace)
        builder.clean(cache=True)
        assert not (tmp_workspace / "build").exists()
        assert (tmp_workspace / "output" / "fw.bin").exists()

    def test_check_validates_layer_existence(self, tmp_workspace):
        cfg = tmp_workspace / "configs" / "bad.yaml"
        cfg.write_text(
            "target: x86\narch: '64'\nimage_profile: generic\nlayers:\n  - layers/missing\nprofiles:\n  demo:\n"
        )
        builder = HostBuilder(workspace_root=tmp_workspace)
        with pytest.raises(ValueError, match="does not exist"):
            builder.check(cfg)


# -- build & docker execution -------------------------------------------------


class TestHostBuilderBuild:
    def test_build_constructs_proper_docker_command_and_json_spec(self, tmp_workspace, sample_build_config):
        builder = HostBuilder(workspace_root=tmp_workspace)

        with (
            patch.object(builder, "check", return_value=sample_build_config),
            patch.object(builder.sdk_manager, "fetch_sdk", return_value="tarball.tar.zst"),
            patch.object(builder, "download_extra_packages"),
            patch("subprocess.run") as mock_run,
        ):
            builder.build(config_file="config.yaml", profile_arg="demo")

            assert mock_run.call_count == 2

            build_cmd = mock_run.call_args_list[0].args[0]
            assert build_cmd[:3] == ["docker", "build", "-t"]
            assert DOCKER_IMAGE in build_cmd

            run_call = mock_run.call_args_list[1]
            cmd = run_call.args[0]
            assert cmd[:5] == ["docker", "run", "--rm", "--init", "-i"]
            assert DOCKER_IMAGE in cmd
            assert "openwrt_builder.internal" in cmd
            assert "--spec" in cmd
            assert "-" in cmd

            spec = json.loads(run_call.kwargs["input"].decode("utf-8"))
            assert spec["profile"] == "demo"
            assert spec["tarball_name"] == "tarball.tar.zst"
            assert spec["layers"] == ["layers/example", "layers/demo"]
            assert spec["firmware_dir"] == "/app/output/demo/demo"

    def test_invalid_profile_fails_fast_before_docker_or_network(self, tmp_workspace, sample_build_config):
        builder = HostBuilder(workspace_root=tmp_workspace)

        with (
            patch.object(builder, "check", return_value=sample_build_config),
            patch.object(builder.sdk_manager, "fetch_sdk") as mock_sdk,
            patch("subprocess.run") as mock_run,
            pytest.raises(ValueError, match="Profile 'nonexistent' not found"),
        ):
            builder.build(config_file="config.yaml", profile_arg="nonexistent")

        mock_sdk.assert_not_called()
        mock_run.assert_not_called()

    def test_dry_run_prints_plan_without_executing(self, tmp_workspace, sample_build_config):
        console = Console(record=True, width=120)
        builder = HostBuilder(workspace_root=tmp_workspace, console=console)

        with (
            patch.object(builder, "check", return_value=sample_build_config),
            patch.object(builder.sdk_manager, "fetch_sdk") as mock_sdk,
            patch("subprocess.run") as mock_run,
        ):
            builder.build(config_file="config.yaml", profile_arg=None, dry_run=True)

        mock_sdk.assert_not_called()
        mock_run.assert_not_called()
        output = console.export_text()
        assert "Dry-Run Execution Plan" in output
        assert "demo" in output
        assert "demo2" in output
        assert "layers/example" in output
        assert "docker run" in output

    def test_parallel_build_executes_all_profiles(self, tmp_workspace, sample_build_config):
        builder = HostBuilder(workspace_root=tmp_workspace)

        with (
            patch.object(builder, "check", return_value=sample_build_config),
            patch.object(builder.sdk_manager, "fetch_sdk", return_value="tarball.tar.zst"),
            patch.object(builder, "download_extra_packages"),
            patch.object(builder, "_prepare"),
            patch.object(builder, "_build_profile") as mock_profile,
        ):
            builder.build(config_file="config.yaml", profile_arg=None, parallel=True)

        assert mock_profile.call_count == 2
        built_profiles = {call.args[1] for call in mock_profile.call_args_list}
        assert built_profiles == {"demo", "demo2"}

    def test_jobs_implies_parallel_and_caps_workers(self, tmp_workspace, sample_build_config):
        builder = HostBuilder(workspace_root=tmp_workspace)

        with (
            patch.object(builder, "check", return_value=sample_build_config),
            patch.object(builder.sdk_manager, "fetch_sdk", return_value="tarball.tar.zst"),
            patch.object(builder, "download_extra_packages"),
            patch.object(builder, "_prepare"),
            patch.object(builder, "_build_profile") as mock_profile,
        ):
            builder.build(config_file="config.yaml", profile_arg=None, jobs=2)

        assert mock_profile.call_count == 2

    def test_invalid_jobs_raises_value_error(self, tmp_workspace, sample_build_config):
        builder = HostBuilder(workspace_root=tmp_workspace)
        with pytest.raises(ValueError, match="--jobs must be a positive integer"):
            builder.build(config_file="config.yaml", profile_arg=None, jobs=0)

    def test_build_failure_logs_last_lines(self, tmp_workspace, sample_build_config):
        builder = HostBuilder(workspace_root=tmp_workspace)

        fw_dir = tmp_workspace / "output" / "demo" / "demo"
        log_file = fw_dir / "build.log"
        log_lines = [f"line {i}" for i in range(25)]

        error = subprocess.CalledProcessError(returncode=2, cmd=["docker", "run"])

        def write_log_and_fail(*args, **kwargs):
            fw_dir.mkdir(parents=True, exist_ok=True)
            log_file.write_text("\n".join(log_lines))
            raise error

        with (
            patch.object(builder, "check", return_value=sample_build_config),
            patch.object(builder.sdk_manager, "fetch_sdk", return_value="tarball.tar.zst"),
            patch.object(builder, "download_extra_packages"),
            patch.object(builder, "_prepare"),
            patch("subprocess.run", side_effect=write_log_and_fail),
            patch("logging.Logger.error") as mock_log_err,
        ):
            with pytest.raises(BuildError, match="Docker execution failed for profile 'demo': exit code 2"):
                builder.build(config_file="config.yaml", profile_arg="demo")

            mock_log_err.assert_any_call("Last 20 lines of build.log for 'demo':")
            for i in range(5, 25):
                mock_log_err.assert_any_call(f"  line {i}")

    def test_parallel_build_failure_raises_build_error(self, tmp_workspace, sample_build_config):
        builder = HostBuilder(workspace_root=tmp_workspace)

        def fail_one(_config, pname, _tarball, _extra):
            if pname == "demo2":
                raise BuildError("Docker execution failed for profile 'demo2': exit code 1")

        with (
            patch.object(builder, "check", return_value=sample_build_config),
            patch.object(builder.sdk_manager, "fetch_sdk", return_value="tarball.tar.zst"),
            patch.object(builder, "download_extra_packages"),
            patch.object(builder, "_prepare"),
            patch.object(builder, "_build_profile", side_effect=fail_one),
            pytest.raises(BuildError, match=r"Build failed for profile\(s\): demo2"),
        ):
            builder.build(config_file="config.yaml", profile_arg=None, parallel=True)
