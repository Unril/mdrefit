"""Show mutmut activity in this environment without touching the running job."""

import sys
from contextlib import suppress
from datetime import datetime
from pathlib import Path

import psutil


def launchers() -> list[psutil.Process]:
    """Match the Windows executable or the POSIX Python entry-point script."""
    scripts = Path(sys.executable).parent
    matches: list[psutil.Process] = []
    for process in psutil.process_iter():
        try:
            if sys.platform == "win32":
                if Path(process.exe()) == scripts / "mutmut.exe":
                    matches.append(process)
            elif str(scripts / "mutmut") in process.cmdline()[:2]:
                matches.append(process)
        except psutil.AccessDenied, psutil.NoSuchProcess:
            continue
    return matches


def main() -> None:
    roots = launchers()
    if not roots:
        print("No mutmut launcher visible in this environment.")
    for root in roots:
        try:
            workers = root.children(recursive=True)
        except psutil.AccessDenied, psutil.NoSuchProcess:
            continue
        print("    PID  Started   CPU seconds  Process")
        for process in [root, *workers]:
            try:
                times = process.cpu_times()
                started = datetime.fromtimestamp(process.create_time()).astimezone()
                print(
                    f"{process.pid:7}  {started:%H:%M:%S}  {times.user + times.system:11.2f}  {process.name()}"
                )
            except psutil.AccessDenied, psutil.NoSuchProcess:
                continue

    cache = Path("work/tmp/mutants")
    writes: list[tuple[float, str]] = []
    for path in cache.rglob("*"):
        if path.name.endswith(".py.meta") or path.name == "mutmut-stats.json":
            with suppress(FileNotFoundError):
                writes.append((path.stat().st_mtime, path.name))
    for timestamp, name in sorted(writes, reverse=True)[:3]:
        print(
            f"{datetime.fromtimestamp(timestamp).astimezone():%Y-%m-%d %H:%M:%S}  {name}"
        )


if __name__ == "__main__":
    main()
