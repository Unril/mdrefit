# Markdown editing engine architecture

## Objective

A person or an AI assistant can reorganize Markdown across files, review the entire change and reverse it later without losing unrelated work. The CLI and MCP share one editing engine and one history. The central constraint is that files can change between preview, apply and undo.

Start with the [user stories and requirements](./use-cases.md). This page explains the [layers](#layered-architecture), [edit lifecycle](#immutable-transaction-lifecycle-apply-undo-and-rollback) and [design trade-offs](#design-decisions-and-deliberate-non-goals). See [queries and previews](./query-and-preview.md) for selection and output, and [CLI and MCP design](./cli-mcp-design.md) for adapter interfaces.

## Principles and assumptions

- **Review before writing.** Resolve the request to concrete targets and show automatic repairs as well as requested changes. Applying a preview cannot silently expand its scope.
- **Preserve source.** Keep original text and ordered sections. Change only the ranges needed for the edit. Preserve unrelated formatting, code, hard breaks, encoding markers and line endings.
- **Use one virtual filesystem.** Queries, edits and generated content share paths, selection and traversal across directories, files and addressable Markdown content. Apply the same validation, conflict and recovery rules to equivalent effects wherever structure permits. Reject ambiguous targets and invalid results before writing.
- **Assume a trusted local workspace.** One edit belongs to one workspace. Several CLI and MCP processes may share it. External editors can bypass our locks. Each pass reads files on demand and assumes a stable view during planning. Recheck critical facts before writing.
- **Bound recovery.** Assume users can recover important documents manually from Git. Protect uncommitted changes even in workspaces without version control. mdrefit neither requires Git nor checks repository or working tree status.

## Layered architecture

The backend supplies the query layer with a read-only workspace. A live path needs only file access. A saved edit also needs history lookup and validation under the workspace lock. Both use the same Markdown rules, link resolver and field selection.

Queries and edits share the ranges from one immutable Markdown revision. Queries slice only the requested text. Editing keeps a mutable tree so a moved section keeps its identity through link repair. A prose operation checks the original and resulting Markdown together, even when its matches span many bodies. The next operation sees the validated result.

Each text change records the original fragment and its ordered replacements together. This keeps a section edit local even when unrelated text shifts elsewhere in the document. Whole-document patches and matches spanning fragment boundaries use document coordinates. Retry and undo use the same matching rules to locate each replacement.

```mermaid
flowchart TD
    accTitle: Read and edit paths
    accDescr: Live queries route directly to the read query layer. Saved queries and edits flow through the backend, and only the backend requests publication.
    A["CLI and MCP"] -->|Live read| Q["Read query"]
    A -->|Edit or saved query| B["Backend"]
    B -->|Saved query| Q
    B -->|Plan and validate| E["Engine"]
    B -->|Load and save edits| P["Persistence"]
    B -->|Open workspace or publish| S["Physical storage"]
    Q -->|Traverse| D["Virtual domain"]
    E -->|Stage and reverse| D
    E -->|Compile a batch| S
    S -->|Supply the workspace view| D
```

The arrows show responsibilities at runtime. Shared primitives underpin all seven components. The [module map](./module-layout.md#intra-package-dependency-graph) shows import dependencies across all eight layers.

| Layer | Owns | Boundary |
| - | - | - |
| Adapters | Parse requests, validate syntax and format results. | Submit one complete request. Keep drafts and storage handles private. |
| Read query | Project content or changes, run selection and paginate. | Works on virtual data without opening history or acquiring locks. |
| Backend | Workspace selection, reference lookup, locks, edit lifecycle and error translation. | Only this layer requests publication. It delegates Markdown interpretation and physical checks. |
| Engine | Plan, revalidate, verify and reverse an edit. | Converts logical effects into a storage request. Uses batch summaries and relocation evidence while storage checks physical ownership. |
| Virtual domain | Addresses, Markdown structure, operations, links, validation and change records. | Works on virtual entries and source text without filesystem or database access. |
| Physical storage | File discovery, encoding, identity checks, staging, publication and rollback. | A workspace adapter maps virtual names to the physical observations shared by one pass. Receives file operations without needing Markdown change types. |
| Persistence | Store reviewed edits, committed evidence and history metadata. | Validates saved records and manages retention. Never publishes workspace files. |
| Primitives | Shared identifiers, limits and typed errors. | Independent of every higher layer. |

### Boundary APIs

The [engine contracts](./architecture-contracts.md#engine-contracts) describe the guarantees behind these calls and link to the types exchanged between layers.

| Caller -> provider | Request | Result or guarantee |
| - | - | - |
| Adapter -> query dispatcher (`dispatch_query`) | `query` with a live path or an edit reference and optional subpath. | Live paths bypass `Backend` and call `query_vfs` directly without history or locks. Edit references delegate to `Backend.query` and return the review ID and direction. |
| Adapter -> backend | `prepare` with ordered steps and an optional result expression. | A failed step saves nothing. If no net change remains, return `noop`. Otherwise register one review before evaluating the result. If selection fails at runtime, the error names the saved ID for `query`. |
| Adapter -> backend | `apply` or `undo` with one reference. | Full ID when resolved, outcome, file counts, replacements and warnings. |
| Backend -> query | One live or projected node or edit and an optional selection. | Projected records with pagination and scan metadata. |
| Adapter -> backend | `list_records` or `sweep_expired` with workspace scope. | History summaries or the number collected. |
| Backend -> engine | Plan a request, revalidate a review, verify an applied edit or prepare its inverse. | A candidate with publication evidence, a no-op outcome for initial planning or a verification result. |
| Query or engine -> workspace | List entries, resolve a virtual address or read content. | Virtual entries, normalized text for parsing or exact bytes for export. Physical identities stay in storage. |
| Engine -> storage | `compile_batch` (`storage/compilation.py`) with a `BatchSpec` (writes, removals, restores, relocations, directory changes and required absences). | A guarded batch valid for this pass only. |
| Backend -> storage | `publish` with the validated batch. | Verified physical evidence or a failure describing the outcome. |
| Backend -> store | Register or load a review, mark a pending edit undone, or guard publication. | One workspace-scoped record per edit. Guard completion saves the resulting state atomically. |

## Workspace and operation model

The empty address names the workspace. A slash separates physical entries and virtual children. Storage determines where a file begins, so a directory named `archive.md` remains a directory. Only storage maps addresses to OS paths. A heading or metadata suffix can never become part of a disk path.

Writes stay strictly inside the workspace, while read paths and `copy` sources can traverse outside it or through readable links (materialized as independent copies, stopping at directory cycles). Every physical component must match the name listed in its directory, including case, while storage separately checks filesystem aliasing before writing. See [views and scope](./query-and-preview.md#views-and-scope) for addressing, spelling and external read rules.

| Address | Physical entry | Node |
| - | - | - |
| `archive.md/image.png` | `archive.md/image.png` | An asset inside a directory named `archive.md`. |
| `docs/guide.md` | `docs/guide.md` | A document with optional metadata, a preamble and ordered sections. |
| `docs/guide.md/@frontmatter.yaml` | `docs/guide.md` | The leading YAML block. TOML uses `@frontmatter.toml`. |
| `docs/guide.md/@references` | `docs/guide.md` | The closing block of link definitions, separate from the last section. |
| `docs/guide.md/# Guide/## Setup[2]` | `docs/guide.md` | The second matching sibling under the named parent. |

A section owns its heading, direct body and ordered children. The document owns the introduction before its first heading. A path identifies a candidate in the current tree; an occurrence number alone cannot prove it is still the reviewed section. See [address and document contracts](./architecture-contracts.md#virtual-addresses-document-model-and-frontmatter).

### Request boundaries

A query discovers candidates; an edit names explicit ordered targets expanded into single-path steps with shared options (see [selecting targets and ordering](./cli-mcp-design.md#selecting-targets-and-ordering)). Each step resolves paths against the draft left by earlier steps, including link repairs. One review ID covers the net change; to revise it, prepare a fresh edit.

A step can also generate text from a node query over the current draft. Replay recomputes that input before staging the step and rejects a different result; undo uses the recorded effects. See [generated content](./query-and-preview.md#generate-a-contents-list).

A directory exists while any staged child needs it. Removing a tree and rebuilding part of it keeps only the new children. A move can archive the entire original tree before a new page takes its place.

- **`Move`, `Insert`, `Remove`, `Update` and `Patch`** are the five logical operations. `copy` inserts from an existing address while keeping the source. MCP V4A patches parse directly into a first-class `Patch` step of `PatchHunk` entries sharing the same matching and review pipeline.
- **Document and metadata transfers** preserve source boundaries: vacant destinations rename, existing documents append with shallow-merged frontmatter (incoming keys win; mixed YAML and TOML reject), and folder donors contribute in filename order. See [moves, copies and merges](./cli-mcp-design.md#moves-copies-and-merges).
- **Heading levels** stay author-controlled; only an explicit heading update or a required parent/sibling placement shifts the incoming subtree uniformly within H1-H6. See [transfer rules](./architecture-contracts.md#move-endpoints).
- **Ownership and scope** bound what an update can touch (`prose`, `body`, `heading`, `file_link` or `all`). See [matching an update](./cli-mcp-design.md#matching-an-update) and [update scopes](./architecture-contracts.md#update-scope).
- **Link safety** binds existing links before moving content, repairs and rebases at each step, warns about dangling links and rejects silent target changes. Disabling automatic repair leaves structural safety checks in place. See [reference resolution](./architecture-contracts.md#reference-resolution).
- **Structural integrity** enforces frontmatter boundaries, list ownership, CommonMark H1-H6, open-fence safety, ignore rules, and no writes through links, outside the workspace or across aliasing collisions.

## Immutable transaction lifecycle, apply, undo, and rollback

| Stage | Boundary and behavior |
| - | - |
| Prepare | Validate each step in order against one private draft. A failure discards it. Report [skipped steps](./query-and-preview.md#skipped-steps) once and omit them from replay. Keep the original locations for physical reads and undo. If no writes remain, return `noop` without an ID. |
| Query | Revalidate pending and undone edits over current files, or verify applied effects for a committed edit. Build the review in the requested direction without modifying history or workspace files. See [views and scope](./query-and-preview.md#views-and-scope). |
| Apply | Reopen the workspace, revalidate every step against live content so independent edits survive, and publish only after checking the net result. Record actual changes and compact physical evidence for verification and reversal. |
| Undo | Pending reviews change status only. Committed edits validate and publish the inverse of actual effects, retaining the original review for reapplication. Reversal never depends on predicting whether the edit will still apply later. |

```mermaid
stateDiagram-v2
    accTitle: Retained edit history
    accDescr: Apply commits a pending or undone edit. Undo keeps the entry. During normal operation only garbage collection removes it.
    [*] --> Pending : new preview
    Pending --> Committed : apply
    Pending --> Undone : undo without file changes
    Committed --> Undone : undo with reversal
    Undone --> Committed : apply again
    Undone --> Undone : undo returns noop
    Committed --> Committed : apply verifies
    Pending --> [*] : GC
    Committed --> [*] : GC
    Undone --> [*] : GC
```

The diagram covers normal operation. An incompatible [schema reset](./architecture-contracts.md#schema-reset) clears all history across workspaces, including outstanding previews and undo data.

Retrying an applied edit verifies its result without rewriting files. Reapplying an undone edit runs the same checks as its first application.

### What makes an edit safe to replay?

Markdown has no persistent section IDs. Each edit therefore records the smallest set of facts needed to prove that it still owns the change. Sharing a file alone creates no conflict.

| Change | Evidence that must still hold |
| - | - |
| Text replacement, insertion or deletion | Resolve the owner first. Match the exact text and local context, or both neighbors of a gap. For a scoped replacement, check the reviewed match set. |
| Section transfer | Confirm ancestry, uniqueness, placement and the content being transferred. Preserve independent edits outside the affected region. |
| File move | Match the exact path and regular-file kind. Check that the old name is free or its reviewed replacement is intact. |
| Merge or directory move | Verify consumed donors or the exact directory inventory and member identities. |
| Link repair | Confirm the reviewed targets and repairs. A new link requiring an additional rewrite blocks the entire edit. |

Apply checks the reviewed starting point. Undo checks the committed result. Neither fuzzy similarity nor a nearby line number authorizes a write.

An editor can replace a file during an atomic save. Recheck [surviving text](./architecture-scenarios.md#s11-independently-preview-and-undo-changes-in-one-paragraph) against its logical context without updating older reviews. A [directory move](./architecture-scenarios.md#s08-relocate-a-directory-with-assets-and-reject-unreviewed-late-links) also needs proof of member identity. Undoing an ordinary file move preserves the current file at the destination, including unrelated changes. Publication checks its current identity. See [live input checks](./architecture-contracts.md#live-input-checks).

### Publication and failure

Hold the workspace lock during each edit pass and release it while the user reviews the preview. Before the first write, mark the record busy in a short SQLite transaction. Stage files beside their destinations, check ownership immediately before each replacement and verify each result. Write receivers before removing donors. Mutual in-place section swaps use the same guarded writes and compensation. When an edit reuses a moved path, archive the original before creating its replacement. Undo verifies and removes that replacement before moving the original back. Save the new record and clear the guard together.

| Outcome | Contract |
| - | - |
| Invalid input or conflict during initial preparation | Pass through `InputError` or `ConflictError` with the cause. No review is registered. |
| Conflict revalidating an existing edit | Preserve the review. Report `FILE_CHANGED` for forward preview or apply, `UNDO_FILE_CHANGED` for inverse preview or undo. |
| Failure or cancellation while storage is still publishing | Reverse verified writes starting with the last completed step. Remove only empty directories created by the edit. A verified rollback preserves the previous state. |
| Uncertain restoration, or failure or cancellation after publication succeeds but before the result is saved | Leave the guard set, report `EDIT_INCOMPLETE` with known paths and block replay of that ID. Other edits can continue. |
| Workspace lock timeout | Report `WORKSPACE_BUSY`. Contention alone says nothing about the previous edit's outcome. |

Other readers can observe intermediate files. SQLite protects history, while ordered publication and rollback protect workspace contents. Neither provides cross-file atomic visibility or recovery after a machine crash. See [publication failure scenarios](./architecture-scenarios.md#s15-publication-fails-after-a-receiver-write), the [error taxonomy](./architecture-contracts.md#unified-error-taxonomy) and [error formatting and exit codes](./cli-mcp-design.md#error-formatting-and-exit-codes).

## Persistence, expiration, and independent undo

CLI and MCP share one SQLite database and per-workspace OS locks outside user workspaces, validating saved paths against each canonical workspace before use. See [transaction persistence](./cli-mcp-design.md#transaction-persistence) for state locations and `MDREFIT_STATE_DIR`.

The current store retains the evidence needed to inspect, verify and reverse each edit. Its internal layout can change as long as those checks still hold.

| Stored data | Purpose |
| - | - |
| Identity and history | Eight lowercase hex characters identify an edit. Store workspace, creation and update times, state, publication guard, diagnostic paths and summary counts. |
| Pending or undone payload | Ordered steps with their options, logical effects and original review fingerprints. Row status distinguishes the two states. |
| Committed payload | Original review information, actual applied effects, forward counts and compact physical evidence. Undo drops obsolete physical evidence. |
| Encoding | SQLite JSONB with shared text slices stored once per record. Separate blobs hold removed binary data. Compiled file batches never survive a pass. |

Short references resolve once under the workspace lock over all retained entries for that workspace (including incomplete ones), ordered newest first with descending SQLite row ID as tiebreaker. Only creation and state changes refresh the retention timestamp; see [edit references](./cli-mcp-design.md#edit-references) for grammar and retry guidance.

Garbage collection (GC) removes history without touching workspace files, using age and an approximate global size target while protecting active writers with workspace locks. See [garbage collection](./cli-mcp-design.md#garbage-collection) and the [retention policy](./architecture-contracts.md#history-retention-and-garbage-collection).

See the [lifecycle matrix](./architecture-contracts.md#store-lifecycle-edge-case-matrix) for lookup and replay outcomes, [schema reset](./architecture-contracts.md#schema-reset) for incompatible history and [S22](./architecture-scenarios.md#s22-retry-undo-and-reapply-after-a-restart) for retries after a restart.

## Risks and limits

- **Bounded reads and undo.** Reads, text rewrites and undoable deletions have a 5 MiB file limit. Unchanged larger files can still be listed and relocated with a warning on the move. Budget about 20 MiB of retained data per edit. See [what counts toward each limit](./architecture-contracts.md#file-size-and-undo-limits).
- **Text formats.** Preserve UTF-8 BOMs and uniform LF or CRLF. Normalize mixed endings in memory. [Warn before converting a rewritten file to LF](./query-and-preview.md#preview-and-diff-formats). Reject invalid UTF-8 and uniform bare CR on decode. Opaque assets can move without interpreting their contents.
- **Link coverage.** Audit supported local Markdown links, images and reference definitions. Leave remote URLs, paths outside the workspace, raw HTML, wiki links and footnotes untouched. Excluded files can contain undiscovered references.

### Performance guardrails and hotspot catches

Avoid repeated work within a pass and stale evidence across passes. The engine plans once, exposes the draft as a read-only overlay and reconstructs later views on demand without storing a workspace copy. It caches parsed text, directory entries, ignore rules and link bindings for the duration of a pass.

Build one change record per file, combining a relocation with its repairs. Load expensive fields on demand and apply selection before pagination and formatting. Ordinary queries fail on required read errors and can stop once a page is complete; audits scan the full scope and report skipped paths. See [running queries](./query-and-preview.md#running-queries) and [preview and diff formats](./query-and-preview.md#preview-and-diff-formats).

Backlink discovery may still read every eligible Markdown file. Skip it when existing targets cannot change and no link safety check needs it. Keep SQLite writes brief and outside workspace file I/O. See [performance diagnostics](./performance.md#diagnose-hotspots) for profiling and implementation checks.

## Design decisions and deliberate non-goals

| ID | Choice | Benefit and cost |
| - | - | - |
| AD1 | Separate virtual edits from physical batches | The domain can run against an in-memory workspace. The engine must translate logical changes into file operations. |
| AD2 | Preserve source slices and ordered children | Copy affected structures inside the draft and share immutable text. This preserves untouched formatting. Consider persistent trees only if benchmarks show copying is costly. Moves still need ownership and placement checks. |
| AD3 | Repair links at each transfer | Later steps see the same repaired result whether the caller used a list or separate operations. Establishing inbound references can require a workspace scan. |
| AD4 | Use immutable review states and a publication guard | Storage orders the writes and reverses verified changes on failure. The backend keeps the edit busy if restoration is uncertain. |
| AD5 | Keep discovery separate from mutation | [MCP tools](./cli-mcp-design.md#cli-vs-mcp-surface-overview) cover inspection and editing with compact schemas. Bulk callers assemble explicit selections or use [CLI pipelines](./cli-mcp-design.md#composable-json-pipelines-and-cli-workflows). |
| AD6 | Keep frontmatter separate and merge by key | Preserve delimiters and untouched comments. Raw metadata may lack a parsed mapping. Incoming values replace entire lists or mappings. |
| AD7 | Support independent undo with simple, reliable ownership checks | Protects unrelated work. When evidence is ambiguous, explain the conflict and let the user prepare a new edit or recover manually. |
| AD8 | Share one SQLite database in WAL mode | CLI and MCP share history outside projects. `status --all` and `gc --all` can order records across workspaces without finding and merging separate databases. Writes still contend. |
| AD9 | Store compact text records and separate binary blobs | Avoids duplicating batches or encoding binary data as text. The store must replace both parts together. |
| AD10 | Use one OS lock per workspace | Process exit releases the lock, avoiding lease expiry and manual unlocks. The stored guard records an uncertain outcome. Edit passes serialize within a workspace while external editors remain independent. |
| AD11 | Keep undone edits in creation order | One history supports retries and reapplication. Reviewed content remains on disk until collection. |
| AD12 | Reset incompatible schemas after protecting active writers | Avoids maintaining migrations before release. Reset loses history across workspaces, including outstanding previews and undo data. |

Persistent heading IDs, arbitrary block indexes, automatic link-label restyling, cross-workspace edits and crash recovery for workspace files are outside the design.

Use the [contracts](./architecture-contracts.md) for exact guarantees, the [scenarios](./architecture-scenarios.md) for worked examples and the [module map](./module-layout.md) for current implementation owners. The [task reference](./agent-reference.md) routes development work to the relevant guidance and checks.
