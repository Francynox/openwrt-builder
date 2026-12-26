from __future__ import annotations

import pytest

from openwrt_builder.config import BuildConfig


@pytest.fixture
def sample_minimal_config():
    """Smallest valid config — only required fields."""
    return {
        "target": "x86",
        "arch": "64",
        "image_profile": "generic",
        "profiles": {"demo": None},
    }


@pytest.fixture
def sample_full_config():
    """Full-featured config exercising every optional field."""
    return {
        "name": "example",
        "target": "x86",
        "arch": "64",
        "image_profile": "generic",
        "version": "25.12.5",
        "image_tag": "custom-tag",
        "packages": ["curl", "nano"],
        "extra_packages": ["https://example.com/my-pkg.apk"],
        "layers": ["layers/example"],
        "mod_partsize": True,
        "partition_size": {"kernel": 64, "root": 512},
        "qemu": True,
        "permissions": [{"path": "etc/test", "mode": "0644"}],
        "profiles": {
            "demo": {
                "layers": ["layers/demo"],
                "permissions": [{"path": "etc/demo", "mode": "0755"}],
            },
            "demo2": None,
        },
    }


@pytest.fixture
def tmp_workspace(tmp_path):
    """Temporary workspace with expected directory structure."""
    (tmp_path / "build" / "sdk-cache").mkdir(parents=True)
    (tmp_path / "output").mkdir()
    (tmp_path / "configs").mkdir()
    (tmp_path / "layers" / "example" / "etc").mkdir(parents=True)
    (tmp_path / "layers" / "example" / "etc" / "test").write_text("hello")
    (tmp_path / "layers" / "demo" / "etc").mkdir(parents=True)
    (tmp_path / "layers" / "demo" / "etc" / "demo").write_text("demo")
    return tmp_path


@pytest.fixture
def sample_build_config(tmp_workspace):
    return BuildConfig.from_dict(
        {
            "name": "demo",
            "target": "x86",
            "arch": "64",
            "image_profile": "generic",
            "version": "25.12.5",
            "packages": ["curl"],
            "layers": ["layers/example"],
            "profiles": {
                "demo": {"layers": ["layers/demo"]},
                "demo2": None,
            },
        },
        workspace_root=tmp_workspace,
        check_exists=True,
    )
