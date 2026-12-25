"""Enforces package dependency boundaries across core/, ui/, metadata/, pipeline/, and plugins/."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_PACKAGE_IMPORTS: dict[str, set[str]] = {
    "core": {"ui", "metadata", "pipeline", "plugins"},
    "metadata": {"ui", "pipeline"},
    "pipeline": {"ui"},
    "plugins": {"ui", "pipeline"},
}

FORBIDDEN_FILE_IMPORTS: dict[str, set[str]] = {
    "ui/library_queries.py": {"PyQt6", "PySide6", "core.qt_compat"},
    "metadata/external_clients.py": {"sqlite3", "ui"},
    "pipeline/cbz_builder.py": {"sqlite3", "ui"},
    "pipeline/discover_parse.py": {"sqlite3", "ui"},
}


def _extract_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
    return imports


def _matches_forbidden(mod_name: str, forbidden: set[str]) -> bool:
    return any(mod_name == bad or mod_name.startswith(f"{bad}.") for bad in forbidden)


def test_package_boundaries() -> None:
    violations: list[str] = []
    for pkg, forbidden in FORBIDDEN_PACKAGE_IMPORTS.items():
        pkg_dir = ROOT / pkg
        if not pkg_dir.is_dir():
            continue
        for py_file in sorted(pkg_dir.rglob("*.py")):
            rel = py_file.relative_to(ROOT).as_posix()
            for mod in _extract_imports(py_file):
                if _matches_forbidden(mod, forbidden):
                    violations.append(f"{rel} imports forbidden module '{mod}'")
    assert not violations, "Architecture boundary violations:\n  " + "\n  ".join(violations)


def test_headless_and_pure_module_boundaries() -> None:
    violations: list[str] = []
    for rel_path, forbidden in FORBIDDEN_FILE_IMPORTS.items():
        py_file = ROOT / rel_path
        assert py_file.is_file(), f"Expected module not found: {rel_path}"
        for mod in _extract_imports(py_file):
            if _matches_forbidden(mod, forbidden):
                violations.append(f"{rel_path} imports forbidden module '{mod}'")
    assert not violations, "Pure-module boundary violations:\n  " + "\n  ".join(violations)
