"""Tests for openwrt_builder.cli — argument parsing, exit codes, and error formatting."""

from __future__ import annotations

import importlib.metadata
import json
import subprocess
from unittest.mock import patch

import pytest

from openwrt_builder.cli import main
from openwrt_builder.internal import BuildError


class TestCli:
    def test_version_flag(self, capsys):
        with pytest.raises(SystemExit) as exc:
            main(["--version"])
        assert exc.value.code == 0
        assert importlib.metadata.version("openwrt-builder") in capsys.readouterr().out

    def test_verbose_and_quiet_mutually_exclusive(self):
        with pytest.raises(SystemExit) as exc:
            main(["-v", "-q", "clean"])
        assert exc.value.code == 2

    def test_check_valid_config_returns_0(self, tmp_workspace):
        cfg = tmp_workspace / "configs" / "ok.yaml"
        cfg.write_text(
            "target: x86\narch: '64'\nimage_profile: generic\nlayers:\n  - layers/example\nprofiles:\n  demo:\n"
        )
        assert main(["--workspace", str(tmp_workspace), "check", "--config", str(cfg)]) == 0

    def test_check_invalid_pydantic_config_returns_1(self, tmp_workspace):
        cfg = tmp_workspace / "configs" / "bad.yaml"
        cfg.write_text("target: x86\nunknown_key: 123\n")
        assert main(["--workspace", str(tmp_workspace), "check", "--config", str(cfg)]) == 1

    def test_clean_returns_0(self, tmp_workspace):
        assert main(["--workspace", str(tmp_workspace), "clean"]) == 0
        assert not (tmp_workspace / "build").exists()

    def test_clean_selective_output_keeps_cache(self, tmp_workspace):
        (tmp_workspace / "build" / "sdk-cache" / "sdk.tar.zst").write_text("sdk")
        (tmp_workspace / "output" / "fw.bin").write_text("fw")
        assert main(["--workspace", str(tmp_workspace), "clean", "--output"]) == 0
        assert (tmp_workspace / "build" / "sdk-cache" / "sdk.tar.zst").exists()
        assert not (tmp_workspace / "output").exists()

    def test_clean_selective_pkg_cache_keeps_sdk_and_output(self, tmp_workspace):
        (tmp_workspace / "build" / "sdk-cache" / "sdk.tar.zst").write_text("sdk")
        pkg_dir = tmp_workspace / "build" / "pkg-cache" / "25.12.5-x86-64"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "curl.apk").write_bytes(b"pkg")
        (tmp_workspace / "output" / "fw.bin").write_text("fw")
        assert main(["--workspace", str(tmp_workspace), "clean", "--pkg-cache"]) == 0
        assert not (tmp_workspace / "build" / "pkg-cache").exists()
        assert (tmp_workspace / "build" / "sdk-cache" / "sdk.tar.zst").exists()
        assert (tmp_workspace / "output" / "fw.bin").exists()

    def test_schema_outputs_valid_json_to_stdout(self, capsys):
        assert main(["schema"]) == 0
        parsed = json.loads(capsys.readouterr().out)
        assert parsed["title"] == "OpenWrt Builder Configuration"

    def test_schema_writes_to_file(self, tmp_path):
        out_file = tmp_path / "schemas" / "openwrt.schema.json"
        assert main(["schema", "--output", str(out_file)]) == 0
        parsed = json.loads(out_file.read_text(encoding="utf-8"))
        assert "properties" in parsed

    def test_build_invalid_jobs_returns_1(self, tmp_workspace):
        cfg = tmp_workspace / "configs" / "ok.yaml"
        cfg.write_text("target: x86\narch: '64'\nimage_profile: generic\nprofiles:\n  demo:\n")
        assert main(["--workspace", str(tmp_workspace), "build", "--config", str(cfg), "-j", "0"]) == 1

    def test_build_dry_run_returns_0(self, tmp_workspace):
        cfg = tmp_workspace / "configs" / "ok.yaml"
        cfg.write_text(
            "target: x86\narch: '64'\nimage_profile: generic\nlayers:\n  - layers/example\nprofiles:\n  demo:\n"
        )
        assert main(["--workspace", str(tmp_workspace), "build", "--config", str(cfg), "--dry-run"]) == 0

    def test_build_passes_mirror_and_no_cache_flags(self, tmp_workspace):
        cfg = tmp_workspace / "configs" / "ok.yaml"
        cfg.write_text("target: x86\narch: '64'\nimage_profile: generic\nprofiles:\n  demo:\n")
        with patch("openwrt_builder.cli.HostBuilder.build") as mock_build:
            assert (
                main(
                    [
                        "--workspace",
                        str(tmp_workspace),
                        "build",
                        "--config",
                        str(cfg),
                        "--mirror",
                        "https://openwrt.mirror.garr.it/openwrt",
                        "--no-cache",
                    ]
                )
                == 0
            )
            mock_build.assert_called_once_with(
                str(cfg),
                None,
                dry_run=False,
                parallel=False,
                verify=True,
                jobs=None,
                mirror="https://openwrt.mirror.garr.it/openwrt",
                use_cache=False,
            )

    def test_build_invalid_mirror_returns_1(self, tmp_workspace):
        cfg = tmp_workspace / "configs" / "ok.yaml"
        cfg.write_text("target: x86\narch: '64'\nimage_profile: generic\nprofiles:\n  demo:\n")
        assert (
            main(
                [
                    "--workspace",
                    str(tmp_workspace),
                    "build",
                    "--config",
                    str(cfg),
                    "--mirror",
                    "http://insecure.example.com/openwrt",
                    "--dry-run",
                ]
            )
            == 1
        )

    def test_called_process_error_handles_string_and_list_cmd(self, tmp_workspace):
        with (
            patch(
                "openwrt_builder.cli.HostBuilder.clean",
                side_effect=subprocess.CalledProcessError(returncode=1, cmd="docker build ."),
            ),
            patch("openwrt_builder.cli.logger.error") as mock_err,
        ):
            assert main(["--workspace", str(tmp_workspace), "clean"]) == 1
            assert "docker build ." in mock_err.call_args.args[0]

    def test_build_error_logged_once_and_returns_1(self, tmp_workspace):
        with (
            patch(
                "openwrt_builder.cli.HostBuilder.clean",
                side_effect=BuildError("Docker execution failed for profile 'demo': exit code 2"),
            ),
            patch("openwrt_builder.cli.logger.error") as mock_err,
        ):
            assert main(["--workspace", str(tmp_workspace), "clean"]) == 1
            mock_err.assert_called_once_with("Docker execution failed for profile 'demo': exit code 2")

    def test_keyboard_interrupt_returns_130(self, tmp_workspace):
        with patch("openwrt_builder.cli.HostBuilder.clean", side_effect=KeyboardInterrupt):
            assert main(["--workspace", str(tmp_workspace), "clean"]) == 130
