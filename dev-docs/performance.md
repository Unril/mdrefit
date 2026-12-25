# Performance benchmarks

Use the [workflow benchmarks](../tests/benchmarks/workflows.py) to measure the shared Markdown engine on repeatable inputs. They run separately from the ordinary test, coverage and mutation suites and require no live MCP clients or model calls.

## Run and compare

- `just benchmark` records five timed rounds per case after one warm-up. It displays the median and interquartile range and saves all samples and statistics to `work/tmp/benchmarks/timing.json`.
- `just profile` repeats the cases with an additional cProfile pass, saving the ranked functions to `work/tmp/benchmarks/profile.json` and complete call graphs as `profile-*.prof` in the same directory.
- `just hotspots` reads the complete `profile-*.prof` files to show the five highest self-time functions and five highest cumulative-time mdrefit call paths per case. Pass individual profile paths to inspect a subset.
- `just benchmark -k update` or `just profile -k rename` selects a subset. See `just` for available recipes.

Keep separate timing reports when comparing an optimization.

```sh
just benchmark --benchmark-json=work/tmp/benchmarks/before.json
just benchmark --benchmark-json=work/tmp/benchmarks/after.json
just benchmark-compare work/tmp/benchmarks/before.json work/tmp/benchmarks/after.json
```

Compare medians and dispersion on the same machine, with the same inputs and dependency versions. Check which source is the reference in the comparison table. Repeat noisy measurements. Use the timing run to measure changes and the profile run to explain them. There are no fixed timing thresholds. By default, each run overwrites its report and matching call graphs. After a focused run, the default hotspot command also includes profiles retained from previous runs.

## Workloads

| Workflow | Input |
| - | - |
| Ignore scan | 2 or 20 directories of 103 Markdown files each, nested rules, a pruned build directory and 0 or 300 extra root patterns |
| Malformed link scan | 800 or 1,600 unclosed link destinations in one paragraph (`open` and `inner-link`) |
| Titled links | One paragraph with 2,000 protected link titles and one ordinary link |
| Tree query (`query -F tree`) | 100 or 500 sections, each with a child heading, list and fenced example |
| Update, preview/apply/undo | One section body in the same 100- or 500-section documents |
| Copy and move, preview/apply/undo | One subtree between two documents with 300 sections each |
| Directory rename, preview/apply/undo | 20 or 100 referring documents and an outbound relative link |
| Group archive, preview/apply/undo | Five interlinked files and one index pointing to all five |
| V4A patch, preview/apply/undo | Replace a checklist item and insert a sibling in a guide with 100 preceding sections |
| Heading move, preview/apply/undo | Extract Authentication from a 100-section guide to a new subdirectory and repair links in both directions |
| Literal replacement, preview/apply/undo | 20 or 100 files with prose, inline code and a fenced example (`UpdateScope.PROSE` replaces prose while skipping inline code and fences). |

Edit workflows include full diff rendering, real file publication, correctness checks and restoration of the original bytes. Fixture construction is outside the measurement. Each test reuses one `Backend.for_workspace(root)` against the same warmed workspace (successful `undo` deletes its transaction record). The tree-query case measures `query_vfs` / `mdrefit query -F tree` parsing and rendering from a single document in `FileSystem` (replacing the retired `outline` command). These measurements cover the engine locally, including disk I/O, and exclude MCP transport and model latency.

## Diagnose hotspots

The profile JSON contains a cumulative-time shortlist. The hotspot command ranks the complete function statistics from the binary profiles, including functions missing from the JSON report. Inspect cumulative time for expensive call paths, self time for expensive function bodies, and call counts for repeated work. Times refer to the additional profiling invocation.

Open a full `.prof` file with `uv run python -m pstats PATH` to inspect callers for more context. Reproduce the timing benchmark after an optimization.
