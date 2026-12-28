"""Verify physical paths stay outside the virtual layers."""

import ast
from pathlib import Path


def test_virtual_preview_verification_and_engine_never_import_pathlib() -> None:
    """Keep physical paths out of the domain, shared types and virtual entry points."""

    src_root = Path(__file__).resolve().parents[1] / "src" / "mdrefit"
    pure_files = (
        sorted((src_root / "domain").glob("*.py"))
        + sorted((src_root / "jq").glob("*.py"))
        + [
            src_root / name
            for name in (
                "common.py",
                "errors.py",
                "engine.py",
                "query.py",
                "query_select.py",
                "operations.py",
                "mcp.py",
                "cli/commands.py",
                "cli/inputs.py",
                "cli/operations.py",
                "cli/output.py",
            )
        ]
    )
    offenders: list[str] = []
    for path in pure_files:
        name = path.relative_to(src_root).as_posix()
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
