"""Clean one explicit set of project outputs without following redirected paths."""

import argparse
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = (
    "build",
    "dist",
    "wheels",
    "*.egg-info",
    "src/*.egg-info",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".hypothesis",
    ".cache",
    ".coverage",
    ".coverage.*",
    "coverage.xml",
    "htmlcov",
    "__pycache__",
    "src/**/__pycache__",
    "tests/**/__pycache__",
    "scripts/**/__pycache__",
    "*.py[co]",
    "src/**/*.py[co]",
    "tests/**/*.py[co]",
    "scripts/**/*.py[co]",
    "docs/dist",
    "docs/.astro",
    "docs/node_modules",
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=("artifacts", "venv", "mutants"))
    target = parser.parse_args().target
    if target != "artifacts":
        path = ROOT / (".venv" if target == "venv" else "work/tmp/mutants")
        if path.resolve() != path:
            raise SystemExit(f"Refusing to remove redirected path: {path}")
        if path.exists():
            shutil.rmtree(path)
        return

    for pattern in ARTIFACTS:
        for path in ROOT.glob(pattern):
            if path.resolve() != path:
                continue
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()


if __name__ == "__main__":
    main()
