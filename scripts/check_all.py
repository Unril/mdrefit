"""Report ordinary checks compactly and replay failed commands in full."""

import re
import shutil
import subprocess
import sys
from time import perf_counter

TEST_COMMANDS = frozenset({"test", "test-evals", "test-wsl"})
CHECKS = (
    "workflows",
    "lint",
    "complexity",
    "deadcode",
    "deps",
    "arch",
    "types",
    "test",
    "docs-check",
    "docs-build",
)
TARGETS = (
    "dev-docs",
    "README.md",
    "AGENTS.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "CHANGELOG.md",
)


def diagnostics(output: str) -> str:
    # Preserve pytest's source locations and multiline warnings.
    warnings = re.search(
        r"^=+ warnings summary =+\n(.*?)(?=^=+ |^-- Docs: |\Z)", output, re.M | re.S
    )
    extra = output[: warnings.start()] if warnings else output
    lines = [
        line
        for line in extra.splitlines()
        if re.search(r"(?i)\b(?:warn(?:ing)?|deprecated|error)\b|⚠", line)
        and "(informational)" not in line
    ]
    if warnings:
        lines.append(warnings[1].strip())
    return "\n".join(lines)


def run(name: str, command: list[str], *, verbose: bool, grouped: bool = False) -> int:
    start = perf_counter()
    if verbose:
        print(f"=== {name} ===", flush=True)
    result = subprocess.run(
        command,
        check=False,
        stdout=None if verbose else subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
    )
    output = result.stdout or ""
    message = output if result.returncode else diagnostics(output)
    if not grouped or verbose or result.returncode or message:
        status = f"FAIL ({result.returncode})" if result.returncode else "OK"
        counts = re.search(r"^([\d,]+ \w+.*) in [\d.]+s", output, re.M)
        details = f" {counts[1]}" if name in TEST_COMMANDS and counts else ""
        print(f"{status} {name} ({perf_counter() - start:.2f}s){details}", flush=True)
    if message:
        print(message.rstrip(), flush=True)
    return result.returncode


def check_links(*, verbose: bool) -> dict[str, int]:
    start = perf_counter()
    failures: dict[str, int] = {}
    for path in TARGETS:
        command = [
            sys.executable,
            "-m",
            "mdrefit",
            "query",
            path,
            "-s",
            ".audit.broken[]",
            "--fail-if-any",
            "-F",
            "ndjson",
        ]
        if code := run(path, command, verbose=verbose, grouped=True):
            failures[path] = code
    if not verbose and not failures:
        print(f"OK links ({perf_counter() - start:.2f}s) {len(TARGETS)} targets")
    return failures


def standalone(name: str, command: list[str]) -> int:
    split = command.index("--")
    options = command[split + 1 :]
    tool = command[:split]
    if name not in TEST_COMMANDS and options in (["-v"], ["--verbose"]):
        return run(name, tool, verbose=True)
    if options and name in {"lint", "types", "docs-check", "docs-build", "workflows"}:
        raise SystemExit(f"Usage: just {name} [-v | --verbose]")
    if any(arg.startswith("-") for arg in options):
        return subprocess.run([*tool, *options], check=False).returncode
    return run(name, [*tool, *options], verbose=False)


def main(argv: list[str]) -> int:
    name, *command = argv or ["check-all"]
    if name not in {"check", "check-all"}:
        return standalone(name, command)

    if command not in ([], ["-v"], ["--verbose"]):
        raise SystemExit(f"Usage: just {name} [-v | --verbose]")
    start = perf_counter()
    failures: dict[str, int] = {}
    just = shutil.which("just") or "just"
    for stage in CHECKS:
        if code := subprocess.run([just, stage, *command], check=False).returncode:
            failures[stage] = code
            break
    if name == "check-all":
        if code := subprocess.run([just, "md-check", *command], check=False).returncode:
            failures["md-check"] = code
        failures.update(check_links(verbose=bool(command)))

    failed = ", ".join(f"{stage}={code}" for stage, code in failures.items())
    result = f"Failed: {failed}" if failures else "All checks passed"
    print(f"{result} ({perf_counter() - start:.2f}s)")
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
