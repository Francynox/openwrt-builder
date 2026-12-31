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
from rich.markup import escape as escape_markup
from rich.panel import Panel
from rich.table import Table

from openwrt_builder.config import (
    BuildConfig,
    extract_url_filename,
    resolve_local_extra_packages,
    validate_mirror_url,
    validate_path_safety,
)
from openwrt_builder.internal import DEFAULT_MIRROR, PKG_CACHE_RELPATH, BuildError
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

    def clean(self, *, output: bool = False, cache: bool = False, pkg_cache: bool = False) -> None:
        any_selected = output or cache or pkg_cache
        clean_cache = cache or not any_selected
        clean_output = output or not any_selected
        clean_pkg_cache = pkg_cache and not clean_cache
        if clean_cache:
            validate_path_safety(self.build_dir, self.root, "Build directory")
            shutil.rmtree(self.build_dir, ignore_errors=True)
        elif clean_pkg_cache:
            pkg_cache_root = self.root / PKG_CACHE_RELPATH
            validate_path_safety(pkg_cache_root, self.root, "Package cache directory")
            shutil.rmtree(pkg_cache_root, ignore_errors=True)
        if clean_output:
            validate_path_safety(self.output_dir, self.root, "Output directory")
            shutil.rmtree(self.output_dir, ignore_errors=True)
        cleaned = [
            name
            for name, enabled in (
                ("cache", clean_cache),
                ("pkg-cache", clean_pkg_cache),
                ("output", clean_output),
            )
            if enabled
        ]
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

    def _resolve_pkg_cache_dir(self, config: BuildConfig, resolved_version: str | None = None) -> Path:
        version = resolved_version or config.version
        return self.root / PKG_CACHE_RELPATH / f"{version}-{config.target}-{config.arch}"

    @staticmethod
    def _has_cached_packages(pkg_cache_dir: Path) -> bool:
        if not pkg_cache_dir.is_dir():
            return False
        for item in pkg_cache_dir.rglob("*"):
            if not item.is_file() or item.is_symlink():
                continue
            rel = item.relative_to(pkg_cache_dir)
            if any(part.startswith(".") for part in rel.parts) or item.name.endswith(".part"):
                continue
            return True
        return False

    def _print_dry_run_plan(
        self,
        config: BuildConfig,
        targets: list[str],
        extra_pkgs_dir: Path,
        *,
        effective_mirror: str,
        use_cache: bool,
    ) -> None:
        partsize = config.effective_partition_size
        if not use_cache:
            pkg_cache_label = "disabled"
        elif config.version == "snapshot":
            pkg_cache_label = "disabled (snapshot)"
        elif config.version == "latest":
            pkg_cache_label = (
                f"{(PKG_CACHE_RELPATH / f'<latest>-{config.target}-{config.arch}').as_posix()} "
                "(version resolved at build time)"
            )
        else:
            pkg_cache_label = self._resolve_pkg_cache_dir(config).relative_to(self.root).as_posix()
        packages_summary = escape_markup(", ".join(config.packages) or "none")
        extra_pkgs_rel = escape_markup(extra_pkgs_dir.relative_to(self.root).as_posix())
        summary_lines = [
            f"[bold]Name:[/bold]           {escape_markup(config.name)}",
            f"[bold]Target / Arch:[/bold]  {escape_markup(config.target)}/{escape_markup(config.arch)}",
            f"[bold]Version:[/bold]        {escape_markup(config.version)}",
            f"[bold]Mirror:[/bold]         {escape_markup(effective_mirror)}",
            f"[bold]Image Profile:[/bold]  {escape_markup(config.image_profile)}",
            f"[bold]Image Tag:[/bold]      {escape_markup(config.image_tag or '-')}",
            f"[bold]Package Cache:[/bold]  {escape_markup(pkg_cache_label)}",
            f"[bold]QEMU:[/bold]           {config.qemu}",
            "[bold]Partition Size:[/bold] "
            + (f"kernel={partsize.kernel}MB, root={partsize.root}MB" if partsize is not None else "default"),
            f"[bold]Packages:[/bold]       {len(config.packages)} ({packages_summary})",
            f"[bold]Extra Packages:[/bold] {len(config.extra_packages)} -> {extra_pkgs_rel}",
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
                escape_markup(pname),
                escape_markup("\n".join(layers)) if layers else "-",
                escape_markup("\n".join(f"{r.mode} {r.path}" for r in perms)) if perms else "-",
                escape_markup(fw_dir.as_posix()),
            )

        self.console.print(table)
        docker_cmd = escape_markup(shlex.join(self._build_docker_run_cmd()))
        self.console.print(f"[dim]Docker command: {docker_cmd}[/dim]")

    def _build_profile(
        self,
        config: BuildConfig,
        pname: str,
        tarball_name: str,
        extra_pkgs_dir: Path,
        *,
        mirror: str = DEFAULT_MIRROR,
        pkg_cache_dir: Path | None = None,
    ) -> None:
        logger.info(f"=== Processing Profile: {pname} ===")

        fw_dir = self.output_dir / config.name / pname
        self._reset_dir(fw_dir, f"Firmware output directory for '{pname}'")

        fw_posix = fw_dir.relative_to(self.root).as_posix()
        extra_posix = extra_pkgs_dir.relative_to(self.root).as_posix()
        pkg_cache_container = (
            f"/app/{pkg_cache_dir.relative_to(self.root).as_posix()}" if pkg_cache_dir is not None else None
        )
        spec = config.to_job_spec(
            profile_name=pname,
            tarball_name=tarball_name,
            firmware_dir=f"/app/{fw_posix}",
            extra_packages_dir=f"/app/{extra_posix}",
            mirror=mirror,
            pkg_cache_dir=pkg_cache_container,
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
        profile_arg: str | None = None,
        *,
        dry_run: bool = False,
        parallel: bool = False,
        verify: bool = True,
        jobs: int | None = None,
        mirror: str | None = None,
        use_cache: bool = True,
    ) -> None:
        if jobs is not None and jobs < 1:
            raise ValueError(f"--jobs must be a positive integer, got {jobs}")

        cli_mirror = validate_mirror_url(mirror) if mirror is not None else None
        config = self.check(config_file)
        effective_mirror = cli_mirror or config.mirror or DEFAULT_MIRROR

        if profile_arg is not None and profile_arg not in config.profiles:
            available = ", ".join(config.profiles)
            raise ValueError(f"Profile '{profile_arg}' not found in config. Available profiles: {available}")

        targets = [profile_arg] if profile_arg else list(config.profiles.keys())
        extra_pkgs_dir = self.build_dir / "extra-packages" / config.name

        if dry_run:
            self._print_dry_run_plan(
                config,
                targets,
                extra_pkgs_dir,
                effective_mirror=effective_mirror,
                use_cache=use_cache,
            )
            return

        logger.info(f"Target profiles: {targets}")
        if effective_mirror != DEFAULT_MIRROR:
            logger.info(f"Using OpenWrt mirror: {effective_mirror}")
        self._prepare()

        sdk = self.sdk_manager.fetch_sdk(
            config.version,
            config.target,
            config.arch,
            verify=verify,
            mirror=effective_mirror,
        )
        self.download_extra_packages(extra_pkgs_dir, config.extra_packages)

        pkg_cache_dir: Path | None = None
        if use_cache and sdk.version == "snapshot":
            logger.info("Skipping persistent package cache for snapshot build.")
        elif use_cache:
            pkg_cache_dir = self._resolve_pkg_cache_dir(config, sdk.version)
            validate_path_safety(pkg_cache_dir, self.root, "Package cache directory")
            pkg_cache_dir.mkdir(parents=True, exist_ok=True)

        if jobs is not None:
            max_workers = min(len(targets), jobs)
        elif parallel:
            max_workers = min(len(targets), os.cpu_count() or 4)
        else:
            max_workers = 1

        if max_workers > 1:
            failed_profiles: list[str] = []
            remaining_targets = targets
            if pkg_cache_dir is not None and not self._has_cached_packages(pkg_cache_dir):
                first_profile = targets[0]
                remaining_targets = targets[1:]
                logger.info(
                    f"Package cache is empty; building '{first_profile}' first to warm cache "
                    f"before parallelizing {len(remaining_targets)} remaining profile(s)."
                )
                try:
                    self._build_profile(
                        config,
                        first_profile,
                        sdk.tarball_name,
                        extra_pkgs_dir,
                        mirror=effective_mirror,
                        pkg_cache_dir=pkg_cache_dir,
                    )
                except Exception as e:
                    logger.error(str(e))
                    failed_profiles.append(first_profile)

            if remaining_targets:
                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=min(len(remaining_targets), max_workers)
                ) as executor:
                    futures = {
                        executor.submit(
                            self._build_profile,
                            config,
                            pname,
                            sdk.tarball_name,
                            extra_pkgs_dir,
                            mirror=effective_mirror,
                            pkg_cache_dir=pkg_cache_dir,
                        ): pname
                        for pname in remaining_targets
                    }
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
                self._build_profile(
                    config,
                    pname,
                    sdk.tarball_name,
                    extra_pkgs_dir,
                    mirror=effective_mirror,
                    pkg_cache_dir=pkg_cache_dir,
                )
