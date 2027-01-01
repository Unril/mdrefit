"""List unique direct and transitive requirements from the project's uv.lock."""

import argparse
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path


def direct_dependencies(group: str) -> set[str]:
    with Path("uv.lock").open("rb") as stream:
        packages = tomllib.load(stream)["package"]
    project = next(pkg for pkg in packages if pkg["source"].get("editable") == ".")
    roots = project["dev-dependencies"][group] if group else project["dependencies"]
    return {entry["name"] for entry in roots}


def parse_requirements(output: str) -> dict[str, set[str]]:
    requirements: dict[str, set[str]] = {}
    parents: set[str] = set()
    for line in output.splitlines():
        if line.startswith(("    # via ", "    #   ")):
            parent = line.split()[-1]
            if parent != "mdrefit":
                parents.add(parent)
        elif line and not line.startswith(" "):
            parents = requirements.setdefault(line, set())
    return requirements


def print_requirements(output: str, *, group: str, why: bool, pypi: bool) -> None:
    direct: set[str] = direct_dependencies(group) if why else set()
    requirements = parse_requirements(output)
    for requirement in sorted(requirements, key=lambda line: line.partition("==")):
        origins = sorted(requirements[requirement])
        name, pinned, _ = requirement.partition("==")
        if name in direct:
            origins.insert(0, "pyproject.toml")
        notes = [f"via {', '.join(origins)}"] if origins else []
        if pypi and pinned:
            notes.append(f"https://pypi.org/project/{name}/")
        suffix = "  # " + "  ".join(notes) if notes else ""
        sys.stdout.write(f"{requirement}{suffix}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--group",
        choices=("", "dev", "test", "fuzz"),
        default="",
        help="Omit or leave empty for runtime deps.",
    )
    parser.add_argument(
        "--why",
        action="store_true",
        help="Show project declarations and immediate package parents.",
    )
    parser.add_argument("--pypi", action="store_true", help="Show PyPI project links.")
    args = parser.parse_args()
    group: str = args.group
    selection = ["--only-group", group] if group else ["--no-default-groups"]
    uv = shutil.which("uv")
    if not uv:
        parser.error("uv is required on PATH")
    result = subprocess.run(
        [
            uv,
            "export",
            "--frozen",
            "--no-header",
            "--annotate" if args.why else "--no-annotate",
            "--no-hashes",
            "--no-emit-project",
            *selection,
        ],
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode:
        return result.returncode

    print_requirements(result.stdout, group=group, why=args.why, pypi=args.pypi)
    return 0


if __name__ == "__main__":
    sys.exit(main())
