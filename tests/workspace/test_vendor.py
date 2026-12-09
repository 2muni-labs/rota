"""Vendored client files match their record (security design ch. 6)."""

import hashlib
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VENDOR = ROOT / "src" / "rota" / "workspace" / "client" / "vendor"


def records() -> list[Path]:
    return sorted(VENDOR.glob("*/VENDOR.toml"))


def test_every_vendor_directory_has_a_record() -> None:
    directories = sorted(path for path in VENDOR.iterdir() if path.is_dir())
    assert directories, "no vendored package"
    assert [path.parent for path in records()] == directories
    assert [path for path in VENDOR.iterdir() if not path.is_dir()] == []


def test_each_record_names_a_pinned_npm_tarball_and_its_integrity() -> None:
    for path in records():
        record = tomllib.loads(path.read_text())
        version = record["version"]
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), path
        name = record["name"]
        assert record["tarball"].startswith(f"https://registry.npmjs.org/{name}/-/")
        assert record["tarball"].endswith(f"-{version}.tgz")
        assert re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", record["integrity"])
        assert record["license"]


def test_the_directory_holds_exactly_the_recorded_files_with_their_hashes() -> None:
    for path in records():
        files = tomllib.loads(path.read_text())["files"]
        present = sorted(
            item.name for item in path.parent.iterdir() if item.name != "VENDOR.toml"
        )
        assert present == sorted(files), path.parent
        for name, entry in files.items():
            digest = hashlib.sha512((path.parent / name).read_bytes()).hexdigest()
            assert digest == entry["sha512"], f"{path.parent.name}/{name}"
            assert entry["from"].startswith("package/")


def test_xterm_is_the_only_vendored_package_in_v1() -> None:
    assert [path.parent.name for path in records()] == ["xterm"]
