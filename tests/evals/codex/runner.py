"""Run one local Codex turn and check the saved evidence after it exits."""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Literal

import pytest
from pydantic import BaseModel

from tests.evals import EFFORT, MODEL, ROOT, SKILL
from tests.evals.trace import Stats, summarize

WINDOWS = (
    (
        "-c",
        'windows.sandbox="unelevated"',
        "-c",
        "sandbox_workspace_write.exclude_tmpdir_env_var=true",
        "-c",
        "sandbox_workspace_write.exclude_slash_tmp=true",
    )
    if os.name == "nt"
    else ()
)


type Discovery = Literal["local", "resource", "automatic"]
GRADE = pytest.StashKey[Path]()


def server_args(workspace: Path, *, skill: bool = False) -> list[str]:
    """Codex may report the parent checkout as its client root."""
    args = ["-W", str(workspace), "mcp"]
    if skill:
        args.append("--skill")
    return args


def codex_prompt(task: str, delivery: Discovery) -> str:
    # Keep the task identical while varying how Codex learns about the guide.
    hint = {
        "local": f"Use the mdrefit skill at {SKILL} and its references as needed. ",
        "resource": "Read skill://mdrefit/SKILL.md via MCP and use its references as needed. ",
        "automatic": "",
    }[delivery]
    return (
        f"{hint}Use the workspace files and mdrefit CLI or MCP. Do not inspect mdrefit "
        "source code or search parent directories.\n\n"
        f"{task}"
    )


def run_codex(
    name: str,
    workspace: Path,
    task: str,
    *,
    stash: pytest.Stash,
    schema: type[BaseModel] | None = None,
    discovery: Discovery | None = None,
) -> tuple[str, Stats]:
    """Save this case's latest prompt, unabridged trace, stderr, answer and usage."""
    codex = shutil.which("codex")
    mdrefit = shutil.which("mdrefit")
    assert codex, "Install Codex CLI"
    assert mdrefit, "Run via just eval"
    output = ROOT / "work/evals" / name
    output.mkdir(parents=True, exist_ok=True)
    prompt = codex_prompt(task, discovery or "local")
    (output / "prompt.txt").write_text(prompt, encoding="utf-8")
    trace = output / "trace.jsonl"
    answer = output / "answer.txt"
    answer.write_bytes(b"")
    stats_path = output / "stats.json"
    stats_path.unlink(missing_ok=True)
    # Keep stock Codex CLI behavior. Of ~10k startup tokens, removing personality
    # saved under 1k and replacing the default instructions saved about 3k.
    config = {
        "allow_login_shell": False,
        "project_doc_max_bytes": 0,
        "skills.include_instructions": False,
        "suppress_unstable_features_warning": True,
        "mcp_servers.mdrefit.command": mdrefit,
        "mcp_servers.mdrefit.args": server_args(workspace, skill=discovery is not None),
        "mcp_servers.mdrefit.required": True,
        "mcp_servers.mdrefit.env_vars": ["MDREFIT_STATE_DIR"],
    }
    command = [
        codex,
        *WINDOWS,
        "-a",
        "never",
        "exec",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
        "--no-subagents",
        "--skip-git-repo-check",
        "--sandbox",
        "workspace-write",
        "--model",
        MODEL,
        "--effort",
        EFFORT,
        "--disable",
        "apps",
        "--disable",
        "plugins",
        "--disable",
        "memories",
        "--enable",
        "skip_host_skill_discovery",
        "--json",
        "-o",
        str(answer),
    ]
    for key, value in config.items():
        command.extend(["-c", f"{key}={json.dumps(value)}"])
    if schema:
        schema_path = output / "schema.json"
        schema_path.write_text(
            json.dumps(schema.model_json_schema(), indent=2), encoding="utf-8"
        )
        command.extend(["--output-schema", str(schema_path)])
    start = time.monotonic()
    with trace.open("wb") as stdout, (output / "stderr.txt").open("wb") as stderr:
        try:
            result = subprocess.run(
                [*command, "-"],
                input=prompt.encode(),
                cwd=workspace,
                stdout=stdout,
                stderr=stderr,
                timeout=120,
                check=False,
            )
        except subprocess.TimeoutExpired:
            result = None
    stats = summarize(trace, timed_out=result is None)
    report = {
        **stats,
        "model": MODEL,
        "effort": EFFORT,
        "seconds": round(time.monotonic() - start, 2),
        "exit_code": result.returncode if result else None,
    }
    stats_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    stash[GRADE] = stats_path
    if result is None:
        pytest.fail(f"Codex exceeded 120 seconds. See {output}")
    assert result.returncode == 0, f"Codex failed. See {output}"
    return answer.read_text(encoding="utf-8").strip(), stats
