from __future__ import annotations

import hashlib
from unittest.mock import MagicMock, patch

import pytest
import requests

from openwrt_builder.sdk import FetchedSdk, SdkManager

# -- verify_checksum ---------------------------------------------------------


class TestVerifyChecksum:
    def test_valid_checksum(self, tmp_path):
        f = tmp_path / "test.bin"
        content = b"test content for checksum verification"
        f.write_bytes(content)
        expected = hashlib.sha256(content).hexdigest()
        SdkManager.verify_checksum(f, expected)
        assert f.exists()

    def test_mismatch_deletes_file(self, tmp_path):
        f = tmp_path / "test.bin"
        f.write_bytes(b"actual content")
        with pytest.raises(RuntimeError, match="SHA256 checksum mismatch"):
            SdkManager.verify_checksum(f, "0" * 64)
        assert not f.exists()


# -- fetch_checksums ---------------------------------------------------------


class TestFetchChecksums:
    def test_parse_sha256sums(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)
        checksums_content = (
            "abc123def456  *openwrt-imagebuilder-25.12.5-x86-64.Linux-x86_64.tar.zst\n"
            "789xyz000111  *openwrt-imagebuilder-25.12.5-x86-64.Linux-x86_64.tar.xz\n"
        )

        mock_response = MagicMock()
        mock_response.text = checksums_content
        mock_response.raise_for_status = MagicMock()

        with patch("requests.Session.get", return_value=mock_response):
            result = manager.fetch_checksums("https://downloads.openwrt.org/releases/25.12.5/targets/x86/64")

        assert result is not None
        assert result["openwrt-imagebuilder-25.12.5-x86-64.Linux-x86_64.tar.zst"] == "abc123def456"
        assert result["openwrt-imagebuilder-25.12.5-x86-64.Linux-x86_64.tar.xz"] == "789xyz000111"

    def test_network_failure_returns_none(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        with patch("requests.Session.get", side_effect=requests.RequestException("network error")):
            result = manager.fetch_checksums("https://example.com")

        assert result is None

    def test_handles_no_star_prefix(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)
        checksums_content = "abc123  filename.tar.zst\n"

        mock_response = MagicMock()
        mock_response.text = checksums_content
        mock_response.raise_for_status = MagicMock()

        with patch("requests.Session.get", return_value=mock_response):
            result = manager.fetch_checksums("https://example.com")

        assert result == {"filename.tar.zst": "abc123"}


# -- get_latest_version -------------------------------------------------------


class TestGetLatestVersion:
    def test_successful_fetch(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)
        response_json = {"latest": ["25.12.5", "25.12.4"]}

        mock_response = MagicMock()
        mock_response.json.return_value = response_json
        mock_response.raise_for_status = MagicMock()

        with patch("requests.Session.get", return_value=mock_response):
            result = manager.get_latest_version()

        assert result == "25.12.5"

    def test_network_failure_raises_runtime(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        with (
            patch("requests.Session.get", side_effect=requests.RequestException("timeout")),
            pytest.raises(RuntimeError, match="Failed to fetch latest"),
        ):
            manager.get_latest_version()


# -- fetch_sdk ----------------------------------------------------------------


class TestFetchSdk:
    def _mock_head_success(self):
        mock = MagicMock()
        mock.raise_for_status = MagicMock()
        return mock

    def test_url_construction_release(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        with (
            patch.object(manager, "download_file") as mock_dl,
            patch.object(manager, "fetch_checksums", return_value={}),
            patch("requests.Session.head", return_value=self._mock_head_success()),
        ):
            result = manager.fetch_sdk("25.12.5", "x86", "64", verify=False)

        assert result == FetchedSdk(
            tarball_name="openwrt-imagebuilder-25.12.5-x86-64.Linux-x86_64.tar.zst",
            version="25.12.5",
        )
        mock_dl.assert_called_once()
        assert "releases/25.12.5" in mock_dl.call_args[0][0]

    def test_url_construction_snapshot(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        with (
            patch.object(manager, "download_file") as mock_dl,
            patch.object(manager, "fetch_checksums", return_value={}),
            patch("requests.Session.head", return_value=self._mock_head_success()),
        ):
            manager.fetch_sdk("snapshot", "x86", "64", verify=False)

        assert "snapshots/targets" in mock_dl.call_args[0][0]

    def test_url_construction_custom_mirror(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        with (
            patch.object(manager, "download_file") as mock_dl,
            patch.object(manager, "fetch_checksums", return_value={}),
            patch("requests.Session.head", return_value=self._mock_head_success()),
        ):
            manager.fetch_sdk(
                "25.12.7",
                "x86",
                "64",
                verify=False,
                mirror="https://openwrt.mirror.garr.it/openwrt/",
            )

        assert mock_dl.call_args[0][0] == (
            "https://openwrt.mirror.garr.it/openwrt/releases/25.12.7/targets/x86/64/"
            "openwrt-imagebuilder-25.12.7-x86-64.Linux-x86_64.tar.zst"
        )

    def test_custom_mirror_verifies_against_upstream_checksums(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)
        tarball = "openwrt-imagebuilder-25.12.7-x86-64.Linux-x86_64.tar.zst"

        with (
            patch.object(manager, "download_file") as mock_dl,
            patch.object(manager, "fetch_checksums", return_value={tarball: "abc123"}) as mock_cs,
            patch.object(manager, "verify_checksum") as mock_verify,
        ):
            manager.fetch_sdk(
                "25.12.7",
                "x86",
                "64",
                verify=True,
                mirror="https://openwrt.mirror.garr.it/openwrt/",
            )

        mock_cs.assert_called_once_with("https://downloads.openwrt.org/releases/25.12.7/targets/x86/64")
        assert mock_dl.call_args[0][0] == (
            "https://openwrt.mirror.garr.it/openwrt/releases/25.12.7/targets/x86/64/"
            "openwrt-imagebuilder-25.12.7-x86-64.Linux-x86_64.tar.zst"
        )
        mock_verify.assert_called_once()

    def test_custom_mirror_fails_when_upstream_checksums_unreachable(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        with (
            patch.object(manager, "download_file") as mock_dl,
            patch.object(manager, "fetch_checksums", return_value=None) as mock_cs,
            pytest.raises(RuntimeError, match="Could not fetch upstream sha256sums"),
        ):
            manager.fetch_sdk(
                "25.12.7",
                "x86",
                "64",
                verify=True,
                mirror="https://openwrt.mirror.garr.it/openwrt",
            )

        mock_cs.assert_called_once_with("https://downloads.openwrt.org/releases/25.12.7/targets/x86/64")
        mock_dl.assert_not_called()

    def test_latest_version_returns_resolved_version(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        with (
            patch.object(manager, "get_latest_version", return_value="25.12.7"),
            patch.object(manager, "download_file"),
            patch("requests.Session.head", return_value=self._mock_head_success()),
        ):
            result = manager.fetch_sdk("latest", "x86", "64", verify=False)

        assert result == FetchedSdk(
            tarball_name="openwrt-imagebuilder-25.12.7-x86-64.Linux-x86_64.tar.zst",
            version="25.12.7",
        )

    def test_invalid_target_rejected(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)
        with pytest.raises(ValueError, match="Invalid 'target'"):
            manager.fetch_sdk("25.12.5", "../etc", "64")

    def test_invalid_arch_rejected(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)
        with pytest.raises(ValueError, match="Invalid 'arch'"):
            manager.fetch_sdk("25.12.5", "x86", "64/../../etc")

    def test_cached_sdk_skips_download(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        cached_file = tmp_workspace / "build" / "sdk-cache" / "openwrt-imagebuilder-25.12.5-x86-64.Linux-x86_64.tar.zst"
        cached_file.write_bytes(b"cached")
        expected_hash = hashlib.sha256(b"cached").hexdigest()

        with (
            patch.object(manager, "download_file") as mock_dl,
            patch.object(manager, "fetch_checksums", return_value={cached_file.name: expected_hash}),
            patch("requests.Session.head", return_value=self._mock_head_success()),
        ):
            result = manager.fetch_sdk("25.12.5", "x86", "64")

        mock_dl.assert_not_called()
        assert result == FetchedSdk(tarball_name=cached_file.name, version="25.12.5")

    def test_cached_sdk_preserved_when_checksums_unreachable(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        cached_file = tmp_workspace / "build" / "sdk-cache" / "openwrt-imagebuilder-25.12.5-x86-64.Linux-x86_64.tar.zst"
        cached_file.write_bytes(b"valid cached sdk")

        with (
            patch.object(manager, "download_file") as mock_dl,
            patch.object(manager, "fetch_checksums", return_value=None),
            pytest.raises(RuntimeError, match="Could not fetch upstream sha256sums"),
        ):
            manager.fetch_sdk("25.12.5", "x86", "64", verify=True)

        mock_dl.assert_not_called()
        assert cached_file.exists()
        assert cached_file.read_bytes() == b"valid cached sdk"

    def test_cached_sdk_works_offline_with_no_verify(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        cached_file = tmp_workspace / "build" / "sdk-cache" / "openwrt-imagebuilder-25.12.5-x86-64.Linux-x86_64.tar.zst"
        cached_file.write_bytes(b"valid cached sdk")

        with (
            patch.object(manager, "download_file") as mock_dl,
            patch.object(manager, "fetch_checksums") as mock_cs,
        ):
            result = manager.fetch_sdk("25.12.5", "x86", "64", verify=False)

        assert result == FetchedSdk(tarball_name=cached_file.name, version="25.12.5")
        mock_dl.assert_not_called()
        mock_cs.assert_not_called()

    def test_cached_sdk_verification_failure_redownloads(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        cached_file = tmp_workspace / "build" / "sdk-cache" / "openwrt-imagebuilder-25.12.5-x86-64.Linux-x86_64.tar.zst"
        cached_file.write_bytes(b"corrupted cached content")

        def mock_download(url, filepath, **kwargs):
            filepath.write_bytes(b"fresh content")

        expected_hash = hashlib.sha256(b"fresh content").hexdigest()
        with (
            patch.object(manager, "download_file", side_effect=mock_download) as mock_dl,
            patch.object(manager, "fetch_checksums", return_value={cached_file.name: expected_hash}),
            patch("requests.Session.head", return_value=self._mock_head_success()),
        ):
            result = manager.fetch_sdk("25.12.5", "x86", "64")

        mock_dl.assert_called_once()
        assert result == FetchedSdk(tarball_name=cached_file.name, version="25.12.5")
        assert cached_file.read_bytes() == b"fresh content"

    def test_snapshot_always_redownloads(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        cached_file = (
            tmp_workspace / "build" / "sdk-cache" / "openwrt-imagebuilder-snapshot-x86-64.Linux-x86_64.tar.zst"
        )
        cached_file.write_bytes(b"old snapshot")

        with (
            patch.object(manager, "download_file") as mock_dl,
            patch.object(manager, "fetch_checksums", return_value={}),
            patch("requests.Session.head", return_value=self._mock_head_success()),
        ):
            manager.fetch_sdk("snapshot", "x86", "64", verify=False)

        mock_dl.assert_called_once()

    def test_verification_fails_before_download_if_checksum_missing(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        with (
            patch.object(manager, "download_file") as mock_dl,
            patch.object(manager, "fetch_checksums", return_value={}),
            patch("requests.Session.head", return_value=self._mock_head_success()),
            pytest.raises(RuntimeError, match="Verification enabled but no checksum available"),
        ):
            manager.fetch_sdk("25.12.5", "x86", "64", verify=True)

        mock_dl.assert_not_called()

    def test_verification_fails_before_download_if_checksums_unreachable(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        with (
            patch.object(manager, "download_file") as mock_dl,
            patch.object(manager, "fetch_checksums", return_value=None),
            pytest.raises(RuntimeError, match="Could not fetch upstream sha256sums"),
        ):
            manager.fetch_sdk("25.12.5", "x86", "64", verify=True)

        mock_dl.assert_not_called()

    def test_cached_sdk_unlisted_in_checksums_fails_when_verify_enabled(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)

        cached_file = tmp_workspace / "build" / "sdk-cache" / "openwrt-imagebuilder-25.12.5-x86-64.Linux-x86_64.tar.zst"
        cached_file.write_bytes(b"unverified cached sdk")

        with (
            patch.object(manager, "download_file") as mock_dl,
            patch.object(manager, "fetch_checksums", return_value={"other-file.tar.zst": "abc123"}),
            patch("requests.Session.head", return_value=self._mock_head_success()),
            pytest.raises(RuntimeError, match="Verification enabled but no checksum available"),
        ):
            manager.fetch_sdk("25.12.5", "x86", "64", verify=True)

        mock_dl.assert_not_called()

    def test_checksum_verified_on_download(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)
        checksums = {"openwrt-imagebuilder-25.12.5-x86-64.Linux-x86_64.tar.zst": "abc123"}

        with (
            patch.object(manager, "download_file"),
            patch.object(manager, "fetch_checksums", return_value=checksums),
            patch.object(manager, "verify_checksum") as mock_verify,
        ):
            manager.fetch_sdk("25.12.5", "x86", "64", verify=True)

        mock_verify.assert_called_once()

    def test_context_manager_closes_session(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)
        with patch.object(manager.session, "close") as mock_close:
            with manager:
                pass
            mock_close.assert_called_once()


# -- download_file ------------------------------------------------------------


class TestDownloadFile:
    def test_successful_atomic_download(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)
        filepath = tmp_workspace / "test-download.bin"
        content = b"file content here"

        mock_response = MagicMock()
        mock_response.headers = {"content-length": str(len(content))}
        mock_response.iter_content.return_value = [content]
        mock_response.raise_for_status = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch("requests.Session.get", return_value=mock_response):
            manager.download_file("https://example.com/file", filepath)

        assert filepath.read_bytes() == content
        assert not (tmp_workspace / "test-download.bin.part").exists()

    def test_failure_cleans_up_part_file(self, tmp_workspace):
        manager = SdkManager(workspace_root=tmp_workspace)
        filepath = tmp_workspace / "failed-download.bin"

        with (
            patch("requests.Session.get", side_effect=requests.RequestException("connection refused")),
            pytest.raises(requests.RequestException),
        ):
            manager.download_file("https://example.com/file", filepath)

        assert not filepath.exists()
        assert not (tmp_workspace / "failed-download.bin.part").exists()
