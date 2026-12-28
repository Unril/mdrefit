"""Run CLI entry points in a fresh interpreter and preserve the original output bytes."""

import subprocess
from pathlib import Path


def run_cli(
    executable: Path, cwd: Path, env: dict[str, str], *args: str, expected: int = 0
) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(
        [str(executable), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == expected, (
        args,
        result.returncode,
        result.stdout,
        result.stderr,
    )
    return result
