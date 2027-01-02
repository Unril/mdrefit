"""Run src/ tests inside a reusable WSL2 Linux staging directory under ~/.cache."""

import hashlib
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TARGETS = ("tests/domain", "tests/backend", "tests/cli", "tests/mcp")
DOC_TEST_IGNORES = (
    "--ignore=tests/cli/e2e/test_documented_queries.py",
    "--ignore=tests/cli/e2e/test_documented_workflows.py",
    "--ignore=tests/cli/e2e/test_documented_skill.py",
)
DOC_TEST_DESELECT = (
    "--deselect=tests/cli/integration/test_output_formats.py::"
    "test_output_formats_doc_matches_cli_literals_and_defaults"
)
DOC_TEST_NAMES = (
    "test_documented_queries.py",
    "test_documented_workflows.py",
    "test_documented_skill.py",
    "test_output_formats_doc_matches_cli_literals_and_defaults",
)
DEFAULT_PYTEST_ARGS = (
    "-q",
    "-rfEs",
    "-n",
    "6",
    "--maxschedchunk",
    "8",
    "--tb=short",
)
_VALUE_OPTIONS = frozenset(
    {
        "-k",
        "-m",
        "-n",
        "-o",
        "-p",
        "-c",
        "-W",
        "--tb",
        "--dist",
        "--maxschedchunk",
        "--maxfail",
        "--durations",
        "--hypothesis-profile",
        "--ignore",
        "--deselect",
        "--dist-dir",
        "--rootdir",
        "--basetemp",
        "--junitxml",
        "--cov",
        "--cov-report",
    }
)

# Use -rlt (not -a/-p) so DrvFS 0777 bits do not break POSIX permission tests,
# anchor excludes to avoid matching tests/fixtures/workspace/docs/, and keep
# Linux __pycache__/ warm by omitting --delete-excluded.
_WSL_SCRIPT = """\
PATH="$HOME/.local/bin:/home/linuxbrew/.linuxbrew/bin:$PATH"
export PATH
for tool in wslpath rsync uv; do
  command -v "$tool" >/dev/null 2>&1 || {
    printf 'Missing required tool in WSL: %s\\n' "$tool" >&2
    exit 1
  }
done
src=$(wslpath -u "$1")
stage="${XDG_CACHE_HOME:-$HOME/.cache}/$2"
clean=$3
shift 3
if [ "$clean" = 1 ]; then
  rm -rf "$stage"
fi
rm -rf "$stage/tmp"
mkdir -p "$stage/repo" "$stage/state" "$stage/tmp"
rsync -rlt --delete \\
  --exclude='__pycache__/' \\
  --exclude='*.py[co]' \\
  --exclude='.pytest_cache/' \\
  --exclude='.hypothesis/' \\
  --exclude='/tests/evals/' \\
  --exclude='/tests/docs/' \\
  --exclude='/tests/benchmarks/' \\
  "$src/pyproject.toml" \\
  "$src/uv.lock" \\
  "$src/README.md" \\
  "$src/LICENSE" \\
  "$src/src" \\
  "$src/tests" \\
  "$stage/repo/"
cd "$stage/repo"
export UV_PROJECT_ENVIRONMENT="$stage/venv"
export MDREFIT_STATE_DIR="$stage/state"
export TMPDIR="$stage/tmp"
exec uv run --locked --group test pytest "$@"
"""


def stage_name(root: Path = ROOT) -> str:
    """Return the deterministic WSL ~/.cache staging directory name for this checkout."""
    digest = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:8]
    return f"mdrefit-wsl-{digest}"


def _is_explicit_target(arg: str, root: Path) -> bool:
    if arg.startswith("-"):
        return False
    path_part = arg.split("::", 1)[0]
    return (
        path_part == "tests"
        or path_part.startswith(("tests/", "tests\\"))
        or ".py" in path_part
        or (root / path_part).exists()
    )


def _normalize_target(arg: str) -> str:
    path_part, sep, node = arg.partition("::")
    return f"{path_part.replace('\\', '/')}{sep}{node}"


def build_pytest_args(
    options: Sequence[str], *, root: Path = ROOT
) -> tuple[bool, list[str]]:
    """Split --clean from pytest options and apply default src/ targets and doc exclusions."""
    clean = False
    forwarded: list[str] = []
    targets: list[str] = []
    expect_value = False
    for arg in options:
        if expect_value:
            forwarded.append(arg)
            expect_value = False
            continue
        if arg == "--clean":
            clean = True
            continue
        if arg in _VALUE_OPTIONS:
            forwarded.append(arg)
            expect_value = True
            continue
        if _is_explicit_target(arg, root):
            normalized = _normalize_target(arg)
            forwarded.append(normalized)
            targets.append(normalized)
            continue
        forwarded.append(arg)

    pytest_args = [*DEFAULT_PYTEST_ARGS, *forwarded]
    if not targets:
        pytest_args.extend((*DOC_TEST_IGNORES, DOC_TEST_DESELECT, *DEFAULT_TARGETS))
    elif not any(name in target for target in targets for name in DOC_TEST_NAMES):
        pytest_args.extend((*DOC_TEST_IGNORES, DOC_TEST_DESELECT))
    return clean, pytest_args


def main(argv: Sequence[str] | None = None) -> int:
    """Sync src/ and tests/ into WSL ~/.cache and execute pytest via uv."""
    if os.name != "nt":
        raise SystemExit(
            "just test-wsl is for Windows hosts; run 'just test' directly."
        )
    wsl = shutil.which("wsl")
    if wsl is None:
        raise SystemExit("wsl is required on PATH to run WSL tests.")

    args = sys.argv[1:] if argv is None else argv
    clean, pytest_args = build_pytest_args(args, root=ROOT)
    command = [
        wsl,
        "--exec",
        "sh",
        "-eu",
        "-c",
        _WSL_SCRIPT,
        "test_wsl",
        str(ROOT),
        stage_name(ROOT),
        "1" if clean else "0",
        *pytest_args,
    ]
    return subprocess.run(command, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
