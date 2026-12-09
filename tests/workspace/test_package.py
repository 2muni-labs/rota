"""The workspace package stays apart from the pipeline (ADR 0055).

tests/cli/test_contract.py checks the other direction: no pipeline module
imports the workspace package.
"""

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKSPACE = ROOT / "src" / "rota" / "workspace"


def imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = list(ast.walk(tree))
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                names.add("." * node.level + (node.module or ""))
            elif node.module:
                names.add(node.module)
                if node.module == "rota":
                    names.update(f"rota.{alias.name}" for alias in node.names)
    return names


def test_the_workspace_package_exists_with_its_client() -> None:
    assert (WORKSPACE / "__init__.py").is_file()
    assert (WORKSPACE / "client" / "vendor" / "xterm" / "VENDOR.toml").is_file()


def test_workspace_modules_import_only_the_standard_library_and_themselves() -> None:
    offenders = []
    for path in sorted(WORKSPACE.rglob("*.py")):
        for name in imported_modules(path):
            root = name.split(".")[0]
            if name.startswith("."):
                continue
            if name == "rota.workspace" or name.startswith("rota.workspace."):
                continue
            if root in sys.stdlib_module_names:
                continue
            offenders.append(f"{path.relative_to(ROOT)}: {name}")
    assert offenders == []
