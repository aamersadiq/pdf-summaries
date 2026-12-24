"""Runtime dependencies must cover everything the shipped code needs.

The worker image is built with `uv sync --frozen --no-dev`, so a package that is
only in the dev group is missing there even though unit tests (which run in the
dev venv) pass.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from importlib.metadata import packages_distributions
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "pdfsum"


def _normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _runtime_dependencies() -> set[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    names: set[str] = set()
    for requirement in project["dependencies"]:
        match = re.match(r"[A-Za-z0-9._-]+", requirement)
        assert match is not None
        names.add(_normalise(match.group(0)))
    return names


def _imported_top_level_modules() -> set[str]:
    modules: set[str] = set()
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                modules.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules.add(node.module.split(".")[0])
    return modules - set(sys.stdlib_module_names) - {"pdfsum"}


def test_every_third_party_import_is_a_runtime_dependency() -> None:
    runtime = _runtime_dependencies()
    distributions = packages_distributions()
    missing: list[str] = []
    for module in sorted(_imported_top_level_modules()):
        owners = {_normalise(d) for d in distributions.get(module, [])}
        if not owners & runtime:
            missing.append(f"{module} (provided by: {sorted(owners) or 'not installed'})")
    assert not missing, f"imported in src/ but not in [project].dependencies: {missing}"


def test_pillow_is_a_runtime_dependency() -> None:
    # `render_pages_png` calls pypdfium2's `bitmap.to_pil()`, which imports PIL lazily.
    # PIL is never imported by name in src/, so the AST check above cannot see it.
    assert "pillow" in _runtime_dependencies()


def test_cryptography_is_a_runtime_dependency() -> None:
    # pypdf needs `cryptography` to open AES-encrypted files (every real ASX PDF) but
    # does not declare it, and src/ never imports it, so the AST check cannot see it.
    assert "cryptography" in _runtime_dependencies()
