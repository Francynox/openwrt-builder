#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MIRROR = "https://downloads.openwrt.org"
EXTRA_PACKAGE_SUFFIXES = (".apk", ".ipk")
SDK_CACHE_RELPATH = Path("build") / "sdk-cache"
PKG_CACHE_RELPATH = Path("build") / "pkg-cache"
REPOSITORY_FILES = ("repositories", "repositories.conf")
_CACHE_LOCK_FILENAME = ".lock"
_CACHE_TMP_PREFIX = ".tmp."


class BuildError(Exception):
    pass


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class BuildSpec:
    target: str
    profile: str
    image_profile: str
    tarball_name: str
    firmware_dir: str
    image_tag: str | None = None
    extra_packages_dir: str | None = None
    mirror: str | None = None
    pkg_cache_dir: str | None = None
    packages: list[str] = field(default_factory=list)
    layers: list[str] = field(default_factory=list)
    permissions: list[dict[str, str]] = field(default_factory=list)
    qemu: bool = False
    partition_size: dict[str, int] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BuildSpec:
        try:
            spec = cls(**data)
        except TypeError as e:
            raise ConfigError(f"Invalid build spec: {e}") from e
        if missing := [
            f for f in ("target", "profile", "image_profile", "tarball_name", "firmware_dir") if not getattr(spec, f)
        ]:
            raise ConfigError(f"Build spec missing required fields: {', '.join(missing)}")
        return spec

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> BuildSpec:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ConfigError(f"Invalid build spec JSON: {e}") from e
        if not isinstance(data, dict):
            raise ConfigError("Build spec must be a JSON object")
        return cls.from_dict(data)


def load_spec(spec_source: str) -> BuildSpec:
    try:
        raw = sys.stdin.read() if spec_source == "-" else Path(spec_source).read_text(encoding="utf-8")
    except OSError as e:
        raise ConfigError(f"Failed to load build spec '{spec_source}': {e}") from e
    try:
        return BuildSpec.from_json(raw)
    except ConfigError as e:
        raise ConfigError(f"Failed to load build spec '{spec_source}': {e}") from e


def _set_kconfig_int(content: str, key: str, value: int) -> str:
    pattern = re.compile(rf"^(?:{re.escape(key)}=.*|# {re.escape(key)} is not set)$", re.MULTILINE)
    replacement = f"{key}={value}"
    updated, count = pattern.subn(replacement, content)
    if count == 0:
        if updated and not updated.endswith("\n"):
            updated += "\n"
        updated += f"{replacement}\n"
    return updated


class InternalBuilder:
    def __init__(self, firmware_output_dir: str | Path, workspace_root: str | Path | None = None) -> None:
        self.workspace_root = Path(workspace_root).resolve() if workspace_root else Path("/app")
        self.firmware_output_dir = Path(firmware_output_dir).resolve()
        self.sdk_cache_dir = self.workspace_root / SDK_CACHE_RELPATH

    def extract_sdk(self, sdk_dir: Path, tarball_name: str) -> Path:
        archive_path = self.sdk_cache_dir / tarball_name
        if not archive_path.exists():
            raise BuildError(f"Expected cached SDK archive missing inside container: {archive_path}")

        sdk_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"Extracting SDK archive '{tarball_name}'...")
        subprocess.run(["tar", "-xf", str(archive_path), "-C", str(sdk_dir), "--strip-components=1"], check=True)
        return sdk_dir

    @staticmethod
    def _inject_extra_packages(sdk_dir: Path, extra_packages_dir: str | Path | None) -> None:
        if not extra_packages_dir:
            return
        extra_pkgs_src = Path(extra_packages_dir)
        if not extra_pkgs_src.is_dir():
            return

        sdk_pkgs_dir = sdk_dir / "packages"
        sdk_pkgs_dir.mkdir(parents=True, exist_ok=True)
        for f in sorted(extra_pkgs_src.iterdir()):
            if f.is_file() and f.suffix in EXTRA_PACKAGE_SUFFIXES:
                logger.info(f"Injecting extra package: {f.name}")
                shutil.copy2(f, sdk_pkgs_dir)
            elif f.is_file():
                logger.warning(f"Skipping unsupported extra package file: {f.name}")

    @staticmethod
    def _remove_path(path: Path) -> None:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)

    @classmethod
    def _merge_layer(cls, src: Path, dst: Path) -> None:
        """Recursively merge src directory into dst, cleanly replacing conflicting files/symlinks."""
        dst.mkdir(parents=True, exist_ok=True)
        for item in src.iterdir():
            target = dst / item.name
            if item.is_symlink():
                cls._remove_path(target)
                os.symlink(os.readlink(item), target)
            elif item.is_dir():
                if target.is_symlink() or target.is_file():
                    target.unlink()
                cls._merge_layer(item, target)
            else:
                cls._remove_path(target)
                shutil.copy2(item, target)

    def _validate_symlinks(self, layer_path: Path) -> None:
        """Verify relative symlinks in a layer do not escape the workspace root."""
        resolved_workspace = self.workspace_root.resolve()
        for p in layer_path.rglob("*"):
            if not p.is_symlink():
                continue

            target = os.readlink(p)
            if os.path.isabs(target):
                continue

            resolved_target = (p.parent / target).resolve()
            try:
                resolved_target.relative_to(resolved_workspace)
            except ValueError as e:
                raise ConfigError(f"Symlink escapes workspace root: {p} -> {target}") from e

    def _merge_layers(self, inject_dir: Path, layers: list[str]) -> None:
        for layer in layers:
            layer_path = self.workspace_root / layer
            if not layer_path.exists():
                raise ConfigError(f"Layer path not found: {layer_path}")
            if not layer_path.is_dir():
                raise ConfigError(f"Layer path is not a directory: {layer_path}")

            self._validate_symlinks(layer_path)
            logger.info(f"Merging layer contents: {layer}")
            self._merge_layer(layer_path, inject_dir)

    @staticmethod
    def convert_vm(bin_dir: Path, vm_format: str) -> None:
        vm_dir = bin_dir / "qemu"
        vm_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"Converting images to {vm_format}...")

        gz_files = sorted(bin_dir.glob("*.img.gz"))
        if not gz_files:
            raise BuildError(f"No raw disk images (*.img.gz) found in {bin_dir} for VM conversion.")

        for gz_file in gz_files:
            img_file = vm_dir / gz_file.stem
            try:
                with open(img_file, "wb") as f_out:
                    subprocess.run(["gunzip", "-c", str(gz_file)], stdout=f_out, check=True)

                output = vm_dir / f"{img_file.stem}.{vm_format}"
                subprocess.run(
                    ["qemu-img", "convert", "-f", "raw", "-O", vm_format, str(img_file), str(output)],
                    check=True,
                )
                logger.info(f"Created {output}")
            except subprocess.CalledProcessError as e:
                raise BuildError(f"Failed to convert VM image {gz_file.name}: exit code {e.returncode}") from e
            finally:
                img_file.unlink(missing_ok=True)

    @staticmethod
    def enforce_permissions(inject_dir: Path, custom_permissions: list[dict[str, str]] | None) -> None:
        logger.info("Normalizing container injection permissions (dirs=755, files=644)...")
        resolved_inject = inject_dir.resolve()
        for p in inject_dir.rglob("*"):
            if not p.is_symlink():
                p.chmod(0o755 if p.is_dir() else 0o644)

        for rule in custom_permissions or []:
            perm_path = rule["path"]
            target = inject_dir / perm_path
            if target.is_symlink():
                raise ConfigError(f"Cannot set permissions on symlink: {perm_path}")
            try:
                target.resolve().relative_to(resolved_inject)
            except ValueError as e:
                raise ConfigError(f"Permission target escapes inject directory: {perm_path}") from e
            if not target.exists():
                raise ConfigError(f"File for permission change not found: {perm_path}")

            mode = int(rule["mode"], 8)
            logger.info(f"Setting permission {oct(mode)} on {perm_path}")
            target.chmod(mode)

    @staticmethod
    def normalize_line_endings(directory: Path) -> None:
        logger.info("Normalizing CRLF line endings to LF for container scripts...")
        for p in directory.rglob("*"):
            if p.is_file() and not p.is_symlink():
                try:
                    with open(p, "rb") as f:
                        header = f.read(1024)
                        if b"\x00" in header:
                            continue
                        content = header + f.read()
                    if b"\r\n" in content:
                        p.write_bytes(content.replace(b"\r\n", b"\n"))
                except OSError as e:
                    logger.warning(f"Could not normalize line endings for {p}: {e}")

    @staticmethod
    def apply_patches(partition_size: dict[str, int] | None, sdk_dir: Path) -> None:
        if not partition_size:
            return

        config_file = sdk_dir / ".config"
        if not config_file.exists():
            raise BuildError(f"Default base configuration file missing at {config_file}; cannot apply partition sizes.")

        logger.info("Applying partition size patches to SDK config base...")
        content = config_file.read_text(encoding="utf-8")
        if "kernel" in partition_size:
            content = _set_kconfig_int(content, "CONFIG_TARGET_KERNEL_PARTSIZE", int(partition_size["kernel"]))
        if "root" in partition_size:
            content = _set_kconfig_int(content, "CONFIG_TARGET_ROOTFS_PARTSIZE", int(partition_size["root"]))
        config_file.write_text(content, encoding="utf-8")

    @staticmethod
    def apply_mirror(mirror: str | None, sdk_dir: Path) -> None:
        if not mirror:
            return
        normalized = mirror.rstrip("/")
        if normalized == DEFAULT_MIRROR:
            return

        rewritten = False
        for filename in REPOSITORY_FILES:
            repo_file = sdk_dir / filename
            if not repo_file.is_file():
                continue
            content = repo_file.read_text(encoding="utf-8")
            updated = content.replace(f"{DEFAULT_MIRROR}/", f"{normalized}/")
            if updated != content:
                logger.info(f"Rewriting repository URLs in {filename} to mirror: {normalized}")
                repo_file.write_text(updated, encoding="utf-8")
                rewritten = True

        if not rewritten:
            logger.warning(
                f"Mirror '{normalized}' configured, but no '{DEFAULT_MIRROR}/' URLs were found in "
                f"{', '.join(REPOSITORY_FILES)}; packages may still download from upstream."
            )

    @staticmethod
    @contextmanager
    def _cache_lock(cache_dir: Path, *, shared: bool = False) -> Generator[None, None, None]:
        import fcntl

        cache_dir.mkdir(parents=True, exist_ok=True)
        lock_path = cache_dir / _CACHE_LOCK_FILENAME
        lock_mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        with open(lock_path, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), lock_mode)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _is_ignored_cache_relpath(rel: Path) -> bool:
        return any(part.startswith(".") for part in rel.parts) or rel.name.endswith(".part")

    @staticmethod
    def _cleanup_stale_cache_temps(cache_dir: Path) -> None:
        for tmp_file in cache_dir.rglob(f"{_CACHE_TMP_PREFIX}*"):
            if tmp_file.is_file() and not tmp_file.is_symlink():
                with suppress(OSError):
                    tmp_file.unlink(missing_ok=True)

    @classmethod
    def _stage_pkg_cache(cls, cache_dir: Path, staged_dl_dir: Path) -> None:
        staged_dl_dir.mkdir(parents=True, exist_ok=True)
        if not cache_dir.is_dir():
            return

        copied = 0
        with cls._cache_lock(cache_dir, shared=True):
            for src in cache_dir.rglob("*"):
                if not src.is_file() or src.is_symlink():
                    continue
                rel = src.relative_to(cache_dir)
                if cls._is_ignored_cache_relpath(rel):
                    continue
                dst = staged_dl_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                copied += 1

        if copied:
            logger.info(f"Staged {copied} cached package/index file(s) from {cache_dir}")

    @classmethod
    def _sync_pkg_cache(cls, staged_dl_dir: Path, cache_dir: Path) -> None:
        if not staged_dl_dir.is_dir():
            return

        synced = 0
        with cls._cache_lock(cache_dir):
            cls._cleanup_stale_cache_temps(cache_dir)
            for src in staged_dl_dir.rglob("*"):
                if not src.is_file() or src.is_symlink():
                    continue
                rel = src.relative_to(staged_dl_dir)
                if cls._is_ignored_cache_relpath(rel):
                    continue
                try:
                    src_stat = src.stat()
                except OSError:
                    continue
                if src_stat.st_size == 0:
                    continue

                dst = cache_dir / rel
                if dst.is_file():
                    try:
                        dst_stat = dst.stat()
                        if dst_stat.st_size == src_stat.st_size and int(dst_stat.st_mtime) == int(src_stat.st_mtime):
                            continue
                    except OSError:
                        pass

                tmp_dst = dst.with_name(f"{_CACHE_TMP_PREFIX}{secrets.token_hex(6)}.{dst.name}")
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, tmp_dst)
                    os.replace(tmp_dst, dst)
                    synced += 1
                except OSError as e:
                    with suppress(OSError):
                        tmp_dst.unlink(missing_ok=True)
                    logger.warning(f"Failed to persist cache file {rel}: {e}")
                except BaseException:
                    with suppress(OSError):
                        tmp_dst.unlink(missing_ok=True)
                    raise

        if synced:
            logger.info(f"Persisted {synced} new/updated file(s) to package cache {cache_dir}")

    def _compile_image(self, sdk_dir: Path, inject_dir: Path, spec: BuildSpec) -> None:
        packages_str = " ".join(spec.packages)
        logger.info(f"Starting make image compilation for profile target: {spec.image_profile}")
        cmd = [
            "make",
            "image",
            f"PROFILE={spec.image_profile}",
            f"PACKAGES={packages_str}",
            f"FILES={inject_dir}",
            f"BIN_DIR={self.firmware_output_dir}",
        ]
        if spec.image_tag:
            cmd.append(f"EXTRA_IMAGE_NAME={spec.image_tag}")

        self.firmware_output_dir.mkdir(parents=True, exist_ok=True)
        log_file = self.firmware_output_dir / "build.log"
        logger.info(f"Compiling OpenWrt image. Logging to: {log_file}")

        with open(log_file, "w", encoding="utf-8") as f_log:
            subprocess.run(cmd, cwd=sdk_dir, stdout=f_log, stderr=f_log, check=True)

    def run(self, spec: BuildSpec) -> None:
        with tempfile.TemporaryDirectory(prefix=f"openwrt-{spec.profile}-") as tmpdir:
            tmp_path = Path(tmpdir)
            sdk_dir = self.extract_sdk(tmp_path / "sdk", spec.tarball_name)
            self._inject_extra_packages(sdk_dir, spec.extra_packages_dir)

            inject_dir = tmp_path / "inject"
            inject_dir.mkdir(parents=True, exist_ok=True)
            self._merge_layers(inject_dir, spec.layers)
            self.normalize_line_endings(inject_dir)
            self.enforce_permissions(inject_dir, spec.permissions)
            self.apply_patches(spec.partition_size, sdk_dir)
            self.apply_mirror(spec.mirror, sdk_dir)

            if spec.pkg_cache_dir:
                cache_dir = Path(spec.pkg_cache_dir)
                # OpenWrt ImageBuilder's `image` target unsets MAKEFLAGS without forwarding
                # DL_DIR, so rules.mk always resolves DL_DIR to $(TOPDIR)/dl.
                sdk_dl_dir = sdk_dir / "dl"
                self._stage_pkg_cache(cache_dir, sdk_dl_dir)
                self._compile_image(sdk_dir, inject_dir, spec)
                self._sync_pkg_cache(sdk_dl_dir, cache_dir)
            else:
                self._compile_image(sdk_dir, inject_dir, spec)

        if spec.qemu:
            self.convert_vm(self.firmware_output_dir, "qcow2")


def main() -> int:
    parser = argparse.ArgumentParser(description="OpenWrt Internal Builder")
    parser.add_argument("--spec", required=True, help="Path to resolved JSON build spec, or '-' for stdin")
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument("--verbose", "-v", action="store_true")
    verbosity.add_argument("--quiet", "-q", action="store_true")

    args = parser.parse_args()

    log_level = logging.INFO
    if args.quiet:
        log_level = logging.WARNING
    elif args.verbose:
        log_level = logging.DEBUG

    try:
        spec = load_spec(args.spec)
    except ConfigError as e:
        logging.basicConfig(level=log_level, format="%(asctime)s [%(levelname)s] %(message)s")
        logger.error(str(e))
        return 1

    prefix = f"[{spec.target}/{spec.profile}] "
    logging.basicConfig(level=log_level, format=f"%(asctime)s [%(levelname)s] {prefix}%(message)s")

    try:
        builder = InternalBuilder(spec.firmware_dir)
        builder.run(spec)
    except KeyboardInterrupt:
        logger.warning("\nBuild interrupted by user")
        return 130
    except (ConfigError, BuildError, ValueError) as e:
        logger.error(str(e))
        return 1
    except subprocess.CalledProcessError as e:
        logger.error(f"Build command failed with exit code {e.returncode}")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
