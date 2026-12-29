"""Verify physical paths stay outside the virtual layers."""

import ast
from pathlib import Path


def test_virtual_preview_verification_and_engine_never_import_pathlib() -> None:
    """Keep physical paths out of the domain, shared types and virtual entry points."""

    src_root = Path(__file__).resolve().parents[1] / "src" / "mdrefit"
    physical = {"backend.py", "cli/context.py", "storage", "persistence"}
    assert all((src_root / name).exists() for name in physical)
    offenders: list[str] = []
    for path in sorted(src_root.rglob("*.py")):
        relative = path.relative_to(src_root)
        name = relative.as_posix()
        if name in physical or relative.parts[0] in physical:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=name)
        offenders.extend(
            f"{name}:{node.lineno}"
            for node in ast.walk(tree)
            if (
                isinstance(node, ast.Import)
                and any(
                    alias.name == "pathlib" or alias.name.startswith("pathlib.")
                    for alias in node.names
                )
            )
            or (
                isinstance(node, ast.ImportFrom)
                and node.module is not None
                and (node.module == "pathlib" or node.module.startswith("pathlib."))
            )
        )
    assert offenders == []
