"""Report every validation stage even when an earlier check fails."""

import subprocess
import sys

TARGETS = (
    "dev-docs",
    "README.md",
    "AGENTS.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "CHANGELOG.md",
)


def main() -> int:
    links = [sys.executable, "-m", "mdrefit", "query"]
    checks = {
        "check": ["just", "check"],
        "md-check": ["just", "md-check"],
        **{
            path: [
                *links,
                path,
                "-s",
                ".audit.broken[]",
                "--fail-if-any",
                "-F",
                "ndjson",
            ]
            for path in TARGETS
        },
    }
    results: dict[str, int] = {}
    for name, command in checks.items():
        print(f"=== {name} ===", flush=True)
        results[name] = subprocess.run(command, check=False).returncode
    print("Exit codes:", " ".join(f"{name}={code}" for name, code in results.items()))
    return int(any(results.values()))


if __name__ == "__main__":
    sys.exit(main())
