# mdrefit task reference

Use the section linked from [AGENTS.md](../AGENTS.md) for your task. Update the relevant section when a command, interface or file location changes. Link to the owning contract for full schemas and protocols.

## Code and architecture

- Start with [layer boundaries](architecture.md#layered-architecture) and the [module map](module-layout.md#layer-to-module-mapping). Within `src/mdrefit/`, put adapter logic in `cli/` or `mcp/` and read-only jq projections in `jq/`. The backend resolves roots and history, storage checks and publishes files, persistence owns SQLite and adapters format results.
- Keep `EditId`, `EditRef` and size limits in [common.py](../src/mdrefit/common.py). Keep drafts, change sets, `FileBatch` and `PhysicalEvidence` internal.
- Expected failures derive from `MdrefitError` in [errors.py](../src/mdrefit/errors.py). Propagate input errors and planning conflicts. For stale reviews preserve the reason from the [error taxonomy](architecture-contracts.md#unified-error-taxonomy).
- Use `__lazy_modules__` with ordinary imports until pyscn can parse `lazy import` and `lazy from` ([pyscn #917](https://github.com/ludo-technologies/pyscn/issues/917)).
- To trace behavior across layers, start with [user stories](use-cases.md#user-stories), the [scenario index](architecture-scenarios.md#scenario-index), [domain diagrams](architecture-contracts.md#pure-virtual-domain-and-operations) or the [dependency graph](module-layout.md#intra-package-dependency-graph).

## CLI and MCP

- [Prepare edits](cli-mcp-design.md#preparing-and-previewing-edits) with a nonempty operation array or CLI steps separated by standalone `+`. Inspect the saved review with `query`.
- For `move`, `copy`, `remove` and `update`, parse CLI path arguments or a nonempty JSON `paths` array of strings into `VfsPath` values. Expand in order with identical arguments. Use separate steps for different destinations. `insert` takes a destination and content.
- Only MCP accepts V4A `patch` hunks on a document, direct section body or `@references`. Apply normal review, link checks and undo. The CLI supports contextual updates and complete patch export with `-F patch`.
- Expose `query(root, select, skip, limit, workspace)`, `prepare_edit(operations, select, workspace)`, `apply_edit` and `undo_edit` by default. Register `workspace` only with `--workspace-tool` and publish the [packaged skill](cli-mcp-design.md#agent-skill) only with `--skill`. Keep responses and [tool schemas](cli-mcp-design.md#mcp-implementation-notes) compact. Check [MCP tests](../tests/mcp/) and [adapter differences](cli-mcp-design.md#cli-vs-mcp-surface-overview).
- [CLI data commands](query-and-preview.md#query-output-formats) default to `text` on terminal stdout and `ndjson` elsewhere. Use `-F raw` for exact exports. Summarize successful apply or undo on one line in human-readable output, with warnings separate. Preserve structured JSON and [MCP responses](cli-mcp-design.md#tool-signatures-and-response-types). Check [exit codes](../docs/src/content/docs/reference/cli.md#exit-codes) and [error formatting](cli-mcp-design.md#error-formatting-and-exit-codes).

## Queries, previews and generated content

- Query [one node or edit](query-and-preview.md#views-and-scope). Select before rendering. Keep [whole-record summaries](query-and-preview.md#query-record-reference) independent of field loading. Match backlinks to the exact target. Only broken-link audits continue after read failures, with [skipped-path diagnostics](architecture-contracts.md#query-views-and-scan-metadata).
- In [diffs](query-and-preview.md#preview-and-diff-formats), clip long lines and preserve the edges of long changes in `.trimmed` only. Never truncate a patch.
- Share jq helpers across queries and generation. `traverse_fs` descends only through directories. `traverse` also visits headings and blocks. Depth limits count steps from the input. Keep [workspace depths](query-and-preview.md#node-fields) stable and `depth = depth_fs + depth_h`. Scan the full addressed subtree for `.audit` regardless of pagination.
- [Filesystem traversal](architecture-contracts.md#query-field-loading) lists paths and sizes without reading listed files. Markdown traversal needs only structural parsing. Defer metadata decoding, inline analysis and link discovery until needed. Inspect `bom`, `newline` and `final_newline` from bytes even for unsupported line endings. Count `n_chars` and `n_lines` without Markdown parsing.
- Generate from the current draft and recheck text on replay. Bind `md_link` and `toc` to each step's receiving document. Use [`md_link_from`](query-and-preview.md#built-in-jq-helpers) for an explicit origin. Keep generation independent of CLI formatting. Reject zero-result replacements. Separate written links from resolved targets.

## Editing and link repair

- Validate before [skipping satisfied steps](query-and-preview.md#skipped-steps). Report skips once and omit them from replay. If all skip or the final effects cancel, return `noop` without an ID or history. Missing transfer or update sources, unmatched text and ambiguous or unsafe paths still fail.
- Pin the [rename or merge decision](architecture-contracts.md#move-endpoints) at preview. Warn on append, naming both paths and whether the source survives. Preserve reference targets and unrelated metadata. Reject incompatible frontmatter. Compose removal and move to discard metadata.
- Enforce H1-H6 with `ConflictError(Reason.CONSTRAINT)` outside that range. Preserve levels and gaps. Never infer a title from a filename or donor count. Change levels only for explicit edits or required relationships. Shift only the incoming subtree, uniformly and as little as necessary. Follow the transfer rules for incoming H1/H2 style.
- Moves, copies, inserts and heading updates default to `repair_links=True`. Check inbound links when paths or existing anchors can change or removals can leave links dangling. Follow [reference resolution](architecture-contracts.md#reference-resolution) for lazy scans and opt-outs.
- Reject the whole apply or undo before writing (`FILE_CHANGED` / `UNDO_FILE_CHANGED`) if ownership, placement, scoped match sets, repeated headings or required link repairs fall outside the review. On extraction or copy undo, delete a created file only if it has no independent additions. Warn about remaining file-level inbound links. With link repair enabled, reject new fragment links to a moving section with `UNDO_FILE_CHANGED`.
- Store immutable strings. Default new files to LF and inherit uniform line endings on single-donor extraction or copy. Ignore insignificant trailing prose spaces only for matching and duplicate checks. Warn before rewriting mixed endings as LF. Keep LF on successful undo and restore original bytes on rollback.

## Storage, history and rollback

- Keep [state](cli-mcp-design.md#transaction-persistence) in `~/.mdrefit/` unless `MDREFIT_STATE_DIR` overrides it. Store `state.db` and `locks/<hash>.lock` there. Use `WorkspaceLock`, SQLite WAL and ordinary flushes. Exclude `fsync`, crash recovery and distributed coordination. Use a single `PRAGMA user_version` reset for schema changes.
- Apply [scan exclusions](architecture-contracts.md#virtual-workspace-port-and-draft) before following links. Directory removal must account for ignored entries and refuse them unless `include_ignored_glob` matches.
- Apply the [file and undo limits](architecture-contracts.md#file-size-and-undo-limits) from [common.py](../src/mdrefit/common.py) to reads, rewrites, removal snapshots and retained data. Allow metadata listing and warn on unchanged relocation of oversized files. Estimate the edit budget from retained inputs and restoration data. Avoid duplicate blobs and extra serialization.
- Both adapters validate [edit references](cli-mcp-design.md#edit-references) before opening the workspace. Resolve once under the workspace lock and return full IDs for retries.
- Follow the [transaction lifecycle](architecture.md#immutable-transaction-lifecycle-apply-undo-and-rollback) and [store matrix](architecture-contracts.md#store-lifecycle-edge-case-matrix). Undo pending edits without workspace I/O. Retain committed effects for independent undo. Revalidate pending and undone edits before inspection or apply. Verify committed effects on path reads and apply retries.
- If restoration is uncertain or recording a published result fails, keep `busy=1`, block replay of that ID and report `EDIT_INCOMPLETE` with known `uncertain_paths`. Keep user guidance in [Incomplete edits](../docs/src/content/docs/concepts/safety-and-transactions.md#incomplete-edits). Trace failures through [publication](architecture.md#publication-and-failure), the [publication guard](architecture-contracts.md#publication-guard) and the [partial write scenario](architecture-scenarios.md#s15-publication-fails-after-a-receiver-write).
- Only GC removes ordinary history. Apply [retention and locking](architecture-contracts.md#history-retention-and-garbage-collection) to incomplete edits too.

## Tests and snapshots

- See [evaluation strategy](evals.md) for offline harness tests, paid Atlas runs and SkillEvaluator checks.
- Find saved traces with `rg --files --no-ignore -g 'trace.jsonl' work/evals`. Use `just eval-report work/evals/rename` for a compact summary. For broad searches prefer file names, counts and targeted excerpts such as `rg -n -o -m 1 'DECODE_ERROR.{0,80}' work/evals/rename/trace.jsonl`.
- Follow the [test layout](module-layout.md#test-and-fixture-layout). Keep domain invariants in `tests/domain/` and lifecycle, reference resolution and recovery in `tests/backend/`. Exercise `plan()` and immutable transaction states. Assert typed errors via `tests.assertions`.
- Under both `tests/cli/` and `tests/mcp/`, isolate components in `unit/`, test `main(argv)` or FastMCP clients against `tests/fakes.py` in `integration/`, and write command or tool sequences against real temporary workspaces in `e2e/`. Copy `tests/fixtures/workspace/` before writing.
- Keep stable structured responses and multiline output visible with `inline_snapshot.snapshot`. Match only dynamic fields with `dirty_equals`. Assert file effects and ID reuse directly. Run `just test -n 0 {path} --inline-snapshot=report` for detailed diffs. Parallel runs still check equality. Review expected changes before updating snapshots.

## Documentation and generation

- Check walkthroughs against [generated CLI help](../docs/src/content/docs/reference/cli.md) and the running version. Write plain Markdown in `docs/src/content/docs/` with fenced Mermaid and root-relative `/mdrefit/.../` links. Exclude MDX, raw HTML, JSX and links to `dev-docs/`. Consult [Astro configuration](../docs/astro.config.mjs) for plugins and [starlight-codeblocks](https://ewels.github.io/starlight-codeblocks/llms.txt) when editing examples.
- Edit [source templates](../docs-source/) for the README, guides, references and skill pages when a matching template exists. Add one placeholder such as `<!-- {cli.query} -->` per line. Edit other pages directly. Keep CLI flags in Cyclopts, MCP inputs in tool schemas and jq knowledge in [the jq catalogue](../docs-source/jq/). See [reference generation](cli-mcp-design.md#startup-and-checks).
- [cli-examples.yaml](../docs-source/cli-examples.yaml) owns Project Atlas commands, explanations, full expected streams and expected edit states. Place [workflow IDs](../CONTRIBUTING.md#checks-before-opening-a-pr) in Markdown. Keep one-off illustrations there. See [skill sources](cli-mcp-design.md#startup-and-checks) before editing a [portable skill](../src/mdrefit/skills/mdrefit/SKILL.md) reference.
- Run `just docs` to regenerate output. Review the Markdown diff and run `just test tests/docs tests/cli/e2e/test_documented_queries.py tests/cli/e2e/test_documented_workflows.py tests/cli/e2e/test_documented_skill.py` to check the documentation and examples. Run `just docs-check` for Astro, `just docs-build` for the site and `just icons` for branding assets.
- Skip diagram checks for prose-only edits. After diagram changes check syntax once if project checks leave it uncovered. Render only for requested visual review or a specific layout issue.

## Development and validation

Check [prerequisites](../CONTRIBUTING.md#prerequisites) and run `just` at the repository root for current [recipes](../justfile). Keep normal uv sync behavior. Use `UV_NO_SYNC=1` only on request or for diagnosis. Never relocate `UV_CACHE_DIR`. If resync loses wheel files or `py.typed` stubs, ask the user to rebuild the uv cache.

- Use `just format` for Ruff and dprint, `just types` for Python and `just test -n 0 {path}` for serial tests. Check whitespace with `git diff --check` and `git diff --cached --check`.
- On Windows, run `just test-wsl` to execute the `src/` test suites inside a reusable WSL2 `~/.cache` staging directory (on ext4 alongside the `uv` cache) with Linux permissions and symlinks (pass `--clean` to rebuild the staging directory and Linux `.venv`).
- For Markdown, run `just md-check {path}` and `just mdrefit query {path} -s '.audit.broken[]' --fail-if-any`.
- `just check` stops at the first failed workflow, static check, test suite or site check. The [final check](../scripts/check_all.py) also runs Markdown lint and each link audit independently and lists failed stages with their exit codes. Use `just check-all -v` or `just check --verbose` for live output. Keep tool commands in the [recipes](../justfile) shared by both modes. Any pytest flag selects native pytest output.
- After editing GitHub workflows or [Dependabot](../.github/dependabot.yml), run `just test tests/test_github_workflows.py` and `just workflows`. See [CI guidance](ci-and-publishing.md#dependency-updates-and-code-scanning).
- See [documentation dependency updates](../CONTRIBUTING.md#updating-documentation-dependencies) for routine updates and the separate Astro upgrader. Both `just update` and `just actions-update` [rewrite action pins in place](../CONTRIBUTING.md#updating-github-actions).
- `just clean` removes caches, build outputs and `docs/node_modules` but preserves `.venv`, `work/` and mutation results. Use `just mutate-clean` only for an explicitly requested reset.

## Optional diagnostics

- `just mutate run` targets domain, backend, CLI and MCP tests with deterministic Hypothesis examples. Repeat `just mutate-status` in another terminal to compare worker CPU seconds and cache timestamps. Coverage runs under "Generating mutants" before the first result. Check `just mutate results` and fixture-change warnings before trusting cached verdicts.
- For a semantic clone scan, load the model named by `semantic.model` in [the jscpd config](../.jscpd.json) in LM Studio and start the local server at `semantic.url`. Run `uv run jscpd --semantic --reporters ai` from the repository root for the configured source and test paths.
