"""Verify physical path boundaries and pyscn layer coverage."""

import ast
import tomllib
from pathlib import Path
from typing import cast

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _REPO_ROOT / "src" / "mdrefit"
_PYSCN_CONFIG = _REPO_ROOT / ".pyscn.toml"


def _module_name(relative: Path) -> str:
    """Map a path relative to `src/mdrefit/` to its dotted module name."""
    if relative == Path("__init__.py"):
        return "mdrefit"
    parts = (
        relative.parts[:-1]
        if relative.name == "__init__.py"
        else relative.with_suffix("").parts
    )
    return ".".join(("mdrefit", *parts))


def _configured_layer_packages() -> dict[str, str]:
    """Load configured `.pyscn.toml` architecture layer packages without duplicates."""
    config = tomllib.loads(_PYSCN_CONFIG.read_text(encoding="utf-8"))
    architecture = cast(dict[str, object], config["architecture"])
    layers = cast(list[dict[str, object]], architecture["layers"])
    configured: dict[str, str] = {}
    duplicates: list[str] = []
    for layer in layers:
        name = cast(str, layer["name"])
        for package in cast(list[str], layer["packages"]):
            if package in configured:
                duplicates.append(f"{package} ({configured[package]}, {name})")
            configured[package] = name
    assert duplicates == []
    return configured


def _resolve_layer(
    module: str, configured: dict[str, str], subpackages: set[str]
) -> str | None:
    """Resolve a module to its layer without letting bare `mdrefit` match submodules."""
    if module == "mdrefit":
        return configured.get(module)
    parts = module.split(".")
    for end in range(len(parts), 1, -1):
        candidate = ".".join(parts[:end])
        if end < len(parts) and candidate not in subpackages:
            continue
        if candidate in configured:
            return configured[candidate]
    return None


def test_virtual_preview_verification_and_engine_never_import_pathlib() -> None:
    """Keep physical paths out of the domain, shared types and virtual entry points."""

    physical = {"backend.py", "cli/context.py", "storage", "persistence"}
    assert all((_SRC_ROOT / name).exists() for name in physical)
    offenders: list[str] = []
    for path in sorted(_SRC_ROOT.rglob("*.py")):
        relative = path.relative_to(_SRC_ROOT)
        name = relative.as_posix()
        if name in physical or relative.parts[0] in physical:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=name)
        for node in ast.walk(tree):
            match node:
                case ast.Import(names=aliases):
                    modules = [alias.name for alias in aliases]
                case ast.ImportFrom(module=str(module)):
                    modules = [module]
                case _:
                    continue
            if any(module.partition(".")[0] == "pathlib" for module in modules):
                offenders.append(f"{name}:{node.lineno}")
    assert offenders == []


def test_every_source_module_maps_to_a_pyscn_layer() -> None:
    """Ensure every source module maps explicitly or via a subpackage prefix in `.pyscn.toml`."""
    configured = _configured_layer_packages()
    assert configured
    discovered: set[str] = set()
    subpackages: set[str] = set()
    for path in sorted(_SRC_ROOT.rglob("*.py")):
        relative = path.relative_to(_SRC_ROOT)
        module = _module_name(relative)
        discovered.add(module)
        if relative.name == "__init__.py" and module != "mdrefit":
            subpackages.add(module)

    unmapped = [
        module
        for module in sorted(discovered)
        if _resolve_layer(module, configured, subpackages) is None
    ]
    stale = sorted(set(configured) - discovered)
    assert unmapped == []
    assert stale == []
    assert _resolve_layer("mdrefit.unlisted", configured, subpackages) is None
    assert _resolve_layer("mdrefit.unlisted_pkg.child", configured, subpackages) is None
