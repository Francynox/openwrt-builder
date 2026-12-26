from __future__ import annotations

import concurrent.futures
import logging
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from types import TracebackType

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from openwrt_builder.config import (
    BuildConfig,
    extract_url_filename,
    resolve_local_extra_packages,
    validate_path_safety,
)
from openwrt_builder.internal import BuildError
from openwrt_builder.sdk import SdkManager

logger = logging.getLogger(__name__)

DOCKER_IMAGE = "openwrt-builder:latest"


class HostBuilder:
    def __init__(self, workspace_root: str | Path | None = None, console: Console | None = None) -> None:
        self.builder_dir = Path(__file__).resolve().parent
        self.root = Path(workspace_root).resolve() if workspace_root else Path.cwd().resolve()
        self.console = console or Console()

        self.build_dir = self.root / "build"
        self.output_dir = self.root / "output"

        self.sdk_manager = SdkManager(workspace_root=self.root, console=self.console)

    def close(self) -> None:
        self.sdk_manager.close()

    def __enter__(self) -> HostBuilder:
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc_val: BaseException | None,
        _exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    # -- Filesystem & network helpers ------------------------------------------

    def _reset_dir(self, path: Path, description: str) -> None:
        validate_path_safety(path, self.root, description)
        shutil.rmtree(path, ignore_errors=True)
        path.mkdir(parents=True, exist_ok=True)

    def download_extra_packages(self, extra_pkgs_dir: Path, extra_packages: list[str] | None) -> None:
        self._reset_dir(extra_pkgs_dir, "Extra packages directory")

        if not extra_packages:
            return

        for item in extra_packages:
            if item.startswith("https://"):
                name = extract_url_filename(item)
                logger.info(f"Downloading extra package: {item}")
                self.sdk_manager.download_file(item, extra_pkgs_dir / name)
            else:
                for f in resolve_local_extra_packages(item, self.root):
                    logger.info(f"Copying extra package: {f}")
                    shutil.copy2(f, extra_pkgs_dir)

    # -- Build commands --------------------------------------------------------

    def clean(self, *, output: bool = False, cache: bool = False) -> None:
        clean_cache = cache or not output
        clean_output = output or not cache
        if clean_cache:
            validate_path_safety(self.build_dir, self.root, "Build directory")
            shutil.rmtree(self.build_dir, ignore_errors=True)
        if clean_output:
            validate_path_safety(self.output_dir, self.root, "Output directory")
            shutil.rmtree(self.output_dir, ignore_errors=True)
        cleaned = [name for name, enabled in (("cache", clean_cache), ("output", clean_output)) if enabled]
        logger.info(f"Clean complete ({', '.join(cleaned)} removed).")

    def check(self, config_file: str | Path) -> BuildConfig:
        config = BuildConfig.from_file(config_file, self.root, check_exists=True)
        logger.info("Config valid.")
        return config

    def _prepare(self) -> None:
        cmd = ["docker", "build", "-t", DOCKER_IMAGE, str(self.builder_dir)]
        logger.info(f"Building Docker image ({DOCKER_IMAGE})...")
        logger.debug(f"Running: {shlex.join(cmd)}")
        subprocess.run(cmd, check=True)

    def _build_docker_run_cmd(self) -> list[str]:
        cmd = [
            "docker",
            "run",
            "--rm",
            "--init",
            "-i",
            "-v",
            f"{self.root.as_posix()}:/app",
            "-v",
            f"{self.builder_dir.as_posix()}:/opt/openwrt_builder:ro",
            "-w",
            "/app",
        ]

        if os.name == "posix":
            cmd.extend(["--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp"])

        cmd.extend(
            [
                DOCKER_IMAGE,
                "python3",
                "-m",
                "openwrt_builder.internal",
                "--spec",
                "-",
            ]
        )

        if logger.isEnabledFor(logging.DEBUG):
            cmd.append("--verbose")
        elif logger.getEffectiveLevel() >= logging.WARNING:
            cmd.append("--quiet")

        return cmd

    def _print_dry_run_plan(self, config: BuildConfig, targets: list[str], extra_pkgs_dir: Path) -> None:
        partsize = config.effective_partition_size
        summary_lines = [
            f"[bold]Name:[/bold]           {config.name}",
            f"[bold]Target / Arch:[/bold]  {config.target}/{config.arch}",
            f"[bold]Version:[/bold]        {config.version}",
            f"[bold]Image Profile:[/bold]  {config.image_profile}",
            f"[bold]Image Tag:[/bold]      {config.image_tag or '-'}",
            f"[bold]QEMU:[/bold]           {config.qemu}",
            "[bold]Partition Size:[/bold] "
            + (f"kernel={partsize.kernel}MB, root={partsize.root}MB" if partsize is not None else "default"),
            f"[bold]Packages:[/bold]       {len(config.packages)} ({', '.join(config.packages) or 'none'})",
            f"[bold]Extra Packages:[/bold] {len(config.extra_packages)} -> {extra_pkgs_dir.relative_to(self.root)}",
        ]
        self.console.print(Panel("\n".join(summary_lines), title="Dry-Run Execution Plan", border_style="cyan"))

        table = Table(title="Target Profiles", show_lines=True)
        table.add_column("Profile", style="bold green")
        table.add_column("Layers")
        table.add_column("Permissions")
        table.add_column("Output Directory")

        for pname in targets:
            layers = config.get_combined_layers(pname)
            perms = config.get_combined_permissions(pname)
            fw_dir = (self.output_dir / config.name / pname).relative_to(self.root)
            table.add_row(
                pname,
                "\n".join(layers) if layers else "-",
                "\n".join(f"{r.mode} {r.path}" for r in perms) if perms else "-",
                fw_dir.as_posix(),
            )

        self.console.print(table)
        self.console.print(f"[dim]Docker command: {shlex.join(self._build_docker_run_cmd())}[/dim]")

    def _build_profile(
        self,
        config: BuildConfig,
        pname: str,
        tarball_name: str,
        extra_pkgs_dir: Path,
    ) -> None:
        logger.info(f"=== Processing Profile: {pname} ===")

        fw_dir = self.output_dir / config.name / pname
        self._reset_dir(fw_dir, f"Firmware output directory for '{pname}'")

        fw_posix = fw_dir.relative_to(self.root).as_posix()
        extra_posix = extra_pkgs_dir.relative_to(self.root).as_posix()
        spec = config.to_job_spec(
            profile_name=pname,
            tarball_name=tarball_name,
            firmware_dir=f"/app/{fw_posix}",
            extra_packages_dir=f"/app/{extra_posix}",
        )
        spec_bytes = spec.to_json().encode("utf-8")

        cmd = self._build_docker_run_cmd()
        logger.debug(f"Running: {shlex.join(cmd)}")

        try:
            subprocess.run(cmd, input=spec_bytes, check=True, timeout=7200)
        except subprocess.TimeoutExpired as e:
            raise BuildError(f"Docker build timed out after 7200s for profile '{pname}'") from e
        except subprocess.CalledProcessError as e:
            log_file = fw_dir / "build.log"
            if log_file.exists():
                try:
                    content = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
                    logger.error(f"Last 20 lines of build.log for '{pname}':")
                    for line in content[-20:]:
                        logger.error(f"  {line}")
                except OSError as log_err:
                    logger.warning(f"Could not read build log: {log_err}")
            raise BuildError(f"Docker execution failed for profile '{pname}': exit code {e.returncode}") from e

    def build(
        self,
        config_file: str | Path,
        profile_arg: str | None,
        dry_run: bool = False,
        parallel: bool = False,
        verify: bool = True,
        jobs: int | None = None,
    ) -> None:
        if jobs is not None and jobs < 1:
            raise ValueError(f"--jobs must be a positive integer, got {jobs}")

        config = self.check(config_file)

        if profile_arg is not None and profile_arg not in config.profiles:
            available = ", ".join(config.profiles)
            raise ValueError(f"Profile '{profile_arg}' not found in config. Available profiles: {available}")

        targets = [profile_arg] if profile_arg else list(config.profiles.keys())
        extra_pkgs_dir = self.build_dir / "extra-packages" / config.name

        if dry_run:
            self._print_dry_run_plan(config, targets, extra_pkgs_dir)
            return

        logger.info(f"Target profiles: {targets}")
        self._prepare()

        tarball_name = self.sdk_manager.fetch_sdk(
            config.version,
            config.target,
            config.arch,
            verify=verify,
        )
        self.download_extra_packages(extra_pkgs_dir, config.extra_packages)

        if jobs is not None:
            max_workers = min(len(targets), jobs)
        elif parallel:
            max_workers = min(len(targets), os.cpu_count() or 4)
        else:
            max_workers = 1

        if max_workers > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {
                    executor.submit(self._build_profile, config, pname, tarball_name, extra_pkgs_dir): pname
                    for pname in targets
                }
                failed_profiles: list[str] = []
                for future in concurrent.futures.as_completed(futures):
                    pname = futures[future]
                    try:
                        future.result()
                    except Exception as e:
                        logger.error(str(e))
                        failed_profiles.append(pname)
                if failed_profiles:
                    raise BuildError(f"Build failed for profile(s): {', '.join(sorted(failed_profiles))}")
        else:
            for pname in targets:
                self._build_profile(config, pname, tarball_name, extra_pkgs_dir)
