# Repository Guidelines

`mdrefit` refactors Markdown through reviewed, reversible edits. CLI and MCP share one engine and retained history. Prepare previews the changes and summarizes their effects. Only explicit apply publishes them. Undo reverses verified effects while preserving unrelated edits.

## Design Principles

- Derive the simplest design from concrete use cases. Question existing constraints. Ask what would break for whom, and weigh complexity across code, tests, docs and user workflows.
- Prefer extending or composing existing operations and queries. Add a command or option for a distinct user intent. Favor predictable behavior over implicit shortcuts.
- Before borrowing safeguards from tools that write immediately, identify the risk that remains after preview, explicit apply, conflict checks and undo. Preserve checks that protect unreviewed changes.
- Treat directories, files and addressable Markdown content as one virtual filesystem. Use consistent paths, selection and traversal across queries, edits and generated content. Support operations wherever meaningful. Base restrictions on filesystem or CommonMark constraints, never on helper limitations.
- Apply the same validation, conflict, link repair, undo and error rules to equivalent effects across operations and adapters. Explain failures and suggest valid choices. Let CLI and MCP offer different workflows. Keep MCP schemas and responses compact to conserve model context.
- Fix misplaced behavior in the code you touch. Put rules about one value on its type and shared algorithms in the module that owns their rules. Path rewriting belongs with paths, ordered relocation effects with changes and diagnostic fields with errors. Keep adapters focused on input and presentation and the engine and backend on coordination.
- Prefer existing libraries. Share code when callers follow the same rule and would change together. Remove forwarding wrappers and duplicate implementations. Avoid guards for impossible cases.
- Avoid unnecessary reads and parsing. Reuse reads, parses and maps within a pass while inputs are unchanged. Measure the bottleneck before adding longer-lived caches or alternate execution paths.
- Define public guarantees through observable behavior. Keep internal representations and loading strategies flexible. You may change public APIs unless the user requires compatibility. Update CLI, MCP, Python APIs, stored data, callers, tests and docs together. Remove superseded formats, abstractions, fields and code without aliases, shims or migrations.
- Discuss proposals in chat unless the user requests a file or documentation change. Discuss unsupported use cases first. Reserve `dev-docs/` for current behavior and agreed decisions. Label unimplemented decisions. Update the relevant contracts there before changing behavior.

## Project Structure

Before changing an area, read the matching section of the [task reference](dev-docs/agent-reference.md). Keep durable decisions and invariants here. Put changing implementation and tooling details in the task reference and link to the owning source for inventories.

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
- Assume users keep important documents in Git and can recover manually. Protect uncommitted work. Keep mdrefit independent of Git, with no repository detection or working tree checks.
- Allow reads and copies from anywhere the user can read, including external paths, symlinks, junctions and hard links. Stop directory cycles. Copy contents into independent entries.
- Keep mutations inside the workspace. Never write through symlinks or junctions, including link repairs, move sources and undo. Match names exactly on every platform and check physical occupancy separately.
- Plan ordered steps on one draft. Validate before skipping satisfied steps. Distinguish an already satisfied request from invalid input, a missing required source or an ownership conflict.
- Register one immutable review unless the edit has no net effect. Never amend an ID or nest edits. Keep previews concise and highlight skips, consequential changes and unexpected effects. Selecting or filtering output must not change the edit.
- Preserve unrelated edits, Markdown structure, significant whitespace and unrelated bytes. Reject the entire apply or undo before writing if it would exceed the review. Recheck live files immediately before replacement. Handle Ctrl+C and MCP cancellation.
- Support independent undo when simple, reliable evidence establishes ownership. Sharing a file alone creates no conflict. If safe reversal is ambiguous, refuse undo and explain why. Prefer a clear conflict over complex recovery logic for rare edit sequences.
- Reverse only verified writes. Never overwrite another writer's changes. If restoration is uncertain or recording the published result fails, block replay and report the uncertainty. Exercise schema resets in temporary state directories only.

## Build, Test, and Development

Run `just` without arguments at the repository root to see available recipes and their descriptions. Reuse a matching recipe before assembling an ad hoc command or writing a script. Use `just --show <recipe>` to inspect what it runs.

Keep temporary plans and reports under ignored `work/`. Group recipes by task. Keep nontrivial logic in portable Python scripts under `scripts/` and limit platform-specific shell syntax to argument forwarding and exit codes.

Run affected checks during development. Treat analysis scores and similarity reports as review prompts. Meet required checks and judge refactors by gains in correctness, clarity, maintenance or performance.

Reuse passing results and independent review for unchanged work. Reassess review when repairs change scope or risk. Skip redundant checks and troubleshooting of optional tools once the question is answered.

Run `just check-all` before handoff. Rerun failed stages directly during repairs, then rerun the full check. Use `just check-all --verbose` for live output.

## Coding Style, Testing, and Commits

- Use four spaces, `snake_case` functions and variables, `PascalCase` types, strict typing, `StrEnum`, `kw_only=True` for easily swapped dataclass arguments and immutable values such as `frozendict` and `tuple`. Use functions for independent algorithms and coordination.
- Use lowercase hyphenated Markdown filenames except conventional names such as `README.md`. Prefer lists when table cells would contain literal `|` characters.
- Give each behavior one test home. Assert observable results and typed errors without coupling tests to draft internals. Use real temporary workspaces for publication, locking and storage. Copy shared fixtures before writing.
- Use focused imperative commit subjects such as `Document local setup`. Explain motivation, behavior and checks in PRs. Show before and after examples for Markdown output changes.
