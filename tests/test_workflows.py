"""Check release inputs and workflow wiring without building or installing packages."""

import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _workflow(name: str) -> dict[str, Any]:
    path = ROOT / ".github" / "workflows" / f"{name}.yml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _assert_read_only_workflow(workflow: dict[str, Any], paths: list[str]) -> None:
    assert set(workflow["on"]) == {"push", "pull_request", "workflow_call"}
    assert workflow["on"]["pull_request"]["paths"] == paths
    assert workflow["on"]["push"]["branches"] == ["main"]
    assert workflow["on"]["push"]["paths"] == paths
    assert workflow["permissions"] == {"contents": "read"}
    for job in workflow["jobs"].values():
        assert "permissions" not in job
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"])
            for publish in (
                "uv publish",
                "twine upload",
                "gh release create",
                "mcp-publisher publish",
            ):
                assert publish not in step.get("run", "")


def test_ci_required_check_names_are_independent_of_runner_images() -> None:
    test = _workflow("ci")["jobs"]["test"]
    assert test["name"] == "test (${{ matrix.os }})"
    assert test["runs-on"] == "${{ matrix.runner }}"
    assert test["strategy"]["matrix"] == {
        "include": [
            {"os": "Linux", "runner": "ubuntu-latest"},
            {"os": "Windows", "runner": "windows-latest"},
        ]
    }


def test_ci_builds_once_and_tests_the_same_distributions() -> None:
    ci = _workflow("ci")
    expected_ci_paths = ["**", "!docs/**", "docs/src/content/docs/reference/**"]
    _assert_read_only_workflow(ci, expected_ci_paths)
    build, test = ci["jobs"]["build"], ci["jobs"]["test"]
    assert test["needs"] == "build"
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
    for target in (
        "dev-docs",
        "README.md",
        "AGENTS.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "CHANGELOG.md",
    ):
        assert (
            f"uv run --locked mdrefit query {target} -s '.audit.broken[]' --fail-if-any"
            in build_commands
        )
    assert build_commands.count("uv build --no-sources") == 1
    assert "sha256sum -- *.whl *.tar.gz server.json > SHA256SUMS" in build_commands
    commands = "\n".join(step.get("run", "") for step in test["steps"])
    assert "uv build" not in commands
    assert "--cov-report=xml" in commands
    assert "--junitxml=junit.xml" in commands
    assert "-o junit_family=legacy" in commands
    codecov_steps = [
        step
        for step in test["steps"]
        if step.get("uses", "").startswith("codecov/codecov-action@")
    ]
    assert len(codecov_steps) == 2
    for step in codecov_steps:
        assert step["with"]["name"] == "${{ matrix.os }}"
    coverage_step, results_step = codecov_steps
    codecov_ref = "${{ secrets.CODECOV_TOKEN }}"
    assert coverage_step["with"]["files"] == "coverage.xml"
    assert coverage_step["with"]["token"] == codecov_ref
    assert coverage_step["with"]["fail_ci_if_error"] is False
    assert results_step["if"] == "${{ !cancelled() }}"
    assert results_step["with"]["files"] == "junit.xml"
    assert results_step["with"]["report_type"] == "test_results"
    assert results_step["with"]["token"] == codecov_ref
    assert results_step["with"]["handle_no_reports_found"] is True
    assert results_step["with"]["fail_ci_if_error"] is False
    assert commands.index("-c SHA256SUMS") < commands.index(
        "--installed --dist-dir dist"
    )
    assert set(ci["jobs"]) == {"build", "test"}


def test_docs_workflow_checks_and_builds_starlight_with_pinned_actions() -> None:
    docs_wf = _workflow("docs")
    _assert_read_only_workflow(docs_wf, ["docs/**", ".github/workflows/docs.yml"])
    assert set(docs_wf["jobs"]) == {"docs"}
    docs = docs_wf["jobs"]["docs"]
    assert docs["timeout-minutes"] == 15
    docs_commands = "\n".join(step.get("run", "") for step in docs["steps"])
    assert "npm --prefix docs ci" in docs_commands
    assert "npm --prefix docs run check" in docs_commands
    assert "npm --prefix docs run build" in docs_commands


def test_scorecard_publishes_sarif_with_least_privilege_and_pinned_actions() -> None:
    scorecard = _workflow("scorecard")
    assert set(scorecard["on"]) == {
        "branch_protection_rule",
        "schedule",
        "push",
        "workflow_dispatch",
    }
    assert scorecard["on"]["push"]["branches"] == ["main"]
    assert scorecard["permissions"] == {}
    assert "env" not in scorecard
    assert "defaults" not in scorecard
    assert set(scorecard["jobs"]) == {"analysis"}
    job = scorecard["jobs"]["analysis"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 20
    assert (
        job["if"]
        == "github.event.repository.private == false && github.event.repository.default_branch == github.ref_name"
    )
    assert job["permissions"] == {
        "contents": "read",
        "security-events": "write",
        "id-token": "write",
    }
    assert "env" not in job
    assert "defaults" not in job
    checkout, analyze, artifact, upload = job["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["persist-credentials"] is False
    assert analyze["uses"].startswith("ossf/scorecard-action@")
    assert analyze["with"] == {
        "results_file": "results.sarif",
        "results_format": "sarif",
        "publish_results": True,
    }
    assert artifact["uses"].startswith("actions/upload-artifact@")
    assert artifact["with"]["path"] == "results.sarif"
    assert upload["uses"].startswith("github/codeql-action/upload-sarif@")
    assert upload["with"]["sarif_file"] == "results.sarif"
    for step in job["steps"]:
        assert "run" not in step
        assert re.fullmatch(r"[\w.-]+/[\w.-]+(?:/[\w.-]+)*@[0-9a-f]{40}", step["uses"])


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
    assert not docs_npm.get("ignore")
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


def test_release_defaults_to_read_only_rehearsal_on_main() -> None:
    release = _workflow("release")
    assert set(release["on"]) == {"workflow_dispatch"}
    mode = release["on"]["workflow_dispatch"]["inputs"]["mode"]
    assert mode["type"] == "choice"
    assert mode["default"] == "rehearse"
    assert mode["options"] == ["rehearse", "verify", "publish"]
    assert release["permissions"] == {"contents": "read"}
    assert set(release["jobs"]) == {"rehearse", "pypi"}
    assert release["jobs"]["rehearse"] == {
        "if": "github.ref == 'refs/heads/main'",
        "uses": "./.github/workflows/ci.yml",
    }


def test_pypi_requires_successful_ci_and_explicit_publish_after_verification() -> None:
    job = _workflow("release")["jobs"]["pypi"]
    assert job["needs"] == "rehearse"
    assert job["if"] == (
        "github.ref == 'refs/heads/main' && "
        "(inputs.mode == 'verify' || inputs.mode == 'publish')"
    )
    assert job["environment"] == "pypi"
    assert job["permissions"] == {"id-token": "write"}
    assert job["defaults"]["run"]["shell"] == "bash"

    download, verify, tag, setup, upload = job["steps"]
    assert re.fullmatch(r"actions/download-artifact@[0-9a-f]{40}", download["uses"])
    assert download["with"] == {"name": "mdrefit-distributions", "path": "dist"}
    assert verify["working-directory"] == "dist"
    assert (
        verify["run"]
        == "sha256sum -- *.whl *.tar.gz server.json | diff -u SHA256SUMS -"
    )
    assert "if" not in verify
    for step in (tag, setup, upload):
        assert step["if"] == "inputs.mode == 'publish'"
    assert tag["working-directory"] == "dist"
    assert re.fullmatch(r"astral-sh/setup-uv@[0-9a-f]{40}", setup["uses"])
    assert setup["with"]["enable-cache"] is False
    assert (
        upload["run"]
        == "uv publish --trusted-publishing always dist/*.whl dist/*.tar.gz"
    )


@pytest.mark.parametrize(
    ("version", "refs", "allowed"),
    [
        ("0.1.0", "abc\trefs/tags/v0.1.0", True),
        ("0.1.0", "def\trefs/tags/v0.1.0\nabc\trefs/tags/v0.1.0^{}", True),
        (
            "0.1.0",
            "def\trefs/tags/v0.1.0\nabc\trefs/tags/archive/refs/tags/v0.1.0",
            False,
        ),
        ("0.1.0", "", False),
        ("0.1.0.dev0", "abc\trefs/tags/v0.1.0.dev0", False),
    ],
    ids=["lightweight", "annotated", "nested-tag", "missing", "development"],
)
def test_release_tag_must_match_the_manifest_and_commit(
    tmp_path: Path, version: str, refs: str, allowed: bool
) -> None:
    """Run the actual gate with local ls-remote output and no network access."""
    git = shutil.which("git")
    if os.name == "nt" and git:
        bash = shutil.which("bash", path=str(Path(git).parents[1] / "bin"))
    else:
        bash = shutil.which("bash")
    if not bash or not shutil.which("jq"):
        pytest.skip("release gate requires Bash and jq")
    (tmp_path / "server.json").write_text(json.dumps({"version": version}))
    guard = _workflow("release")["jobs"]["pypi"]["steps"][2]["run"]
    result = subprocess.run(
        [bash, "-eo", "pipefail", "-c", 'git() { echo "$REFS"; }\n' + guard],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_SHA": "abc", "REFS": refs},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert (result.returncode == 0) is allowed, result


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
