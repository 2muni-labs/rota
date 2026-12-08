"""README install tag matches the package version (h-readme-version, #892)."""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_readme_install_tag_matches_pyproject_version() -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    readme = (ROOT / "README.md").read_text()
    tags = re.findall(r"git\+https://github\.com/2muni-labs/rota@v(\S+)", readme)
    assert tags, "README.md has no install command with a tag"
    assert set(tags) == {version}
