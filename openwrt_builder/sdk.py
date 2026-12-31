from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

import requests
from requests.adapters import HTTPAdapter
from rich.console import Console
from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn, TimeRemainingColumn, TransferSpeedColumn
from urllib3.util import Retry

from openwrt_builder.config import validate_mirror_url, validate_safe_name
from openwrt_builder.internal import DEFAULT_MIRROR, SDK_CACHE_RELPATH

logger = logging.getLogger(__name__)

SDK_EXTENSIONS = ("tar.zst", "tar.xz")


@dataclass(frozen=True)
class FetchedSdk:
    tarball_name: str
    version: str


class SdkManager:
    def __init__(self, workspace_root: str | Path | None = None, console: Console | None = None) -> None:
        self.root = Path(workspace_root).resolve() if workspace_root else Path.cwd().resolve()
        self.build_dir = self.root / "build"
        self.sdk_cache_dir = self.root / SDK_CACHE_RELPATH
        self.console = console

        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0"})

        retries = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[500, 502, 503, 504],
            raise_on_status=False,
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retries))

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> SdkManager:
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc_val: BaseException | None,
        _exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def download_file(self, url: str, filepath: Path, *, timeout: int = 120) -> None:
        part_path = filepath.with_name(f"{filepath.name}.part")
        try:
            with self.session.get(url, stream=True, timeout=timeout) as r:
                r.raise_for_status()
                total_size = int(r.headers.get("content-length", 0))
                with (
                    open(part_path, "wb") as f,
                    Progress(
                        TextColumn("  [bold blue]{task.description}"),
                        BarColumn(),
                        DownloadColumn(),
                        TransferSpeedColumn(),
                        TimeRemainingColumn(),
                        console=self.console,
                        transient=True,
                    ) as progress,
                ):
                    task_id = progress.add_task(filepath.name, total=total_size or None)
                    for chunk in r.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
                            progress.update(task_id, advance=len(chunk))
            os.replace(part_path, filepath)
        except BaseException:
            part_path.unlink(missing_ok=True)
            raise

    def fetch_checksums(self, base_url: str) -> dict[str, str] | None:
        """Fetch and parse sha256sums from an OpenWrt release directory.

        Returns None when the remote checksums file cannot be retrieved.
        """
        checksums_url = f"{base_url}/sha256sums"
        try:
            r = self.session.get(checksums_url, timeout=15)
            r.raise_for_status()
            content = r.text
        except Exception as e:
            logger.warning(f"Could not fetch checksums from {checksums_url}: {e}")
            return None

        result: dict[str, str] = {}
        for line in content.strip().splitlines():
            parts = line.split()
            if len(parts) == 2:
                hash_val, filename = parts
                result[filename.lstrip("*")] = hash_val
        return result

    @staticmethod
    def verify_checksum(filepath: Path, expected_hash: str) -> None:
        """Verify SHA256 checksum of a downloaded file. Deletes file on mismatch."""
        sha256 = hashlib.sha256()
        with open(filepath, "rb") as f:
            while chunk := f.read(65536):
                sha256.update(chunk)
        actual = sha256.hexdigest()

        if actual.lower() != expected_hash.lower():
            filepath.unlink(missing_ok=True)
            raise RuntimeError(
                f"SHA256 checksum mismatch for {filepath.name}\n  Expected: {expected_hash}\n  Got:      {actual}"
            )
        logger.info(f"SHA256 verified: {filepath.name}")

    def get_latest_version(self) -> str:
        """Resolves latest OpenWrt stable version from upstream."""
        logger.info("Resolving latest OpenWrt stable version from upstream...")
        release_url = "https://sysupgrade.openwrt.org/json/v1/latest.json"
        try:
            r = self.session.get(release_url, timeout=15)
            r.raise_for_status()
            return str(r.json()["latest"][0])
        except Exception as e:
            raise RuntimeError(f"Failed to fetch latest OpenWrt version from upstream: {e}") from e

    @staticmethod
    def _build_base_url(mirror_base: str, resolved_version: str, target: str, arch: str) -> str:
        return (
            f"{mirror_base}/snapshots/targets/{target}/{arch}"
            if resolved_version == "snapshot"
            else f"{mirror_base}/releases/{resolved_version}/targets/{target}/{arch}"
        )

    def _resolve_url_and_prefix(
        self,
        version: str,
        target: str,
        arch: str,
        *,
        mirror: str = DEFAULT_MIRROR,
    ) -> tuple[str, str, str, str]:
        validate_safe_name(target, "target")
        validate_safe_name(arch, "arch")
        mirror_base = validate_mirror_url(mirror)
        resolved_version = self.get_latest_version() if version == "latest" else version
        base_url = self._build_base_url(mirror_base, resolved_version, target, arch)
        upstream_base_url = self._build_base_url(DEFAULT_MIRROR, resolved_version, target, arch)
        filename_prefix = f"openwrt-imagebuilder-{resolved_version}-{target}-{arch}.Linux-x86_64"
        return resolved_version, base_url, upstream_base_url, filename_prefix

    def _find_cached_sdk(
        self,
        filename_prefix: str,
        checksums: dict[str, str] | None,
    ) -> str | None:
        for ext in SDK_EXTENSIONS:
            tarball_name = f"{filename_prefix}.{ext}"
            filepath = self.sdk_cache_dir / tarball_name
            if not filepath.exists():
                continue
            if checksums is None:
                return tarball_name
            expected = checksums.get(tarball_name)
            if expected:
                try:
                    self.verify_checksum(filepath, expected)
                    return tarball_name
                except Exception as e:
                    logger.warning(f"Cached file checksum mismatch: {e}. Re-downloading...")
            else:
                logger.warning(f"Cached {tarball_name} not listed in remote sha256sums; checking upstream...")
        return None

    def _resolve_active_extension(
        self,
        base_url: str,
        filename_prefix: str,
        checksums: dict[str, str] | None,
    ) -> str:
        if checksums:
            for ext in SDK_EXTENSIONS:
                if f"{filename_prefix}.{ext}" in checksums:
                    return ext

        for ext in SDK_EXTENSIONS:
            check_url = f"{base_url}/{filename_prefix}.{ext}"
            try:
                r = self.session.head(check_url, timeout=10)
                r.raise_for_status()
                return ext
            except Exception:
                continue

        raise RuntimeError(f"Could not locate active ImageBuilder archive at {base_url}")

    def fetch_sdk(
        self,
        version: str,
        target: str,
        arch: str,
        *,
        verify: bool = True,
        mirror: str = DEFAULT_MIRROR,
    ) -> FetchedSdk:
        """Resolves extension and downloads the ImageBuilder archive exactly once on the host."""
        resolved_version, base_url, upstream_base_url, filename_prefix = self._resolve_url_and_prefix(
            version, target, arch, mirror=mirror
        )
        self.sdk_cache_dir.mkdir(parents=True, exist_ok=True)

        checksums: dict[str, str] | None = None
        if verify:
            checksums = self.fetch_checksums(upstream_base_url)
            if checksums is None:
                raise RuntimeError(
                    f"Could not fetch upstream sha256sums from {upstream_base_url}. "
                    "Re-run with --no-verify to skip verification or use a cached SDK offline."
                )

        if resolved_version != "snapshot":
            cached = self._find_cached_sdk(filename_prefix, checksums)
            if cached is not None:
                return FetchedSdk(tarball_name=cached, version=resolved_version)

        chosen_ext = self._resolve_active_extension(base_url, filename_prefix, checksums)
        tarball_name = f"{filename_prefix}.{chosen_ext}"
        filepath = self.sdk_cache_dir / tarball_name

        expected_hash: str | None = None
        if checksums is not None:
            expected_hash = checksums.get(tarball_name)
            if not expected_hash:
                raise RuntimeError(f"Verification enabled but no checksum available for {tarball_name}")

        if resolved_version == "snapshot" and filepath.exists():
            logger.info("Refreshing stale snapshot ImageBuilder archive...")

        url = f"{base_url}/{tarball_name}"
        logger.info(f"Downloading ImageBuilder target artifact: {tarball_name}")
        self.download_file(url, filepath, timeout=300)

        if expected_hash is not None:
            self.verify_checksum(filepath, expected_hash)

        return FetchedSdk(tarball_name=tarball_name, version=resolved_version)
