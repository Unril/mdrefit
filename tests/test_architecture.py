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
