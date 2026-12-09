"""The workspace package stays apart from the pipeline (ADR 0055).

tests/cli/test_contract.py checks the other direction: no pipeline module
imports the workspace package.
"""

import ast
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src"
WORKSPACE = SOURCE / "rota" / "workspace"


def imported_modules(source: str, module: str) -> set[str]:
    """Return every module one source imports, relative imports made absolute.

    module is the dotted name of the file, for example rota.workspace.server
    or rota.workspace.__init__.
    """
    package = module.split(".")[:-1]
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)]
                prefix = ".".join([*base, node.module] if node.module else base)
            else:
                prefix = node.module or ""
            # The package a name is taken from is not itself an import of rota:
            # from rota import workspace imports rota.workspace only.
            if prefix != "rota":
                names.add(prefix)
            names.update(f"{prefix}.{alias.name}" for alias in node.names)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, (ast.Name, ast.Attribute))
            and (node.func.id if isinstance(node.func, ast.Name) else node.func.attr)
            in {"import_module", "__import__"}
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            names.add(node.args[0].value)
    return names


def outside_names(source: str, module: str) -> list[str]:
    """Return the imports that are neither the standard library nor the workspace."""
    found = []
    for name in sorted(imported_modules(source, module)):
        parts = name.split(".")
        if parts[:2] == ["rota", "workspace"]:
            continue
        if parts[0] in sys.stdlib_module_names and parts[0] != "rota":
            continue
        found.append(name)
    return found


@pytest.mark.parametrize(
    ("source", "module"),
    [
        ("from ..config import load\n", "rota.workspace.server"),
        ("from .. import store\n", "rota.workspace.server"),
        ("from ... import x\n", "rota.workspace.client.app"),
        ("from rota import store\n", "rota.workspace.server"),
        ("import rota.cli\n", "rota.workspace.server"),
        ("import rota\n", "rota.workspace.server"),
        ("from .. import store\n", "rota.workspace.__init__"),
        ("def f():\n    from ..gate import run\n", "rota.workspace.auth"),
        (
            "import importlib\nimportlib.import_module('rota.store')\n",
            "rota.workspace.x",
        ),
        ("import yaml\n", "rota.workspace.server"),
    ],
)
def test_the_scanner_finds_imports_outside_the_boundary(
    source: str, module: str
) -> None:
    assert outside_names(source, module) != []


@pytest.mark.parametrize(
    ("source", "module"),
    [
        ("import json\nimport ssl\n", "rota.workspace.server"),
        ("from . import websocket\n", "rota.workspace.server"),
        ("from .websocket import Frame\n", "rota.workspace.server"),
        ("from .. import workspace\n", "rota.workspace.server"),
        ("from rota.workspace import auth\n", "rota.workspace.server"),
        ("from .server import main\n", "rota.workspace.__main__"),
        ("from .auth import check\n", "rota.workspace.__init__"),
        ("from . import store\n", "rota.workspace.__init__"),
    ],
)
def test_the_scanner_allows_the_standard_library_and_the_workspace(
    source: str, module: str
) -> None:
    assert outside_names(source, module) == []


def test_the_workspace_package_exists_with_its_client() -> None:
    assert (WORKSPACE / "__init__.py").is_file()
    assert (WORKSPACE / "client" / "vendor" / "xterm" / "VENDOR.toml").is_file()


def test_workspace_modules_import_only_the_standard_library_and_themselves() -> None:
    found = {}
    for path in sorted(WORKSPACE.rglob("*.py")):
        module = ".".join(path.relative_to(SOURCE).with_suffix("").parts)
        names = outside_names(path.read_text(encoding="utf-8"), module)
        if names:
            found[str(path.relative_to(ROOT))] = names
    assert found == {}
