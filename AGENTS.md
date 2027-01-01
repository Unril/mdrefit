# Repository Guidelines

`mdrefit` refactors Markdown through CLI and MCP adapters. Both preview edits by default and share one engine and retained history.

## Design Principles

- Fix misplaced behavior when you notice it. Put rules about one value on its type and algorithms over several values in the module that owns their shared rules. Path rewriting belongs with paths, ordered relocation effects with changes and diagnostic fields with errors. Keep the engine and backend focused on coordination. Remove forwarding wrappers and duplicate implementations.
- Start from concrete use cases. Ask what would break with the simpler solution and for whom. Prefer existing libraries. Avoid guards for impossible cases. Cache reads, parses and maps within one pass.
- You may change public APIs. Ignore backward compatibility unless the user requires it. Keep CLI, MCP, Python APIs and stored data consistent. Update callers, tests and docs together. Remove superseded formats, abstractions, fields and code without aliases, shims or migrations.
- Support each operation across all meaningful virtual paths, including opaque files, frontmatter and closing definitions. Restrict operations only for physical or CommonMark constraints. Explain validation failures and suggest valid choices.
- Discuss proposals in chat unless the user requests a file or documentation change. Discuss unsupported use cases first. Reserve `dev-docs/` for current behavior and agreed decisions. Label unimplemented decisions. Update the relevant contracts there before changing behavior.

## Project Structure

Before changing an area, read the matching section of the [task reference](dev-docs/agent-reference.md). Put details that change with the implementation or tooling there. Link to the owning source for inventories.

- [Code and architecture](dev-docs/agent-reference.md#code-and-architecture) for layer boundaries, source layout, errors and imports.
- [CLI and MCP](dev-docs/agent-reference.md#cli-and-mcp) for operation inputs, adapter differences, schema budgets and output.
- [Queries, previews and generated content](dev-docs/agent-reference.md#queries-previews-and-generated-content) for jq, traversal, lazy loading, diffs and audits.
- [Editing and link repair](dev-docs/agent-reference.md#editing-and-link-repair) for no-ops, transfers, headings, conflicts, links and text fidelity.
- [Storage, history and rollback](dev-docs/agent-reference.md#storage-history-and-rollback) for state, limits, locking, publication, replay, undo and recovery.
- [Tests and snapshots](dev-docs/agent-reference.md#tests-and-snapshots) for test placement, fixtures and assertions.
- [Documentation and generation](dev-docs/agent-reference.md#documentation-and-generation) for walkthroughs, public pages, diagrams, generated references and the portable skill.
- [Development and validation](dev-docs/agent-reference.md#development-and-validation) for prerequisites, environment settings, checks, CI, updates and cleanup.
- [Optional diagnostics](dev-docs/agent-reference.md#optional-diagnostics) for mutation testing and semantic clone scans.

## Safety, Rollback, and Undo Invariants

- Assume one user on a trusted local laptop. Keep paths virtual through planning. Plain workspace reads need no store. Never create `.mdrefit/` inside user workspaces.
- Allow reads and copies from anywhere the user can read, including external paths, symlinks, junctions and hard links. Stop directory cycles. Copy contents into independent entries.
- Keep mutations inside the workspace. Never write through symlinks or junctions, including link repairs, move sources and undo. Match names exactly on every platform and check physical occupancy separately.
- Plan ordered steps on one draft. Validate before skipping satisfied steps. Register one immutable review unless the edit has no net effect. Never amend an ID or nest edits. Keep previews concise and highlight unexpected effects. Selecting or filtering output must not change the edit.
- Preserve unrelated edits, Markdown structure, significant whitespace and unrelated bytes. Reject the entire apply or undo before writing if it would exceed the review. Recheck live files immediately before replacement. Handle Ctrl+C and MCP cancellation.
- Reverse only verified writes. Never overwrite another writer's changes. If restoration is uncertain or recording the published result fails, block replay and report the uncertainty. Exercise schema resets in temporary state directories only.

## Build, Test, and Development

Run `just` without arguments at the repository root to see available recipes and their descriptions. Reuse a matching recipe before assembling an ad hoc command or writing a script. Use `just --show <recipe>` to inspect what it runs.

Keep temporary plans and reports under ignored `work/`. Group recipes by task. Keep nontrivial logic in portable Python scripts under `scripts/` and limit platform-specific shell syntax to argument forwarding and exit codes.

Run affected checks during development. Reuse passing results and independent review for unchanged work. Reassess review when repairs change scope or risk. Skip redundant checks and troubleshooting of optional tools once the question is answered.

Run `just check-all` before handoff. Rerun failed stages directly during repairs, then rerun the full check. Use `just check-all --verbose` for live output.

## Coding Style, Testing, and Commits

- Use four spaces, `snake_case` functions and variables, `PascalCase` types, strict typing, `StrEnum`, `kw_only=True` for easily swapped dataclass arguments and immutable values such as `frozendict` and `tuple`. Use functions for independent algorithms and coordination.
- Use lowercase hyphenated Markdown filenames except conventional names such as `README.md`. Prefer lists when table cells would contain literal `|` characters.
- Give each behavior one test home. Assert observable results and typed errors without coupling tests to draft internals. Use real temporary workspaces for publication, locking and storage. Copy shared fixtures before writing.
- Use focused imperative commit subjects such as `Document local setup`. Explain motivation, behavior and checks in PRs. Show before and after examples for Markdown output changes.
