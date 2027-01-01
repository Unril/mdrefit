# Performance benchmarks

Use the [workflow benchmarks](../tests/benchmarks/workflows.py) to measure the shared Markdown engine on repeatable inputs. They run separately from the ordinary test, coverage and mutation suites and require no live MCP clients or model calls.

## Run and compare

- `just benchmark` records five timed rounds per case after one warm-up. It displays the median and interquartile range and saves all samples and statistics to `work/tmp/benchmarks/timing.json`.
- `just profile` repeats the cases with an additional cProfile pass, saving the ranked functions to `work/tmp/benchmarks/profile.json` and complete call graphs as `profile-*.prof` in the same directory.
- `just hotspots` reads the profiles listed in the latest `profile.json`. It shows the five highest self-time functions and five highest cumulative-time mdrefit call paths per case. Pass individual `.prof` paths to inspect a different selection.
- `just benchmark -k update` or `just profile -k rename` selects a subset. See `just` for available recipes.

Record the baseline before changing the code. Note the revision or local changes you measured.

```sh
just benchmark --benchmark-json=work/tmp/benchmarks/before.json
```

Apply the optimization and keep `before.json`. Record the new revision or change, then measure again and compare both reports.

```sh
just benchmark --benchmark-json=work/tmp/benchmarks/after.json
just benchmark-compare work/tmp/benchmarks/before.json work/tmp/benchmarks/after.json
```

Compare medians and dispersion on the same machine, with the same inputs and dependency versions. Check which source is the reference in the comparison table. Repeat noisy measurements. Use the timing run to measure changes and the profile run to explain them. There are no fixed timing thresholds. By default, each run overwrites its report and matching call graphs.

## Workloads

| Workflow | Input |
| - | - |
| Ignore scan | 2 or 20 directories of 103 Markdown files each, nested rules, a pruned build directory and 0 or 300 extra root patterns |
| Malformed link scan | 800 or 1,600 unclosed link destinations in one paragraph (`open` and `inner-link`) |
| Titled links | One paragraph with 2,000 protected link titles and one ordinary link |
| Heading paths and line numbers with jq | 100 or 500 sections, each with a child heading, list and fenced example |
| Update, preview/apply/undo | One section body in the same 100- or 500-section documents |
| Copy or move, measured separately | One subtree between two documents with 300 sections each |
| Document merge, preview/apply/undo | One donor with 20 or 100 top-level sections, each with a nested heading, list and fenced example, appended under an existing H1 |
| Directory rename, preview/apply/undo | 20 or 100 referring documents |
| Group archive, preview/apply/undo | Five interlinked files and one index pointing to all five |
| V4A patch, preview/apply/undo | Replace a checklist item and insert a sibling in a guide with 100 preceding sections |
| Heading move, preview/apply/undo | Extract Authentication from a 100-section guide to a new subdirectory and repair links in both directions |
| Literal replacement, preview/apply/undo | 20 or 100 files with prose, inline code and a fenced example (`UpdateScope.PROSE` replaces prose while skipping inline code and fences). |

Fixture setup is outside the measurement. The timed work depends on the workflow.

- Each edit case first verifies the published and restored bytes outside the timed rounds. Each round starts with fresh history and measures full diff preparation, publication and undo on real files.
- The ignore scan and heading query reuse a `VfsQuery` and construct a fresh `FileSystem` on each iteration. The scan selects `traverse_fs | documents | .path`. The heading query returns section paths and line numbers from one document.
- The paragraph benchmarks scan in-memory strings.

The measurements exclude MCP transport and model latency. Earlier tree and ignore benchmarks traversed different nodes or produced different output. Compare timings only for equivalent workloads.

The historical runs below used different [history policies](./architecture.md#persistence-expiration-and-independent-undo) and timed some checks. The old combined copy and move case has no direct equivalent in the current suite.

## Windows comparison on 2026-12-26

The table shows selected medians in milliseconds on the same host with Python 3.15.3. The saved baseline predates the repository squash. Both current runs used the same checkout outside the sandbox. The focused run repeated ten slower cases. Five of those medians appear here. A dash means no focused result is shown for that row.

| Workflow | Baseline `c5cde3d` | Full `949ef3b` | Focused `949ef3b` |
| - | -: | -: | -: |
| Large ignore scan | 2,062 | 2,075 | - |
| Rename, 100 referrers | 2,336 | 2,232 | - |
| Replace, 100 files | 2,713 | 2,779 | - |
| Titled links | 93 | 165 | 129 |
| Inner links, 1,600 malformed destinations | 57 | 102 | 72 |
| Tree query, 500 sections | 234 | 430 | 288 |
| Update, 500 sections | 1,085 | 1,253 | 1,297 |
| Copy and move | 3,682 | 4,358 | 4,108 |

The initial sandbox run took 5,410 ms for the large ignore scan and 4,119 ms for rename. Both returned close to baseline outside it. Parsing and tree queries remained slower across repeats, with substantial variation. Profile titled links and tree queries on an idle host before attributing the difference to a code change. These measurements are diagnostic, with no pass/fail threshold.

## Diagnose hotspots

The profile JSON contains a cumulative-time shortlist. The hotspot command ranks the complete function statistics from the binary profiles, including functions missing from the JSON report. Inspect cumulative time for expensive call paths, self time for expensive function bodies, and call counts for repeated work. Times refer to the additional profiling invocation.

Open a full `.prof` file with `uv run python -m pstats PATH` to inspect callers for more context. Reproduce the timing benchmark after an optimization.

Use the workload that triggers the symptom. Compare call counts before changing cache lifetimes or adding indexes.

| Symptom | What to check in the profile |
| - | - |
| Folder rename slows down with many referring pages | Look for repeated parsing and link scans of unchanged documents within one pass. Check that link-free pages skip parsing and that revision reads use the observed file size. |
| Replacement cost grows rapidly with match count | Check whether each match rebuilds the entire address map or walks every section. Collect offsets in one forward pass and refresh addresses only when headings or paths change. |
| A file listing reads Markdown | Start with a directory root, `traverse_fs` and only `path`, `kind` and `n_bytes`. Expect zero content reads. Format fields need bytes, line and character counts need text, and sections need Markdown parsing. Check [field loading](./architecture-contracts.md#query-field-loading) before adding a cache. |
| Directory traversal repeats filesystem work | Look for repeated metadata calls and ignore-rule parsing. Reuse observations within a pass while retaining live checks before each visible write. |
| A short CLI pipeline spends most of its time starting up | Profile imports separately. Keep MCP startup and optional renderers off the plain data path. |

See the [read contract](./architecture-contracts.md#read-only-vfs-query-layer) and [storage contract](./architecture-contracts.md#physical-storage-and-guarded-publication) for the checks an optimization must preserve.
