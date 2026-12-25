"""Check release inputs and workflow wiring without building or installing packages."""

import json
import re
import tarfile
import tomllib
from configparser import ConfigParser
from email.parser import BytesParser
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _workflow(name: str) -> dict[str, Any]:
    path = ROOT / ".github" / "workflows" / f"{name}.yml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_ci_builds_once_and_tests_the_same_distributions() -> None:
    ci = _workflow("ci")
    assert set(ci["on"]) == {"push", "pull_request", "workflow_call"}
    assert ci["on"]["push"]["branches"] == ["main"]
    assert ci["permissions"] == {"contents": "read"}
    build, test = ci["jobs"]["build"], ci["jobs"]["test"]
    assert test["needs"] == "build"
    assert set(test["strategy"]["matrix"]["os"]) == {
        "ubuntu-latest",
        "windows-latest",
        "macos-latest",
    }
    (upload,) = (
        s
        for s in build["steps"]
        if s.get("uses", "").startswith("actions/upload-artifact@")
    )
    (download,) = (
        s
        for s in test["steps"]
        if s.get("uses", "").startswith("actions/download-artifact@")
    )
    assert upload["with"]["name"] == download["with"]["name"]
    assert upload["with"]["path"] == "dist/"
    assert download["with"]["path"] == "dist"
    build_commands = "\n".join(step.get("run", "") for step in build["steps"])
    assert "uv run --locked python -I scripts/cli_docs.py --check" in build_commands
    assert (
        "uv run --locked python -I scripts/generate_docs.py --check" in build_commands
    )
    assert "uv run --locked vulture" in build_commands
    assert "uv run --locked deptry src --github-output" in build_commands
    assert "uv run --locked --group dev pyscn check src" in build_commands
    assert (
        "uv check --preview-features check-command --locked --group test"
        in build_commands
    )
    assert "uv run --locked mdrefit check-links dev-docs" in build_commands
    assert "uv run --locked mdrefit check-links CONTRIBUTING.md" in build_commands
    assert "uv run --locked mdrefit check-links SECURITY.md" in build_commands
    assert build_commands.count("uv build --no-sources") == 1
    assert "sha256sum -- *.whl *.tar.gz server.json > SHA256SUMS" in build_commands
    docs = ci["jobs"]["docs"]
    assert docs["timeout-minutes"] == 15
    docs_commands = "\n".join(step.get("run", "") for step in docs["steps"])
    assert "npm --prefix docs ci" in docs_commands
    assert "npm --prefix docs run check" in docs_commands
    assert "npm --prefix docs run build" in docs_commands
    commands = "\n".join(step.get("run", "") for step in test["steps"])
    assert "uv build" not in commands
    assert commands.index("-c SHA256SUMS") < commands.index(
        "--installed --dist-dir dist"
    )
    assert set(ci["jobs"]) == {"build", "docs", "test"}
    for publish in (
        "uv publish",
        "twine upload",
        "gh release create",
        "mcp-publisher publish",
    ):
        assert publish not in build_commands + docs_commands + commands
    for job in ci["jobs"].values():
        assert "permissions" not in job
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"])


def test_dependabot_tracks_uv_docs_npm_and_workflow_pins() -> None:
    config = ROOT / ".github" / "dependabot.yml"
    updates = yaml.safe_load(config.read_text(encoding="utf-8"))["updates"]
    by_ecosystem = {item["package-ecosystem"]: item for item in updates}
    assert set(by_ecosystem) == {"uv", "npm", "github-actions"}
    assert by_ecosystem["uv"]["directory"] == "/"
    assert by_ecosystem["github-actions"]["directory"] == "/"
    docs_npm = by_ecosystem["npm"]
    assert docs_npm["directory"] == "/docs"
    assert docs_npm["groups"] == {
        "docs-minor-and-patch": {"patterns": ["*"], "update-types": ["minor", "patch"]}
    }
    assert docs_npm["ignore"] == [
        {
            "dependency-name": "typescript",
            "update-types": ["version-update:semver-major"],
        }
    ]
    for item in updates:
        assert item["schedule"]["interval"] == "weekly"


def test_codeql_scans_python_and_workflows_with_pinned_actions() -> None:
    workflow = _workflow("codeql")
    assert set(workflow["on"]) == {
        "push",
        "pull_request",
        "schedule",
        "workflow_dispatch",
    }
    job = workflow["jobs"]["analyze"]
    assert job["if"] == "github.event.repository.private == false"
    assert set(job["strategy"]["matrix"]["language"]) == {"python", "actions"}
    assert job["permissions"] == {"contents": "read", "security-events": "write"}
    checkout, init, analyze = job["steps"]
    assert checkout["with"]["persist-credentials"] is False
    assert init["with"]["languages"] == "${{ matrix.language }}"
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout["uses"])
    assert re.fullmatch(r"github/codeql-action/init@[0-9a-f]{40}", init["uses"])
    assert re.fullmatch(r"github/codeql-action/analyze@[0-9a-f]{40}", analyze["uses"])


def test_rehearsal_only_calls_read_only_ci() -> None:
    release = _workflow("release")
    assert set(release["on"]) == {"workflow_dispatch"}
    assert release["permissions"] == {"contents": "read"}
    assert release["jobs"] == {
        "rehearse": {
            "if": "github.ref == 'refs/heads/main'",
            "uses": "./.github/workflows/ci.yml",
        }
    }


def test_deploy_docs_triggers_on_docs_push_with_pinned_actions() -> None:
    deploy = _workflow("deploy-docs")
    assert set(deploy["on"]) == {"push", "workflow_dispatch"}
    assert deploy["on"]["push"] == {
        "branches": ["main"],
        "paths": ["docs/**", ".github/workflows/deploy-docs.yml"],
    }
    assert deploy["permissions"] == {}
    assert deploy["jobs"]["build"]["permissions"] == {"contents": "read"}
    assert deploy["jobs"]["build"]["timeout-minutes"] == 15
    assert deploy["jobs"]["deploy"]["permissions"] == {
        "pages": "write",
        "id-token": "write",
    }
    assert deploy["jobs"]["deploy"]["timeout-minutes"] == 10
    for job in deploy["jobs"].values():
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"])


def test_registry_matches_package_and_stdio_entry_point() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    assert server["name"] == "io.github.Unril/mdrefit"
    assert f"<!-- mcp-name: {server['name']} -->" in (ROOT / "README.md").read_text(
        encoding="utf-8"
    )
    assert project["scripts"]["mdrefit"] == "mdrefit.cli:main"
    (package,) = server["packages"]
    assert server["version"] == package["version"] == project["version"]
    assert package["identifier"] == project["name"] == "mdrefit"
    assert package["registryType"] == "pypi"
    assert package["runtimeHint"] == "uvx"
    assert package["transport"] == {"type": "stdio"}
    assert package["packageArguments"] == [{"type": "positional", "value": "mcp"}]


def test_built_metadata(pytestconfig: pytest.Config) -> None:
    directory = pytestconfig.getoption("--dist-dir")
    if directory is None:
        pytest.skip("pass --dist-dir to inspect prebuilt artifacts")
    dist = Path(directory)
    (wheel,) = dist.glob("*.whl")
    (sdist,) = dist.glob("*.tar.gz")
    version = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))["version"]
    prefix = f"mdrefit-{version}"
    package = ROOT / "src" / "mdrefit"
    expected = {
        path.relative_to(ROOT / "src").as_posix() for path in package.rglob("*.py")
    }
    expected.add("mdrefit/py.typed")
    with ZipFile(wheel) as archive:
        metadata = archive.read(f"{prefix}.dist-info/METADATA")
        assert expected <= set(archive.namelist())
        entry_points = ConfigParser()
        entry_points.read_string(
            archive.read(f"{prefix}.dist-info/entry_points.txt").decode()
        )
        assert entry_points["console_scripts"]["mdrefit"] == "mdrefit.cli:main"
        assert archive.read(f"{prefix}.dist-info/licenses/LICENSE")
    with tarfile.open(sdist) as source:
        info = source.extractfile(f"{prefix}/PKG-INFO")
        assert info is not None
        assert source.getmember(f"{prefix}/LICENSE").isfile()
        for path in expected:
            assert source.getmember(f"{prefix}/src/{path}").isfile()
        for raw in (metadata, info.read()):
            message = BytesParser().parsebytes(raw)
            assert message["Name"] == "mdrefit"
            assert message["Version"] == version
            assert message["License-Expression"] == "MIT"
            assert b"<!-- mcp-name: io.github.Unril/mdrefit -->" in raw
