"""Rank functions from complete cProfile dumps."""

import sys
from pathlib import Path
from pstats import SortKey, Stats


def show_hotspots(profile: Path) -> None:
    stats = Stats(str(profile))
    print(f"\n{profile.name}\nSelf time (all functions)")
    stats.sort_stats(SortKey.TIME).print_stats(5)
    print("mdrefit cumulative time")
    stats.sort_stats(SortKey.CUMULATIVE).print_stats(r"src[/\\]mdrefit[/\\]", 5)


def main() -> None:
    profiles = [Path(arg) for arg in sys.argv[1:]] or sorted(
        Path("work/tmp/benchmarks").glob("profile-*.prof")
    )
    if not profiles:
        raise SystemExit("No profile files found. Run just profile first.")
    for profile in profiles:
        show_hotspots(profile)


if __name__ == "__main__":
    main()
