# Markdown editing engine architecture

## Objective

A person or an AI assistant can reorganize Markdown across files, review the entire change and reverse it later without losing unrelated work. The CLI and MCP share one editing engine and one history. The central constraint is that files can change between preview, apply and undo.

Start with the [user stories](./use-cases.md) for requirements. This page explains the [layers](#layered-architecture), [edit lifecycle](#immutable-transaction-lifecycle-apply-undo-and-rollback) and [design decisions](#design-decisions-and-deliberate-non-goals). See [query data and preview output](./query-and-preview.md) for field definitions, request examples and terminal output.

## Principles and assumptions

- **Review before writing.** Resolve the request to concrete targets and show automatic repairs as well as requested changes. Applying a preview cannot silently expand its scope.
- **Preserve source.** Keep original text and ordered sections. Change only the ranges needed for the edit. Preserve unrelated formatting, code, hard breaks, encoding markers and line endings.
- **Use one address model.** Apply the same operations to folders, files, sections and metadata wherever their structure permits. Reject ambiguous targets and invalid results before writing.
- **Assume a trusted local workspace.** One edit belongs to one workspace. Several CLI and MCP processes may share it. External editors can bypass our locks. Each pass reads files on demand and assumes a stable view during planning. Recheck critical facts before writing.

## Layered architecture

The backend supplies the query layer with a read-only workspace. A live path needs only file access. A saved edit also needs history lookup and validation under the workspace lock. Both use the same Markdown rules, link resolver and field selection.

Queries and edits share the ranges from one immutable Markdown revision. Queries slice only the requested text. Editing keeps a mutable tree so a moved section keeps its identity through link repair. A prose operation checks the original and resulting Markdown together, even when its matches span many bodies. The next operation sees the validated result.

Each text change records the original fragment and its ordered replacements together. This keeps a section edit local even when unrelated text shifts elsewhere in the document. Whole-document patches and matches spanning fragment boundaries use document coordinates. Retry and undo use the same matching rules to locate each replacement.

```mermaid
flowchart TD
    accTitle: Read and edit paths
    accDescr: The backend supplies live or staged content to the query layer. Only the backend requests publication.
    A["CLI and MCP"] --> B["Backend"]
    B -->|Inspect live or staged data| Q["Read query"]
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
| Adapters | Parse requests, validate syntax and format results | Submit one complete request. Keep drafts and storage handles private. |
| Read query | Project content or changes, run selection and paginate | Works on virtual data without opening history or acquiring locks. |
| Backend | Workspace selection, reference lookup, locks, edit lifecycle and error translation | Only this layer requests publication. It delegates Markdown interpretation and physical checks. |
| Engine | Plan, revalidate, verify and reverse an edit | Converts logical effects into a storage request. Uses batch summaries and relocation evidence while storage checks physical ownership. |
| Virtual domain | Addresses, Markdown structure, operations, links, validation and change records | Works on virtual entries and source text without filesystem or database access. |
| Physical storage | File discovery, encoding, identity checks, staging, publication and rollback | A workspace adapter maps virtual names to the physical observations shared by one pass. Receives file operations without needing Markdown change types. |
| Persistence | Store reviewed edits, committed evidence and history metadata | Validates saved records and manages retention. Never publishes workspace files. |
| Primitives | Shared identifiers, limits and typed errors | Independent of every higher layer. |

### Boundary APIs

These are the calls and data that cross layers. The [contracts](./architecture-contracts.md#core-signatures) define concrete types and signatures.

| Caller -> provider | Request | Result or guarantee |
| - | - | - |
| Adapter -> backend | `query` with a live path or an edit reference and optional subpath | A page of records. A live path bypasses history. An edit page identifies the review and direction. |
| Adapter -> backend | `prepare` with ordered steps and a view | One new review with an edit query page, or `noop` if every step was skipped |
| Adapter -> backend | `apply` or `undo` with one reference | Full ID when resolved, outcome, file counts, replacements and warnings |
| Backend -> query | Live or staged workspace, optional change records, view and selection | Projected records with pagination and scan metadata |
| Adapter -> backend | `list_records` or `sweep_expired` with workspace scope | History summaries or the number collected |
| Backend -> engine | Plan a request, revalidate a review, verify an applied edit or prepare its inverse | A candidate with publication evidence, a no-op outcome for initial planning or a verification result |
| Query or engine -> workspace | List entries, resolve a virtual address or read content | Virtual entries, normalized text for parsing or exact bytes for export. Physical identities stay in storage. |
| Engine -> storage | `compile` with writes, removals, restores, relocations, directory changes and required absences | A guarded batch valid for this pass only |
| Backend -> storage | `publish` with the validated batch | Verified physical evidence or a failure describing the outcome |
| Backend -> store | Register or load a review, mark a pending edit undone, or guard publication | One workspace-scoped record per edit. Guard completion saves the resulting state atomically. |

## Workspace and operation model

The empty address names the workspace. A slash separates physical entries and virtual children. Storage determines where a file begins, so a directory named `archive.md` remains a directory. Only storage maps addresses to OS paths. A heading or metadata suffix can never become part of a disk path.

The workspace bounds writes. Query and copy can read any accessible source, directly or through links. Keep the requested address visible, follow links only for reading and materialize copies as independent files. Scans stop at directory cycles.

Every physical component must match the name listed in its directory, including case. This gives queries and edit sources the same meaning on every platform. Storage separately checks whether the filesystem would direct a write to an existing entry under another spelling.

| Address | Physical entry | Node |
| - | - | - |
| `archive.md/image.png` | `archive.md/image.png` | An asset inside a directory named `archive.md` |
| `docs/guide.md` | `docs/guide.md` | A document with optional metadata, a preamble and ordered sections |
| `docs/guide.md/@frontmatter.yaml` | `docs/guide.md` | The leading YAML block. TOML uses `@frontmatter.toml`. |
| `docs/guide.md/@references` | `docs/guide.md` | The closing block of link definitions, separate from the last section. |
| `docs/guide.md/# Guide/## Setup[2]` | `docs/guide.md` | The second matching sibling under the named parent |

A section owns its heading, direct body and ordered children. The document owns the introduction before its first heading. A path identifies a candidate in the current tree. An occurrence number alone cannot prove it is still the reviewed section. See [address and document contracts](./architecture-contracts.md#virtual-addresses-document-model-and-frontmatter).

### Request boundaries

A query discovers candidates. An edit names its targets in order. Both adapters expand `paths` on `move`, `copy`, `remove` and `update` into one step per path with the same arguments. For example, `remove a.md b.md` and `remove a.md + remove b.md` produce the same steps. Use separate transfers for different destinations.

A step can generate text from an outline query over the same draft. Earlier steps are visible through a read-only draft view. Compile repeated expressions once per pass and publish only the final batch. Replay recomputes that input before staging the step and rejects a different result. Undo uses the recorded effects. This supports navigation indexes and contents lists without a second edit or a saved workspace snapshot.

Resolve each path when its step runs. Earlier steps can change which heading an address selects or turn a vacant destination into an existing page. An unmatched replacement fails at the same point in either spelling. Preserve the [reviewed selection and repairs](./architecture-contracts.md#logical-changesets-and-immutable-transactions) for replay. One ID covers the net change. To revise it, prepare a fresh edit.

A directory exists while any staged child needs it. Removing a tree and rebuilding part of it keeps only the new children. A move can archive the entire original tree before a new page takes its place.

- **Move, insert, remove and update** are the four logical operations. Copy inserts content from an existing address and keeps the source. MCP translates a V4A patch on one document or section into contextual updates within one step. This lets a coding agent work on a virtual path like a file without bypassing review.
- **Document transfers** depend on the destination. Moving `a.md` to a vacant `b.md` renames the file. If `b.md` exists, append the body of `a.md` after the existing body of `b.md` and merge their frontmatter into one leading block. A move removes the source on apply. A copy keeps it. A section carries only its subtree.
- **Heading levels** belong to the author. Appending to a file preserves the incoming headings, so adjacent passages can nest according to Markdown. Only an explicit heading edit or a requested parent or sibling can require a level change. [Placement rules](./architecture-contracts.md#move-endpoints) keep gaps within each subtree. Authors can add a title as a separate step.
- **Frontmatter transfers**, page merges and folder merges share a shallow merge. Adopt the incoming block if the destination has none. Otherwise keep destination-only keys and write each incoming key, replacing any previous value in full. Report overwritten keys, preserve the format and reject mixed YAML and TOML. Folder donors contribute in filename order.
- **Ownership and scope** determine what can change. Moving a file changes its address. Renaming a heading changes its text and may change its anchor. An update can select prose, a body, a heading, local link destinations or Markdown including code.
- **Link safety** applies at each step. Bind existing links before moving content and complete repairs before the next step. Rebase relative links inside moved and copied content. Check inbound links when paths or existing anchors may change, including when a copy shifts duplicate headings. Warn about dangling links and reject silent changes of target. Disabling automatic repair leaves structural safety checks in place.
- **Structural integrity** applies to the whole result. Preserve frontmatter boundaries and list ownership, keep headings within CommonMark levels 1-6, and reject placements that would hide content inside an open fence. Respect ignore rules. Reject writes through links, outside the workspace or to aliases that defeat ownership checks.

See [transfer rules](./architecture-contracts.md#move-endpoints), [update scopes](./architecture-contracts.md#update-scope) and [reference resolution](./architecture-contracts.md#reference-resolution) for the exceptions and exact checks.

## Immutable transaction lifecycle, apply, undo, and rollback

**Prepare.** Validate each step against one private draft. A failure discards the draft. Report [skipped steps](./query-and-preview.md#skipped-steps) once and leave them out of replay. If all steps were skipped, return `noop` without creating an ID or changing history.

Each step sees the names and ignore rules left by earlier steps. Preserve the original location separately for physical reads and undo. Keep each effective request with its reviewed effects and fingerprint. Register one review without writing workspace files. Omit changes that cancel out from the file diff and write batch. If actual changes cancel out completely, reject the empty edit.

**Query.** Revalidate pending and undone edits over current files. For a committed edit, verify the applied effects. Content views always read the forward result. Change views show the proposed changes for pending and undone edits and the proposed reversal for a committed edit. The backend builds that reversal with the same checks as undo. Inspection leaves history and workspace files untouched.

**Apply.** Reopen the workspace and check the review against live content. Rebuild the proposed files from that content so independent edits survive. Publish only after validating every step and the net result. Save what actually changed and the evidence needed to verify or reverse it.

**Undo.** For a pending review, change only its status. For a committed edit, validate and publish the inverse of its actual effects. Retain the original review for reapplication. A successful undo never depends on predicting whether the edit will still apply later.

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
| Merge or physical relocation | Verify consumed donors, destination vacancy, physical identity and subtree membership where applicable. |
| Link repair | Confirm the reviewed targets and repairs. A new link requiring an additional rewrite blocks the entire edit. |

Apply checks the reviewed starting point. Undo checks the committed result. Neither fuzzy similarity nor a nearby line number authorizes a write.

An editor can replace a file during an atomic save. Recheck [surviving text](./architecture-scenarios.md#s11-independently-preview-and-undo-changes-in-one-paragraph) against its logical context without updating older reviews. A [physical relocation](./architecture-scenarios.md#s08-relocate-a-directory-with-assets-and-reject-unreviewed-late-links) also needs proof of file identity. See [live input checks](./architecture-contracts.md#live-input-checks).

### Publication and failure

Hold the workspace lock during each edit pass and release it while the user reviews the preview. Before the first write, mark the record busy in a short SQLite transaction. Stage files beside their destinations, check ownership immediately before each replacement and verify each result. Write receivers before removing donors. When an edit reuses a moved path, archive the original before creating its replacement. Undo verifies and removes that replacement before moving the original back. Save the new record and clear the guard together.

| Outcome | Contract |
| - | - |
| Invalid input or conflict during initial preparation | Pass through `InputError` or `ConflictError` with the cause. No review is registered. |
| Conflict revalidating an existing edit | Preserve the review. Report `FILE_CHANGED` for forward preview or apply, `UNDO_FILE_CHANGED` for inverse preview or undo. |
| Failure or cancellation while storage is still publishing | Reverse verified writes starting with the last completed step. Remove only empty directories created by the edit. A verified rollback preserves the previous state. |
| Uncertain restoration, or failure or cancellation after publication succeeds but before the result is saved | Leave the guard set, report `EDIT_INCOMPLETE` with known paths and block replay of that ID. Other edits can continue. |
| Workspace lock timeout | Report `WORKSPACE_BUSY`. Contention alone says nothing about the previous edit's outcome. |

Other readers can observe intermediate files. SQLite protects history, while ordered publication and rollback protect workspace contents. Neither provides cross-file atomic visibility or recovery after a machine crash. See [publication failure scenarios](./architecture-scenarios.md#s15-publication-fails-after-a-receiver-write) and the [error taxonomy](./architecture-contracts.md#unified-error-taxonomy).

## Persistence, expiration, and independent undo

CLI and MCP share a SQLite database at `~/.mdrefit/state.db` and per-workspace OS locks outside the project. `MDREFIT_STATE_DIR` overrides the state directory. Each record belongs to one canonical workspace. Validate saved paths against that workspace before use.

| Stored data | Purpose |
| - | - |
| Identity and history | Eight lowercase hex characters identify an edit. Store workspace, creation and update times, state, publication guard, diagnostic paths and summary counts. |
| Pending or undone payload | Ordered steps with their options, logical effects and original review fingerprints. Row status distinguishes the two states. |
| Committed payload | Original review information, actual applied effects, forward counts and compact physical evidence. Content queries can report those counts even if undo is blocked. Undo drops obsolete physical evidence. |
| Encoding | SQLite JSONB with shared text slices stored once per record. Separate blobs hold removed binary data. Compiled file batches never survive a pass. |

Resolve a full ID, unique prefix or relative position once against all retained workspace entries, including incomplete ones. Keep lookup and dispatch under the same workspace lock. Order by creation time, newest first, breaking ties by descending SQLite row ID. Only creation and state changes refresh the retention timestamp. New previews and collection can shift positions. Use the full ID to retry a retained edit.

Garbage collection (GC) removes history without touching workspace files. Edits remain visible until collected. The [retention policy](./architecture-contracts.md#history-retention-and-garbage-collection) uses age and an approximate global size target. It treats interrupted edits like other history and protects active writers with workspace locks.

See the [lifecycle matrix](./architecture-contracts.md#store-lifecycle-edge-case-matrix) for lookup and replay outcomes, [schema reset](./architecture-contracts.md#schema-reset) for incompatible history and [S22](./architecture-scenarios.md#s22-retry-undo-and-reapply-after-a-restart) for retries after a restart.

## Risks and limits

- **Bounded reads and undo.** Reads, text rewrites and undoable deletions have a 5 MiB file limit. Unchanged larger files can still be listed and relocated. Each edit has a 20 MiB undo budget. See [what counts toward each limit](./architecture-contracts.md#file-size-and-undo-limits).
- **Text formats.** Preserve UTF-8 BOMs and existing line endings. Reject undecodable text and mixed line endings when rewriting or consuming a merge donor. Opaque assets can move without interpreting their contents.
- **Link coverage.** Audit supported local Markdown links, images and reference definitions. Leave remote URLs, paths outside the workspace, raw HTML, wiki links and footnotes untouched. Excluded files can contain undiscovered references.

### Performance guardrails and hotspot catches

Reuse the draft as a read-only overlay for inspection. Preparation plans once. Later queries reconstruct the result on demand, avoiding a stored workspace copy. Cache parsed text, directory entries, ignore rules and link bindings within each pass. Discard these caches when the pass ends so external edits cannot leave stale evidence in the next pass.

Build one change record per file, combining a relocation with its repairs. Load expensive fields on demand and apply selection before pagination and formatting. Ordinary queries fail on required read errors and can stop once a page is complete. A broken-link audit scans the full scope and reports skipped paths. Preparation summarizes the whole edit. Query returns just the requested records, paging and relevant diagnostics. Apply and undo confirm the result in one line. See [views and scope](./query-and-preview.md#views-and-scope).

Backlink discovery may still read every eligible Markdown file. Skip it when existing targets cannot change and no link safety check needs it. Keep SQLite writes brief and outside workspace file I/O. See [performance diagnostics](./performance.md#diagnose-hotspots) for profiling and implementation checks.

## Design decisions and deliberate non-goals

| ID | Choice | Benefit and cost |
| - | - | - |
| AD1 | Separate virtual edits from physical batches | The domain can run against an in-memory workspace. The engine must translate logical changes into file operations. |
| AD2 | Preserve source slices and ordered children | Copy affected structures inside the draft and share immutable text. This preserves untouched formatting. Consider persistent trees only if benchmarks show copying is costly. Moves still need ownership and placement checks. |
| AD3 | Repair links at each transfer | Later steps see the same repaired result whether the caller used a list or separate operations. Establishing inbound references can require a workspace scan. |
| AD4 | Use immutable review states and a publication guard | Each step carries the evidence needed by the next. The backend must still enforce publication order and handle an uncertain outcome. |
| AD5 | Keep discovery separate from mutation | Five MCP tools cover inspection and editing with compact schemas. Bulk callers assemble explicit selections or use CLI pipelines. |
| AD6 | Keep frontmatter separate and merge by key | Preserve delimiters and untouched comments. Raw metadata may lack a parsed mapping. Incoming values replace entire lists or mappings. Removing metadata before a move omits it from the merge. Removing it before a copy changes the original too. |
| AD7 | Require exact evidence for undo | Protects unrelated work. An ambiguous reversal can require a new edit even if the intended result looks obvious. |
| AD8 | Share one SQLite database in WAL mode | CLI and MCP share history outside projects. `status --all` and `gc --all` can order records across workspaces without finding and merging separate databases. Writes still contend. |
| AD9 | Store compact text records and separate binary blobs | Avoids duplicating batches or encoding binary data as text. The store must replace both parts together. |
| AD10 | Use one OS lock per workspace | Process exit releases the lock, avoiding lease expiry and manual unlocks. The stored guard records an uncertain outcome. Edit passes serialize within a workspace while external editors remain independent. |
| AD11 | Keep undone edits in creation order | One history supports retries and reapplication. Reviewed content remains on disk until collection. |
| AD12 | Reset incompatible schemas after protecting active writers | Avoids maintaining migrations before release. Reset loses history across workspaces, including outstanding previews and undo data. |

Persistent heading IDs, arbitrary block indexes, automatic link-label restyling, cross-workspace edits and crash recovery for workspace files are outside the design.

For implementation work, use the [module map](./module-layout.md) to locate owners, the [contracts](./architecture-contracts.md) for precise rules and the [scenarios](./architecture-scenarios.md) for observable outcomes.
