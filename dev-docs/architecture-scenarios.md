# Architecture scenarios

These are independent hypothetical workspaces and expected outcomes for the [engine architecture](./architecture.md), covering component sequences `S01`--`S19` and compact unified-VFS MCP and CLI workflows `S20`--`S30`. See [architecture contracts](./architecture-contracts.md) for authoritative protocols, value types, error taxonomy, and operation matrices, [CLI and MCP design](./cli-mcp-design.md) for interleaved CLI commands, MCP tool signatures, and [discriminated edit operation schemas](./cli-mcp-design.md#discriminated-edit-operation-schemas-mcp-5-op-vs-cli-6-op), [use cases](./use-cases.md) for user-facing workflows, and [module layout](./module-layout.md) for package mapping.

## Conventions

- All scenarios `S01`--`S30` use the lean **5-tool / 5-op MCP surface** (**1 workspace tool** `workspace`, **1 unified read tool** `query` with 8 params, and **3 lifecycle tools** `prepare_edit` with 5 params [no `max_lines`] accepting either `operation` or `edit_id` plus `diff`/`files`, `apply_edit`, `undo_edit`) across **5 edit operations** (`move`, `copy`, `insert`, `remove`, `update`). Scenarios exercising CLI-only features (`S12`, `S13`, `S20` audit/aggregation items, `S21`, and the CLI items in `S26`, `S27`, and `S30`) are written in CLI `sh` terms. Python snippets write `.edit_id` as shorthand for `PreviewResponse["edit_id"]` (`Backend` returns `EditResult`/`ApplyResult`; MCP serializes `PreviewResponse`/`ApplyResponse`).
- **Addressing:** Concrete `VfsPath` (`target` or `source`, accepting a single path or list of paths, or paired `items` on `move` and CLI `copy`) is the sole selector. There is no nested edit query: in MCP call `query(...)` first and pass explicit lists, and in CLI pipe `mdrefit query`, `fd`, or `rg -l` via `--from-json -` / `--from-lines -`. Internally, `copy` maps to `Insert(content=source_path, ...)`. Unique headings omit `[1]`; duplicate siblings use `[1]`/`[2]`.
- **Locking & store:** `Backend` acquires `WorkspaceLock` per `prepare`, `preview_transaction`, `apply`, or `undo` pass and releases it before returning. `prepare` registers an immutable `PendingTransaction` in the shared global `SqliteTransactionStore` (`~/.mdrefit/state.db`, `MDREFIT_STATE_DIR` override) and returns an 8-hex `EditId` with files-only single-bucket `stats`. See [Orchestration, stores, and preview](./architecture-contracts.md#orchestration-stores-and-preview) for SQLite PRAGMAs, DDL, TTL, compaction, and binary-only `payload_blobs`.
- **Preview & re-preview:** `prepare_edit(edit_id=..., diff=..., files=...)` (CLI adds `--max-lines` and `-F patch`) is idempotent, never resets `updated_at`, and revalidates pending IDs (`mode="preview"`) or committed undo diffs (`mode="undo_preview"`). See [Orchestration, stores, and preview](./architecture-contracts.md#orchestration-stores-and-preview) for malformed-ID and `EDIT_EXPIRED` semantics; supplying neither or both of `operation`/`edit_id` raises `InputError(INVALID_OPERATION)`.
- **Apply, undo & recovery:** Both `apply` and committed `undo` run inside `TransactionStore.publication(edit_id)` with `guard.mark_published()` after `StorageSession.publish()`, followed by `guard.complete_commit(committed)` or `guard.complete_undo()`. `apply` returns `status="applied"` or idempotent `status="verified"` (zeroed `stats`); `undo` discards pending IDs (`status="discarded"`), reverses committed IDs (`status="undone"`), or returns `status="noop"` on absent valid 8-hex IDs. See [Unified error taxonomy](./architecture-contracts.md#unified-error-taxonomy) and [Orchestration, stores, and preview](./architecture-contracts.md#orchestration-stores-and-preview) for `busy=1` TTL-exemption, wrong-workspace `EDIT_EXPIRED`, and `gc --include-busy` rules.
- **Error boundary:** `InputError` passes through unchanged on every phase. `prepare` propagates `ConflictError(Reason)` directly; `preview_transaction` and `apply` translate pending-ID logical conflicts to `TransactionError(FILE_CHANGED, reason=...)`; `preview_transaction` and `undo` translate committed-ID logical conflicts to `TransactionError(UNDO_FILE_CHANGED, reason=...)`.
- **Link policy:** `repair_links=True` is the default across structural, heading, insert, copy, and relocation edits; pass `"repair_links": False` explicitly to opt out. Non-modifying safety checks stay active when `repair_links=False`; explicit `update(scope="file_link")` has no `repair_links` flag and always rewrites matched destinations.

### Scenario index

| ID | Workflow | Surface | Primary rule |
| - | - | - | - |
| [S01](#s01-move-one-section-to-another-document) | Move one section to another document | `[MCP]` | Canonical lifecycle envelope; receiver-first publish & `CreatedDirectories` undo |
| [S02](#s02-split-mutually-linked-sections) | Split mutually linked sections | `[MCP]` | Bind all donors before moving; one final `ReferenceIndex` repair pass |
| [S03](#s03-merge-sections-with-duplicate-titles) | Merge sections with duplicate titles (plus folder variant) | `[MCP]` | Deterministic suffix slugs, `drop_donor_frontmatter`, H1--H6 depth bound |
| [S04](#s04-reorder-siblings-within-a-file) | Reorder siblings within a file | `[MCP]` | Resolve `before` anchor before detach; single-file batch |
| [S05](#s05-copy-a-reusable-section) | Copy a reusable section | `[MCP]` | Owned clone with link rebasing; committed retry (`verify_applied`); 2+ vacant wrapper |
| [S06](#s06-remove-an-obsolete-section-and-restore-it) | Remove an obsolete section and restore it | `[MCP]` | Dangling-link warning (no `repair_links`); restore in proven sibling gap |
| [S07](#s07-rename-a-heading-and-repair-inbound-links) | Rename a heading and repair inbound links | `[MCP]` | Owns title + reviewed links only; independent body edits survive |
| [S08](#s08-relocate-a-directory-with-assets-and-reject-unreviewed-late-links) | Relocate a directory with assets | `[MCP]` | Relocation inventory; strict reviewed-only late-link refusal (`FILE_CHANGED` / `UNDO_FILE_CHANGED`) |
| [S09](#s09-move-several-linked-files-together) | Move several linked files together | `[MCP]` | Grouped endpoint validation; reject chains, cycles, aliases, and mixed moves |
| [S10](#s10-replace-matching-text-inside-a-direct-body) | Replace matching text inside a direct body | `[MCP]` | `Fragment.BODY` scoped multi-match; exact slice + context undo check |
| [S11](#s11-independently-preview-and-undo-changes-in-one-paragraph) | Independently preview and undo in one paragraph | `[MCP]` | Logical `ChangeSet` revalidation; arbitrary apply and undo orders |
| [S12](#s12-apply-a-two-hunk-v4a-patch-cli-only) | Apply a two-hunk V4A patch | `[CLI]` | `parse_v4a` ordered contextual updates; atomic multi-hunk apply/undo |
| [S13](#s13-apply-fails-before-publication-cli-s12) | Apply fails before publication | `[CLI]` | Stale hunk rejects with `FILE_CHANGED`; no writes; ID stays pending |
| [S14](#s14-undo-fails-before-publication) | Undo fails before publication | `[MCP]` | Edited extracted subtree rejects undo with `UNDO_FILE_CHANGED` |
| [S15](#s15-publication-fails-after-a-receiver-write) | Publication fails after a receiver write | `[MCP]` | `WriteDependency`, verified `CommitError` rollback, `busy=1` `MANUAL_RECOVERY` |
| [S16](#s16-restore-adjacent-sections-in-source-order) | Restore adjacent sections in source order | `[MCP]` | Shared outer donor gap verified before restoring run in original order |
| [S17](#s17-undo-a-folder-merge-into-an-empty-file) | Undo a folder merge into an empty file | `[MCP]` | Donor-first restore removes synthesized `# <stem>` H1 wrapper |
| [S18](#s18-reject-folder-merge-undo-after-edits-under-the-wrapper) | Reject folder-merge undo after wrapper edits | `[MCP]` | Reject `UNDO_FILE_CHANGED` when independent content sits under wrapper |
| [S19](#s19-reject-a-newly-ambiguous-unindexed-vfspath) | Reject a newly ambiguous unindexed `VfsPath` | `[MCP]` | Unindexed path becoming duplicate rejects apply with `Reason.AMBIGUOUS` |
| [S20](#s20-query-workspace-structure-aggregate-read-slices-and-check-links) | Query structure, aggregate, read slices, check links | `[CLI + MCP]` | Lazy VFS queries, templates, `.gitignore`/`on_skipped`, `meta`, `--slurp` |
| [S21](#s21-move-queried-sections-into-a-new-file--receiver-stem-wrapper-cli-pipeline) | Move queried sections into a new file | `[CLI]` | Piped `--from-json -` materialization; 2+ extractions create `# <stem>` wrapper |
| [S22](#s22-discard-a-preview-and-retry-a-committed-apply) | Discard a preview and retry a committed apply | `[MCP]` | `discarded` / `noop` / `verified` / `EDIT_EXPIRED` / `prepare_edit(edit_id=...)` |
| [S23](#s23-insert-sections-and-update-a-document-preamble) | Insert sections and update a document preamble | `[MCP]` | `before` sibling insert, whole-fragment re-level, `Fragment.PREAMBLE` update |
| [S24](#s24-fast-metadata-only-rename-and-case-only-file-rename) | Metadata-only rename and case-only file rename | `[MCP]` | `repair_links=False` skips backlink scan; case-only rename allowed |
| [S25](#s25-create-update-and-remove-yaml-frontmatter) | Create, update, and remove YAML frontmatter | `[MCP]` | `@frontmatter.yaml` interior edits; LF delimiter guard; excluded from links |
| [S26](#s26-workspace-wide-replacement-cli-pipeline-and-explicit-link-rewrite-mcp) | Workspace-wide replacement and explicit link rewrite | `[CLI + MCP]` | Multi-target `PROSE`/`ALL` prunes 0-match docs; `file_link` always rewrites |
| [S27](#s27-contextually-disambiguate-a-match-cli-and-edit-across-a-section-boundary-mcp) | Contextual match and cross-section edit | `[CLI + MCP]` | CLI `--after-context`; MCP cross-section `scope="all"` preserves keys |
| [S28](#s28-undo-extraction-consistently-with-forward-removal) | Undo extraction consistently with removal | `[MCP]` | Empty receiver deletes with dangling warning; late `#fragment` rejects |
| [S29](#s29-refuse-silent-target-switch-and-unclosed-code-fences) | Refuse silent target switch and unclosed fences | `[MCP]` | Duplicate-sibling slug shift (`AMBIGUOUS`); unclosed fence (`CONSTRAINT`) |
| [S30](#s30-uniform-and-grouped-removal-across-any-vfs-node-kind) | Uniform and grouped removal across VFS kinds | `[CLI + MCP]` | All `VfsEntryKind`s, payload caps, `.gitignore`/symlink refusal, mixed-kind |

## Successful workflows

Most examples use `diff="full"` to illustrate requests. See [preview and diff formats](./architecture.md#preview-and-diff-formats) for `stats`, `files` (default), `ops`, `trimmed`, and `full` output shapes and ceilings.

### S01. Move one section to another document

`guide.md` has `# Guide` above `## Installation` with a child `### Linux`. The workspace README links to `guide.md#linux`. Moving Installation into a new `tutorials/setup.md` carries Linux, rebases its relative image links, and updates the README reference to follow Linux.

```py
e1 = prepare_edit(
    {
        "op": "move",
        "source": "guide.md/# Guide/## Installation",
        "destination": "tutorials/setup.md",
        "repair_links": True,
    },
    diff="full",
).edit_id  # shorthand for PreviewResponse["edit_id"]
apply_edit(e1)
undo_edit(e1)
```

Internally, `Move` detaches and attaches the original subtree inside `VfsDraft`, promoting `## Installation` to H1 and inheriting the donor's line endings in the vacant `tutorials/setup.md`. `ReferenceIndex` computes repairs from final virtual addresses. `Engine` builds a storage-neutral `BatchSpec` IR and `StorageSession.compile` produces a physical `FileBatch` (receiver written before donor). On undo, `CommittedTransaction.prepare_undo` restores the subtree into its proven donor gap and removes the now-empty created `tutorials/setup.md` (and owned empty `tutorials/` directory via `CreatedDirectories`).

Extracting into an existing directory (`"destination": "tutorials"`) derives `tutorials/installation.md` from the heading's slug in its original document (including any duplicate-heading suffix). Supplying a vacant explicit `.md` filename (`"destination": "new/tutorials/setup.md"`) creates missing parent directories after verifying vacancy; a missing path without a `.md` suffix is invalid. The sequence diagram below is the canonical full lifecycle envelope (`WorkspaceLock`, `TransactionStore`, `publication`, `mark_published`, and `complete_commit` / `complete_undo`); diagrams in `S02`--`S12` replace repeated standard apply/undo sequences with summary notes referencing `S01`, and `S13`--`S19` abbreviate `WorkspaceLock` and `TransactionStore`.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S01 section extraction lifecycle
    accDescr: Canonical preview, apply, and undo lifecycle across MCP, Backend, TransactionStore, Transaction, VfsDraft, and StorageSession.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant Store as TransactionStore
    participant T as Transaction
    participant V as VfsDraft
    participant S as StorageSession
    C->>M: Preview move
    M->>M: Validate discriminated request
    M->>B: prepare(Move, repair_links=True)
    B->>B: Acquire WorkspaceLock
    B->>T: plan(session, Move)
    T->>V: Stage Move in VfsDraft
    V->>S: Lazy virtual reads (donor, destination, referrers)
    S-->>V: Entries and normalized text
    V->>V: Transfer subtree & propose LinkRepairs
    T->>S: compile(spec)
    S-->>T: FileBatch
    T-->>B: PendingTransaction
    B->>Store: register(pending) -> e1
    B->>B: Release WorkspaceLock
    B-->>M: EditResult(e1)
    M-->>C: Preview
    C->>M: Apply e1
    M->>B: apply(e1)
    B->>B: Acquire WorkspaceLock
    B->>T: pending.revalidate(session)
    T->>V: Stage pinned Move on live workspace
    V->>S: Lazy live virtual reads
    S-->>V: Current entries and text
    T->>S: compile(spec)
    S-->>T: FileBatch
    T-->>B: ValidatedCommit
    B->>Store: Enter publication(e1) (busy=1)
    B->>S: publish(batch)
    S-->>B: PhysicalEvidence
    B->>Store: guard.mark_published()
    B->>T: validated.commit(evidence) -> CommittedTransaction
    B->>Store: guard.complete_commit(committed) (busy=0)
    B->>B: Release WorkspaceLock
    B-->>M: ApplyResult(e1, status="applied")
    M-->>C: Success
    C->>M: Undo e1
    M->>B: undo(e1)
    B->>B: Acquire WorkspaceLock
    B->>T: committed.prepare_undo(session)
    T->>V: Stage inverse on live workspace
    V->>S: Lazy live virtual reads
    S-->>V: Current entries and text
    T->>S: compile(spec, prior=evidence)
    S-->>T: Inverse FileBatch
    T-->>B: ValidatedUndo
    B->>Store: Enter publication(e1) (busy=1)
    B->>S: publish(inverse.batch)
    S-->>B: PhysicalEvidence
    B->>Store: guard.mark_published()
    B->>Store: guard.complete_undo() (delete row & blobs)
    B->>B: Release WorkspaceLock
    B-->>M: ApplyResult(e1, status="undone")
    M-->>C: Success
```

### S02. Split mutually linked sections

`docs/operations.md` contains `## Move a guide` and `## Split a checklist`, each linking to the other with a same-document fragment. Extract both into `docs/tutorials/` in one grouped `move` using `items`, leaving the introduction in the donor. Relative asset links inside either moved section rebase with an additional `../`.

```py
e2 = prepare_edit(
    {
        "op": "move",
        "repair_links": True,
        "items": [
            {
                "source": "docs/operations.md/# Operations/## Move a guide",
                "destination": "docs/tutorials/move.md",
            },
            {
                "source": "docs/operations.md/# Operations/## Split a checklist",
                "destination": "docs/tutorials/split.md",
            },
        ],
    },
    diff="full",
).edit_id
apply_edit(e2)
undo_edit(e2)
```

Both donors bind against the original snapshot before either moves. One final `ReferenceIndex.propose_repairs` pass rewrites mutual links to `split.md#split-a-checklist` and `move.md#move-a-guide`. `StorageSession.compile` emits writes for both receivers (`docs/tutorials/move.md`, `docs/tutorials/split.md`) and any unmoved external referrers before modifying the donor `docs/operations.md` (`WriteDependency`). Undo checks both receivers and all committed link effects before restoring either transfer; if adjacent, both moved siblings share one outer restoration gap, and an independent introduction added to the donor survives both apply and undo.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S02 grouped split with mutual links
    accDescr: Preview, apply, and undo of extracting two mutually linked sibling sections in one transaction.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    participant S as StorageSession
    C->>M: Preview split
    M->>B: prepare(Move1, Move2, repair_links=True)
    B->>T: plan(session, two Moves)
    T->>V: Bind both donors, attach both, repair mutual links once
    T->>S: compile(spec)
    T-->>B: PendingTransaction
    B-->>M: EditResult(e2)
    M-->>C: Preview
    Note over C,S: Apply e2 and undo e2 follow the standard S01 lifecycle (receiver-first publish, shared outer gap restore)
```

### S03. Merge sections with duplicate titles

Two documents, `intro.md` and `advanced.md`, each contain `## Examples`. Merge both sections after existing content in `handbook.md` in that order while a third file links to each original `## Examples`.

```py
e3 = prepare_edit(
    {
        "op": "move",
        "repair_links": True,
        "source": [
            "intro.md/# Intro/## Examples",
            "advanced.md/# Advanced/## Examples",
        ],
        "destination": "handbook.md",
    },
    diff="full",
).edit_id
apply_edit(e3)
```

Assuming `handbook.md` has no prior `Examples` heading, final anchors become `handbook.md#examples` and `handbook.md#examples-1` in destination order. Reference repair resolves each link to its exact original section object and renders `handbook.md` once.

For a standalone **document merge** (`{"op": "move", "source": "tutorials/installation.md", "destination": "handbook.md", "repair_links": True}`):

- The engine consumes the source document and appends it under `handbook.md`'s enclosing H1.
- When merging one donor into an existing empty `.md` file, it promotes a lone non-list root without preamble to H1, or synthesizes `# <receiver-stem>` if preamble or multiple/zero roots exist.
- Donor frontmatter is rejected by default with `ConflictError(Reason.CONSTRAINT)` unless `drop_donor_frontmatter=True` is passed (which discards it with a preview warning and restores it verbatim on undo). Passing `drop_donor_frontmatter=True` on a non-merge `move` is rejected with `ConflictError(Reason.CONSTRAINT)`.
- Writes preserve the receiver's BOM/EOL encoding; undo restores the donor's recorded encoding.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S03 merge with duplicate heading slugs
    accDescr: Merging two identically titled sections into one receiver with deterministic suffix disambiguation and receiver-first publication.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    participant S as StorageSession
    C->>M: Preview merge
    M->>B: prepare(Move1, Move2, repair_links=True)
    B->>T: plan(session, two Moves)
    T->>V: Append both distinct sections & assign final slugs
    T->>S: compile(spec)
    T-->>B: PendingTransaction
    B-->>M: EditResult(e3)
    M-->>C: Preview
    Note over C,S: Apply e3 follows the standard S01 lifecycle (publishes receiver before donors)
```

#### Folder variant of S03

See also [S17](#s17-undo-a-folder-merge-into-an-empty-file) and [S18](#s18-reject-folder-merge-undo-after-edits-under-the-wrapper) for empty-receiver wrapper undo behavior. Moving a directory into a Markdown parent (`{"op": "move", "source": "docs/notes", "destination": "docs/installation.md/## Installation/### Notes", "repair_links": True}`) discovers direct eligible Markdown files in ascending filename order (`01-install.md`, `02-debug.md`), leaving the folder, subdirectories, ignored files, and assets (`diagram.png`, `archive/older.md`) in place.

```text
### Notes
#### Install
##### Requirements
#### Debug
##### Logs
```

Moves or merges that would push any heading beyond CommonMark H6 are rejected before writing with `ConflictError(Reason.CONSTRAINT)` naming the offending heading. If another eligible direct Markdown file appears in `docs/notes/` before apply, `apply` rejects (`FILE_CHANGED`). Before undo, all original donor paths must be vacant before reversing any transfer.

### S04. Reorder siblings within a file

`guide.md` starts with `# Guide`, then `## Setup`, then `### Steps` followed by `### Prerequisites`. Move `### Prerequisites` before `### Steps`.

```py
query(root="guide.md")
e4 = prepare_edit(
    {
        "op": "move",
        "source": "guide.md/# Guide/## Setup/### Prerequisites",
        "destination": "guide.md/# Guide/## Setup",
        "before": "### Steps",
        "repair_links": True,
    },
    diff="full",
).edit_id
apply_edit(e4)
```

`VfsDraft` resolves source and sibling anchor before detaching anything, reorders the same section object in its parent child list, preserves descendants, and checks final slug bindings. With no anchor changes, the batch contains one file change.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S04 sibling reorder
    accDescr: Reordering sibling sections within one document using an explicit before anchor.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    participant S as StorageSession
    C->>M: query(root="guide.md")
    M-->>C: Heading VfsPaths
    C->>M: Preview reorder
    M->>B: prepare(Move with before="### Steps")
    B->>T: plan(session, Move)
    T->>V: Resolve sibling anchor before detach & check slugs
    T->>S: compile(spec)
    T-->>B: PendingTransaction
    B-->>M: EditResult(e4)
    M-->>C: Preview
    Note over C,S: Apply e4 follows the standard S01 lifecycle (single-file batch)
```

### S05. Copy a reusable section

Copy `## Troubleshooting` from `guide.md` to the end of `support/faq.md`, retaining descendants. Repeating `copy` clones normally (uniform with `insert`).

```py
e5 = prepare_edit(
    {
        "op": "copy",
        "source": "guide.md/# Guide/## Troubleshooting",
        "destination": "support/faq.md",
        "repair_links": True,
    },
    diff="full",
).edit_id
apply_edit(e5)
apply_edit(e5)  # Committed retry: verify_applied without rewriting files
undo_edit(e5)

# Grouped section copy: 2+ copies targeting one vacant .md file synthesize `# <receiver-stem>` H1 wrapper (`# quickstart`)
# (whereas a single section copy into a vacant .md file promotes its root to H1 with no wrapper).
e5b = prepare_edit(
    {
        "op": "copy",
        "source": ["guide.md/# Guide/## Setup", "guide.md/# Guide/## Troubleshooting"],
        "destination": "support/quickstart.md",
    },
    diff="files",
).edit_id
```

`Insert(content=source_path, ...)` clones the subtree; original inbound links stay on the source while relative links inside the copy rebase to `support/faq.md`. A committed retry calls `CommittedTransaction.verify_applied(session)` without publishing. Undo removes only the owned clone.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S05 section copy with retry and undo
    accDescr: Copying a section subtree, verifying committed retry without disk writes, and undoing the owned clone.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    C->>M: Preview copy
    M->>B: prepare(Insert copy, repair_links=True)
    B->>T: plan(session, Insert)
    T->>V: Clone subtree & rebase links
    V-->>T: SubtreeChange insertion + source evidence
    T-->>B: PendingTransaction
    B-->>M: EditResult(e5)
    M-->>C: Preview
    Note over C,V: Apply e5 follows the standard S01 lifecycle
    opt Retry committed e5
        C->>M: Apply e5 again
        M->>B: apply(e5)
        B->>T: committed.verify_applied(session)
        T-->>B: Verified (no publication)
        B-->>M: ApplyResult(e5, status="verified")
        M-->>C: Success
    end
    Note over C,V: Undo e5 follows the standard S01 lifecycle (removes owned clone)
```

### S06. Remove an obsolete section and restore it

`guide.md` contains `## Quickstart`, `## Legacy`, and `## Reference`. The README links to `guide.md#legacy`, with no other `Legacy` heading in the file.

```py
e6 = prepare_edit(
    {
        "op": "remove",
        "target": "guide.md/# Guide/## Legacy",
    },
    diff="full",
).edit_id
apply_edit(e6)
undo_edit(e6)
```

`Remove` detaches `## Legacy` and its descendants. `ReferenceIndex.check_safety` warns about the dangling README link while preserving its spelling (`remove` has no `repair_links` flag) and rejects any silent redirection to a duplicate sibling. Undo restores the subtree in the proven gap between `## Quickstart` and `## Reference`.

Inserting a section uses the same placement model: `{"op": "insert", "destination": "guide.md/# Guide", "before": "## Reference", "content": "## FAQ\n\nCommon questions.\n"}`.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S06 section removal and gap restoration
    accDescr: Removing a section with dangling-link warning and restoring it into its verified sibling gap on undo.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    C->>M: Preview removal
    M->>B: prepare(Remove)
    B->>T: plan(session, Remove)
    T->>V: Detach section & run ReferenceIndex.check_safety
    V-->>T: SubtreeChange removal, GapEvidence, dangling warning
    T-->>B: PendingTransaction
    B-->>M: EditResult(e6) with warning
    M-->>C: Preview and warning
    Note over C,V: Apply e6 and undo e6 follow the standard S01 lifecycle (undo restores subtree into proven sibling gap)
```

### S07. Rename a heading and repair inbound links

Change `## Installation` to `## Setup` inside `guide.md` while README links to `guide.md#installation`. An independent paragraph is added inside `## Installation` after preview.

```py
e7 = prepare_edit(
    {
        "op": "update",
        "target": "guide.md/# Guide/## Installation",
        "scope": "heading",
        "old": "Installation",
        "new": "Setup",
        "repair_links": True,
    },
    diff="full",
).edit_id
apply_edit(e7)
undo_edit(e7)
```

`Update(scope=HEADING)` owns only the title and its derived link repair. Revalidation preserves the independent body paragraph while verifying the title and reviewed link bindings. Undo restores `Installation` and the old anchor while preserving the paragraph. A newly introduced unreviewed link repair invalidates this structural edit (`FILE_CHANGED`).

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S07 heading rename with concurrent body edit
    accDescr: Renaming a heading and repairing inbound links while preserving an unrelated body edit across apply and undo.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    participant S as StorageSession
    C->>M: Preview heading rename
    M->>B: prepare(Update HEADING, repair_links=True)
    B->>T: plan(session, Update)
    T->>V: Rename heading & propose inbound anchor repair
    T-->>B: PendingTransaction
    B-->>M: EditResult(e7)
    M-->>C: Preview
    Note over S: Independent body paragraph added to Installation
    Note over C,S: Apply e7 and undo e7 follow the standard S01 lifecycle (both revalidate live text and preserve the independent paragraph)
```

### S08. Relocate a directory with assets and reject unreviewed late links

Move `docs/tutorials` to `learning`. The subtree contains Markdown files, an opaque image, and an empty directory. Moving a directory to a vacant path covers both in-place directory renames (`"docs/tutorials"` -> `"docs/guides"`) and cross-path relocations (`"docs/tutorials"` -> `"learning"`):

- Updates workspace backlinks targeting the directory itself, nested documents/`#fragment` anchors, and opaque assets.
- Rebases outbound relative links inside moved Markdown files.
- Targeting an existing directory (such as `"archive"`) relocates under `"archive/tutorials"`.

In this sequence, another file introduces a new inbound link after preview; after a fresh preview and apply, a third note links to the relocated files before undo.

```py
e8 = prepare_edit(
    {
        "op": "move",
        "source": "docs/tutorials",
        "destination": "learning",
        "repair_links": True,
    },
    diff="full",
).edit_id
# Late unreviewed inbound link added after preview -> apply_edit(e8) rejects with FILE_CHANGED.
apply_edit(e8)
# Re-preview as e8b to include the new link, apply e8b, then add another inbound link.
e8b = prepare_edit(
    {
        "op": "move",
        "source": "docs/tutorials",
        "destination": "learning",
        "repair_links": True,
    },
    diff="full",
).edit_id
apply_edit(e8b)
# Newly authored post-commit link -> prepare_edit(edit_id=e8b) and undo_edit(e8b) reject with UNDO_FILE_CHANGED.
prepare_edit(edit_id=e8b, diff="full")
undo_edit(e8b)
```

Key relocation rules:

- **Inventory without reading opaque bytes:** `StorageSession` validates endpoints and captures the complete subtree membership inventory (including ignored entries, opaque assets, and empty directories) without opening opaque bytes.
- **Strict reviewed-only link repair (`repair_links=True`):** Matching structural transfers uniformly, physical relocations reject unreviewed late links instead of silently modifying an unreviewed file:
  - A late inbound link added between preview and apply rejects apply with `FILE_CHANGED`.
  - A newly authored post-commit link rejects both `prepare_edit(edit_id=e8b)` and `undo_edit(e8b)` with `UNDO_FILE_CHANGED` (remove the new link or run a separate inverse `move` to include it).
  - By contrast, `S28` extraction undo deletes an empty created receiver with a dangling-link warning because no unreviewed referrer file is modified.
- **Identity refresh on publish:** During `StorageSession.publish`, moved-member identities inside opaque `PhysicalEvidence` are refreshed for moved files rewritten during publication, keeping undo valid while still rejecting external post-commit replacements.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S08 directory relocation rejecting unreviewed late links
    accDescr: Relocating a directory with opaque assets while rejecting unreviewed late inbound links uniformly on apply and undo.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    participant S as StorageSession
    C->>M: Preview directory relocation
    M->>B: prepare(Move, repair_links=True)
    B->>T: plan(session, Move)
    T->>V: Stage Relocation & propose link repairs
    T->>S: compile(spec) with relocation inventory
    T-->>B: PendingTransaction
    B-->>M: EditResult(e8)
    M-->>C: Preview
    Note over S: New inbound link arrives before apply
    C->>M: Apply e8
    M->>B: apply(e8)
    B->>T: pending.revalidate(session)
    T-->>B: ConflictError(Reason.MODIFIED)
    B-->>M: TransactionError(FILE_CHANGED)
    Note over C,S: Re-preview e8b and apply via S01 lifecycle (publish refreshes moved member identities)
    Note over S: Another inbound link arrives before undo
    C->>M: Undo e8b
    M->>B: undo(e8b)
    B->>T: committed.prepare_undo(session)
    T-->>B: ConflictError(Reason.MODIFIED)
    B-->>M: TransactionError(UNDO_FILE_CHANGED)
```

### S09. Move several linked files together

Relocate `docs/setup.md` and `docs/usage.md` into existing directory `learning/` in one transaction. They link to each other and both link to `docs/assets/logo.png`.

```py
e9 = prepare_edit(
    {
        "op": "move",
        "source": ["docs/setup.md", "docs/usage.md"],
        "destination": "learning",
        "repair_links": True,
    },
    diff="full",
).edit_id
apply_edit(e9)
```

`EditWorkspace.validate_relocations` checks all endpoints together against one inventory and final path map, rejecting overlapping paths, chains (`A -> B` with `B -> C`), cycles, and same-inode or case-folded aliases (while permitting case-only renames), and rejecting mixing relocations with merges or section moves. Mutual links stay valid, shared image links become `../docs/assets/logo.png`, and each file appears once in the compiled `FileBatch`.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S09 grouped linked-file relocation
    accDescr: Moving two mutually linked Markdown files into a shared destination directory in one transaction.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    participant S as StorageSession
    C->>M: Preview grouped file move
    M->>B: prepare(Move1, Move2, repair_links=True)
    B->>T: plan(session, two Moves)
    T->>V: Validate grouped endpoints & repair mutual/shared links once
    T->>S: compile(spec)
    T-->>B: PendingTransaction
    B-->>M: EditResult(e9)
    M-->>C: Preview
    Note over C,S: Apply e9 follows the standard S01 lifecycle
```

### S10. Replace matching text inside a direct body

`guide.md` contains `## Installation`, whose direct body mentions `SQLite` twice while its child `### Examples` also mentions `SQLite`. Replace only direct-body matches with `PostgreSQL`.

```py
e10 = prepare_edit(
    {
        "op": "update",
        "target": "guide.md/# Guide/## Installation",
        "scope": "body",
        "old": "SQLite",
        "new": "PostgreSQL",
    },
    diff="full",
).edit_id
apply_edit(e10)
undo_edit(e10)
```

Supplying `old` and `new` in MCP `update` selects all eligible matches inside `Fragment.BODY` (excluding title and children). Preview warns if `PostgreSQL` already appears in scope (without rejecting apply solely because `new` exists). If a pending scoped edit's reviewed `old` match set changed externally before apply, apply rejects with `FILE_CHANGED`. Undo verifies each committed occurrence together with its exact local context before reversing, rejecting (`UNDO_FILE_CHANGED`) if the surrounding prose was rewritten rather than mutating unrelated new text.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S10 direct-body literal replacement
    accDescr: Replacing eligible occurrences in a section's direct body with exact committed-slice undo verification.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    C->>M: Preview direct-body replacement
    M->>B: prepare(Update BODY)
    B->>T: plan(session, Update)
    T->>V: Record disjoint TextChanges inside Fragment.BODY
    T-->>B: PendingTransaction
    B-->>M: EditResult(e10)
    M-->>C: Preview
    Note over C,V: Apply e10 and undo e10 follow the standard S01 lifecycle (undo verifies exact committed slices and local context)
```

### S11. Independently preview and undo changes in one paragraph

`## Installation` contains `Use SQLite with Python.` Two previews start from the same initial file.

```py
a = prepare_edit(
    {
        "op": "update",
        "target": "guide.md/# Guide/## Installation",
        "scope": "body",
        "old": "SQLite",
        "new": "PostgreSQL",
    },
    diff="full",
).edit_id
b = prepare_edit(
    {
        "op": "update",
        "target": "guide.md/# Guide/## Installation",
        "scope": "body",
        "old": "Python",
        "new": "Rust",
    },
    diff="full",
).edit_id
apply_edit(a)
apply_edit(b)
undo_edit(a)
undo_edit(b)
```

Intermediate text is `Use PostgreSQL with Rust.`; undoing `a` yields `Use SQLite with Rust.`; undoing `b` restores `Use SQLite with Python.` Surviving text files revalidate logically against their own `ChangeSet` evidence across independent edits and external atomic saves, so publishing `a` never invalidates or mutates `b`. Both apply orders and both undo orders succeed.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S11 independent edits in one paragraph
    accDescr: Two concurrent previews targeting distinct words in the same paragraph applying and undoing in arbitrary order.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant T as Transaction
    participant S as StorageSession
    C->>M: Preview a and b from same base
    M->>B: prepare(a), prepare(b)
    B-->>M: EditResult(a), EditResult(b)
    M-->>C: Both previews
    C->>M: Apply a
    M->>B: apply(a)
    B->>T: a.revalidate(session) -> ValidatedCommit
    B->>S: publish(a) -> "Use PostgreSQL with Python."
    B-->>M: Applied a
    C->>M: Apply b
    M->>B: apply(b)
    B->>T: b.revalidate(session) on live text -> ValidatedCommit
    B->>S: publish(b) -> "Use PostgreSQL with Rust."
    B-->>M: Applied b
    C->>M: Undo a
    M->>B: undo(a)
    B->>T: a.prepare_undo(session) -> ValidatedUndo
    B->>S: publish(inverse a) -> "Use SQLite with Rust."
    B-->>M: Undone a
    C->>M: Undo b
    M->>B: undo(b)
    B->>T: b.prepare_undo(session) -> ValidatedUndo
    B->>S: publish(inverse b) -> "Use SQLite with Python."
    B-->>M: Undone b
```

### S12. Apply a two-hunk V4A patch (CLI-only)

The `## Installation` direct body contains `Install using pip.` and `Run python app.py.`, each appearing once on its own line. Because V4A `patch` is CLI-only (coding agents use built-in file-edit tools or `update` in MCP), this scenario runs via `mdrefit prepare patch`.

```sh
e12=$(printf '@@\n-Install using pip.\n+Install using uv.\n@@\n-Run python app.py.\n+Run uv run app.py.\n' \
  | mdrefit prepare patch "guide.md/# Guide/## Installation" --diff full -F json \
  | jq -r '.edit_id')
mdrefit apply "$e12"
mdrefit undo "$e12"
```

`Backend.prepare` receives the two ordered contextual `BODY` `Update` operations produced by the CLI adapter's pure `parse_v4a(target, patch)` call against `guide.md/# Guide/## Installation` (when `target` has no virtual heading tail, `parse_v4a` emits `UpdateScope.ALL` targeting `Fragment.DOCUMENT`, full post-frontmatter Markdown, preserving frontmatter and heading structure; syntax errors raise `InputError(INVALID_OPERATION)`). Each hunk requires one exact full-line match honoring ordered anchor lines and EOF constraints. Both hunks enter one `ChangeSet` and one guarded inverse; any stale or ambiguous hunk rejects the entire request.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S12 atomic multi-hunk V4A patch
    accDescr: Translating a two-hunk V4A patch into contextual BODY updates, applying atomically, and undoing both hunks together via CLI.
    actor C as CLI user
    participant M as CLI
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    C->>M: Preview patch
    M->>M: parse_v4a -> two contextual BODY Updates
    M->>B: prepare(*updates)
    B->>T: plan(session, two Updates)
    T->>V: Resolve ordered disjoint hunks
    T-->>B: PendingTransaction
    B-->>M: EditResult(e12)
    M-->>C: Preview
    Note over C,V: Apply e12 and undo e12 follow the standard S01 lifecycle (both hunks publish and reverse together)
```

## Refusal and recovery workflows

### S13. Apply fails before publication (CLI `S12`)

Preview `S12`, then externally change `Run python app.py.` to `Run python demo.py.` before applying.

```sh
mdrefit apply "$e12"  # ExitCode.CONFLICT (3): TransactionError(FILE_CHANGED, reason=Reason.MODIFIED), no writes
```

`PendingTransaction.revalidate` fails on the second hunk and discards the draft without writing. `Backend.apply` translates `ConflictError(MODIFIED)` into `TransactionError(FILE_CHANGED, reason=Reason.MODIFIED)` while leaving `e12` pending.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S13 apply rejected before writes
    accDescr: Stale second patch hunk causes Backend.apply to reject with FILE_CHANGED and leave disk untouched.
    actor C as CLI user
    participant M as CLI
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    participant S as StorageSession
    Note over S: Second old line modified externally
    C->>M: mdrefit apply e12
    M->>B: apply(e12)
    B->>T: pending.revalidate(session)
    T->>V: Stage reviewed Updates against live text
    V-->>T: ConflictError(MODIFIED)
    T-->>B: ConflictError(MODIFIED)
    B-->>M: TransactionError(FILE_CHANGED, reason=MODIFIED)
    M-->>C: Error (exit 3, no writes, e12 still pending)
```

### S14. Undo fails before publication

Apply `S02`, then rewrite a paragraph inside `# Split a checklist` in `docs/tutorials/split.md`.

```py
e2 = prepare_edit(...)  # S02 split request
apply_edit(e2)
undo_edit(e2)  # TransactionError(UNDO_FILE_CHANGED, reason=Reason.MODIFIED), no writes
```

`CommittedTransaction.prepare_undo` verifies every committed moved subtree and outer donor gap before publishing. Because the extracted subtree changed, `Backend.undo` translates `ConflictError(MODIFIED)` to `TransactionError(UNDO_FILE_CHANGED, reason=Reason.MODIFIED)`, leaving files and the committed `e2` record intact.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S14 undo rejected before writes
    accDescr: External edit to an extracted section causes Backend.undo to reject with UNDO_FILE_CHANGED without touching disk.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    participant S as StorageSession
    Note over S: Paragraph edited inside extracted split.md
    C->>M: Undo e2
    M->>B: undo(e2)
    B->>T: committed.prepare_undo(session)
    T->>V: Validate committed subtrees and outer donor gap
    V-->>T: ConflictError(MODIFIED)
    T-->>B: ConflictError(MODIFIED)
    B-->>M: TransactionError(UNDO_FILE_CHANGED, reason=MODIFIED)
    M-->>C: Error (files untouched, e2 remains committed)
```

### S15. Publication fails after a receiver write

Apply `S01` with a missing `tutorials` directory. After `revalidate()` returns `ValidatedCommit`, `Backend.apply` enters `store.publication(e1)` (persisting `busy=1` before any workspace write) and calls `StorageSession.publish(batch)`. The receiver file publishes, then the donor write fails (or `KeyboardInterrupt`/`anyio` cancellation fires).

```py
e1 = prepare_edit(...)  # S01 request
apply_edit(e1)  # CommitError (compensated) or TransactionError(MANUAL_RECOVERY)
```

Publication verifies each written file immediately after replacement, orders unmoved receivers before modifying donors (`WriteDependency` topological ordering), and reverses completed steps on failure so a failed write or cancellation never loses both copies:

- **Verified compensation:** Storage restores completed steps and removes verified empty owned `CreatedDirectories`, raising `CommitError`. While `not published`, the `publication(e1)` guard clears `busy=0` automatically and leaves `e1` pending.
- **Uncertain ownership or post-publish failure:** Storage raises `TransactionError(MANUAL_RECOVERY, uncertain_paths=...)`, or after `publish()` succeeds `Backend` calls `guard.mark_published()` inside deferred signal handling and a subsequent `guard.complete_commit(committed)` failure (`SQLITE_FULL`, read-only DB) or cancellation fires. The guard leaves `busy=1` persisted so subsequent `store.require(e1)` calls block blind replay with `MANUAL_RECOVERY`.
- **CLI recovery resolution:** Run `mdrefit status` to inspect `busy=1` rows (`uncertain_paths`), repair files manually, and clear with `mdrefit gc --include-busy` for the affected workspace (`-W PATH`). See [Orchestration, stores, and preview](./architecture-contracts.md#orchestration-stores-and-preview) for TTL-exemption, `--include-busy --all` refusal, and `--older-than` rules.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S15 partial publication failure and compensation
    accDescr: Scoped store busy guard, WriteDependency check, reverse-order compensation yielding CommitError, mid-publish MANUAL_RECOVERY, or post-publish mark_published failure.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant Store as TransactionStore
    participant S as StorageSession
    C->>M: Apply e1
    M->>B: apply(e1)
    B->>Store: Enter publication(e1) (busy=1)
    B->>S: publish(batch)
    S->>S: Check TOCTOU guards, create tutorials/, stage files
    S->>S: Publish receiver tutorials/setup.md
    S->>S: Verify published receiver before donor write (WriteDependency order)
    alt Safe compensation verified before completion
        S->>S: Donor write fails & reverse-order compensation succeeds
        S-->>B: CommitError
        B->>Store: Guard __exit__ (not published) clears busy=0, e1 remains pending
        B-->>M: CommitError
    else Ownership or restoration uncertain
        S->>S: Compensation fails or ownership uncertain
        S-->>B: TransactionError(MANUAL_RECOVERY, uncertain_paths)
        B->>Store: Guard __exit__ preserves busy=1 (TTL-exempt)
        B-->>M: MANUAL_RECOVERY
    else Publish succeeds, then store finish fails or cancels
        S-->>B: PhysicalEvidence
        B->>Store: guard.mark_published() (deferred signals active)
        B->>Store: guard.complete_commit(committed) fails or cancels
        B->>Store: Guard __exit__ (published=True) preserves busy=1
        B-->>M: MANUAL_RECOVERY
    end
    M-->>C: Recovery outcome
```

## Grouped undo and selection checks

### S16. Restore adjacent sections in source order

Under `# Guide`, H2 siblings are `Introduction`, `Install`, `Configure`, `Verify`, and `Reference`. Extract the middle three in scrambled request order (`Verify`, `Install`, `Configure`).

```py
e16 = prepare_edit(
    {
        "op": "move",
        "repair_links": True,
        "items": [
            {"source": "guide.md/# Guide/## Verify", "destination": "verify.md"},
            {"source": "guide.md/# Guide/## Install", "destination": "install.md"},
            {"source": "guide.md/# Guide/## Configure", "destination": "configure.md"},
        ],
    },
    diff="full",
).edit_id
apply_edit(e16)
# Edit Introduction's body independently.
undo_edit(e16)
```

All three before-images share one outer gap between `## Introduction` and `## Reference`. Undo restores `Install`, `Configure`, and `Verify` in original source order while keeping the `Introduction` edit. If a new sibling was inserted into that gap before undo, the entire inverse rejects (`UNDO_FILE_CHANGED`) and retains all three files.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S16 contiguous run restoration in source order
    accDescr: Verifying all three extracted receivers and one shared outer gap before restoring sections in original order.
    participant M as MCP
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    participant S as StorageSession
    M->>B: undo(e16)
    B->>T: committed.prepare_undo(session)
    T->>V: Verify 3 receivers & 1 shared outer gap
    alt Gap vacant and receivers intact
        V-->>T: Restore run in source order
        B->>S: publish(inverse.batch)
    else Occupied or modified
        T-->>B: ConflictError(Reason.MODIFIED)
        B-->>M: UNDO_FILE_CHANGED (no writes)
    end
```

### S17. Undo a folder merge into an empty file

An existing empty `handbook.md` receives `notes/01-install.md` and `notes/02-configure.md`, each with one H1.

```py
e17 = prepare_edit(
    {
        "op": "move",
        "source": "notes",
        "destination": "handbook.md",
        "repair_links": True,
    },
    diff="full",
).edit_id
apply_edit(e17)
undo_edit(e17)
```

Preview lists both donor removals and a synthesized `# handbook` H1 `WrapperChange` (from `handbook.md`'s stem; tagged `derived` in `files` mode and shown per file in `ops` mode). Inside the merged document, leading blank lines are dropped from the first donor above `## Install` and `## Configure`, while `ConsumedDocument` stores exact original donor bytes for verbatim restoration. Undo verifies donor vacancy, restores both donors (guarded by `WriteDependency`), removes the now-empty owned wrapper, and leaves `handbook.md` existing and empty.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S17 folder merge into empty file and undo
    accDescr: Receiver-first merge with synthesized H1 wrapper and donor-first undo removing the empty wrapper.
    participant M as MCP
    participant B as Backend
    participant S as StorageSession
    M->>B: apply(e17)
    B->>S: Write handbook (# handbook wrapper), WriteDependency check, remove donors
    M->>B: undo(e17)
    B->>S: Restore both donors, WriteDependency check, remove empty wrapper in handbook
```

### S18. Reject folder-merge undo after edits under the wrapper

Repeat `S17` through apply, then insert `## FAQ` beneath the generated `# handbook` wrapper in a second transaction before undoing `e17`.

```py
e18 = prepare_edit(
    {
        "op": "insert",
        "destination": "handbook.md/# handbook",
        "content": "## FAQ\n\nRead this first.\n",
    },
    diff="full",
).edit_id
apply_edit(e18)
undo_edit(e17)  # Rejected: TransactionError(UNDO_FILE_CHANGED, reason=Reason.MODIFIED)
```

Because `handbook.md` was modified independently under the synthesized `# handbook` wrapper, folder-merge undo rejects with `UNDO_FILE_CHANGED` instead of partially unwinding the receiver (contrast with `S28`, which retains a created extraction receiver when it gains independent content).

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S18 reject folder-merge undo after edits under wrapper
    accDescr: Rejecting undo of a folder merge when an independent sibling section was added beneath the synthesized H1 wrapper.
    participant M as MCP
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    M->>B: undo(e17)
    B->>T: committed.prepare_undo(session)
    T->>V: Check synthesized # handbook wrapper unchanged
    V-->>T: ConflictError(Reason.MODIFIED) -- wrapper owns ## FAQ
    T-->>B: ConflictError(Reason.MODIFIED)
    B-->>M: TransactionError(UNDO_FILE_CHANGED, reason=MODIFIED)
```

### S19. Reject a newly ambiguous unindexed `VfsPath`

At preview, `guide.md/# Guide/## Installation` is unique, so its unindexed `VfsPath` resolves cleanly. Before apply, another writer adds a second identical sibling `## Installation` directly under `# Guide`.

```py
e19 = prepare_edit(
    {
        "op": "remove",
        "target": "guide.md/# Guide/## Installation",
    },
    diff="full",
).edit_id
# Another writer adds a second "## Installation" directly under "# Guide".
apply_edit(e19)  # Rejected: TransactionError(FILE_CHANGED, reason=Reason.AMBIGUOUS)
```

Revalidation resolves the pinned unindexed `VfsPath`, detects two matching siblings, and rejects apply without writing. A new preview using `guide.md/# Guide/## Installation[1]` disambiguates explicitly.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S19 ambiguous unindexed VfsPath rejection
    accDescr: Detecting a newly added duplicate sibling heading during apply revalidation and rejecting with AMBIGUOUS.
    participant M as MCP
    participant B as Backend
    participant T as Transaction
    participant V as VfsDraft
    M->>B: prepare(Remove guide.md/# Guide/## Installation)
    B-->>M: EditResult(e19)
    M->>B: apply(e19) after duplicate sibling added
    B->>T: pending.revalidate(session)
    T->>V: Resolve unindexed VfsPath
    V-->>T: ConflictError(AMBIGUOUS)
    T-->>B: ConflictError(AMBIGUOUS)
    B-->>M: TransactionError(FILE_CHANGED, reason=AMBIGUOUS)
```

## Query, everyday, and safeguard workflows

Scenarios `S20`--`S30` cover the remaining workflows in [use cases](./use-cases.md) using the MCP and CLI surfaces.

### S20. Query workspace structure, aggregate, read slices, and check links

Explore `docs/` lazily over `VirtualWorkspace` with the lean 8-parameter MCP `query` tool (`max_depth`, `heading_depth`, `template`, `select`, `skip`, `limit`, `workspace`; compact 2--4 key summaries when `select=None` and `template=None`, or full non-null `VfsNode` records via `select="."`) and all four built-in templates (`broken_links`, `links`, `backlinks`, `frontmatter`), plus CLI-only audit and aggregation flags (`--slurp`, `-I`/`--no-ignore`, `-E`/`--exclude`, `--meta`).

````py
# 1. Direct entries in docs/ + all nested headings, no subdirectory recursion
query(root="docs", max_depth=1, heading_depth=None)

# 2. File tree only (heading_depth=0 opens zero Markdown files; compact 2-3 key summaries by default)
query(root="docs", max_depth=None, heading_depth=0)

# 3. Stream per-node jq filter across docs/ (default limit=100 per page, up to 1000)
query(
    root="docs",
    select='select(.kind == "section" and .title == "FAQ") | .path',
)

# 4. Filter by parsed YAML 1.2 / TOML frontmatter, byte size, suffix, slug, or source line span
query(
    root="docs",
    template="frontmatter",
    select='select(.frontmatter.status == "draft") | .path',
)
query(
    root="docs",
    heading_depth=0,
    select='select(.kind == "file" and .size <= 5242880 and .suffix == ".png") | {path, size}',
)
query(
    root="docs",
    select='select(.kind == "section" and (.end_line - .line + 1) > 150) | {path, slug, lines: (.end_line - .line + 1)}',
)

# 5. Read a single section slice (heading_depth=0 stops at the root section) and filter direct body (auto-loaded by select AST)
query(
    root="docs/guide.md/# Guide/## Setup",
    heading_depth=0,
    select=".content",
)
query(
    root="docs/guide.md",
    select='select(.title == "Setup") | {path, body, content}',
)
query(
    root="docs",
    select='select(.kind == "section" and (.body | contains("```rust"))) | .path',
)

# 6. Built-in templates (broken_links auto-enables meta -> {scanned, excluded, skipped, total}; backlinks requires non-empty root)
query(root="docs", template="broken_links")
query(root="docs/guide.md/# Guide/## Setup", template="broken_links")
query(root="docs/guide.md/# Guide/## Setup", template="backlinks")
query(
    root="docs",
    template="links",
    select='select(.kind == "image") | {source, target}',
)
# Section-scoped lazy .links (auto-enabled by select AST)
query(
    root="docs/guide.md",
    select='select(.kind == "section" and .title == "Setup") | .links[]',
)
````

CLI-only audit and aggregation controls (`--slurp`, `-E`/`--exclude`, `-I`/`--no-ignore`, manual `--meta`):

```sh
# Cross-record aggregation (--slurp wraps the emitted jq array as [result]; pipe .[] to unpack)
mdrefit query docs --heading-depth 2 --slurp \
  -s 'map(select(.kind == "section" and .level == 2)) | group_by(.document) | map({doc: .[0].document, h2s: length})'

# Exclude fixture trees before symlink probing, or include .gitignore'd trees with manual --meta on stderr
mdrefit check-links docs -E 'tests/fixtures/**'
mdrefit query docs --template broken_links -I --meta
```

Key traversal, skipping, and metadata rules:

- **Depth pruning and lazy reads:** `max_depth` and `heading_depth` prune traversal upfront.
  - Referencing `.frontmatter` in `select` or using `template="frontmatter"` still extracts leading frontmatter when `heading_depth=0`, with zero heading parsing.
  - Referencing `.line`, `.end_line`, `.body_start`, or `.body_end` sets `line_spans=True` and opens documents consistently at `heading_depth=0`.
  - Opaque non-Markdown files stay unopened (omitting `content`, `body`, and `links` from serialized `VfsNode` records, which evaluate to `null` in `jq`).
  - Parsed frontmatter exposes deeply immutable `Frontmatter.data()` (`ruamel.yaml` YAML 1.2 safe / stdlib `tomllib`).
- **Root and `.gitignore` handling:**
  - Explicitly naming a `.gitignore`d `root` automatically traverses it, while still honoring deeper `.gitignore` rules inside `root` and always excluding `.git/`.
  - Passing an explicit non-empty `root` that does not exist raises `ConflictError(Reason.MISSING)` (with up to 5 close candidate `VfsPath` suggestions when the owning document exists).
  - `.gitignore` rules apply via `VirtualWorkspace.list_children(..., include_ignored=False, exclude_globs=...)` unless CLI `--no-ignore` is passed.
- **Symlinks, I/O errors, and `include_meta`:**
  - Read-only `query` always passes an `on_skipped` callback to both `resolve` and `list_children`, so symlinks (including explicit symlink `root`s and symlink link targets) are skipped safely regardless of `include_meta`.
  - When `include_meta=False` (the default for `links`, `backlinks`, and `frontmatter`), unreadable files (`IO_ERROR`), invalid UTF-8 (`DECODE_ERROR`), and files `> 5 MiB` (`FILE_TOO_LARGE`) still fail closed with `StorageError`.
  - When `include_meta=True` (automatic on `broken_links` or CLI `--meta`), `query` scans the full `root` subtree (or workspace `""` for `backlinks`), classifies skipped referenced link targets as `LinkStatus.SKIPPED` (never false `broken_*` or `ok`), and populates `meta` (`scanned`, `excluded` covering `.gitignore` and `exclude` globs, `skipped`, and `total`).
- **Templates, external links, and `slurp`:**
  - `backlinks` requires non-empty `root`, rejects explicit `max_depth` and `heading_depth`, and includes self-links (filterable via `select(.document != .resolved)`).
  - Workspace-escaping relative links such as `../outside.md` classify as `LinkStatus.EXTERNAL` (`resolved=None`).
  - Combining `slurp=True` with `include_meta=True` sets `meta.total` to the count of emitted post-aggregation values (`1` for a single array result).
  - Explicit `heading_depth` overrides alongside any template fail with `InputError(INVALID_QUERY)`.

### S21. Move queried sections into a new file (`# <receiver-stem>` wrapper; CLI pipeline)

Collect every `## FAQ` section across `docs/` into a new `docs/faq.md` in one link-repaired, undoable transaction using CLI `mdrefit query` piped into `mdrefit prepare move --from-json -` (in MCP, call `query(...)` first and pass returned paths via `source=[...]` or `items=[...]`).

```sh
e21=$(mdrefit query docs -s 'select(.kind == "section" and .title == "FAQ")' \
  | mdrefit prepare move --from-json - --to docs/faq.md --diff full -F json \
  | jq -r '.edit_id')
mdrefit apply "$e21"
mdrefit undo "$e21"

# Dynamic destination variant using --template frontmatter (assuming unique basenames across docs/):
# omit --to so jq emits `{source, destination, before?}` objects.
e21b=$(mdrefit query docs --template frontmatter \
  -s 'select(.frontmatter.status == "draft") | {source: .path, destination: ("archive/" + (.path | split("/") | last))}' \
  | mdrefit prepare move --from-json - --diff files -F json \
  | jq -r '.edit_id')
```

At preview, the CLI materializes the piped stream into concrete `VfsPath` sources pinned in `PendingTransaction` (raising `ConflictError(MISSING)` on an empty/whitespace-only stream). Duplicate `source` entries on `move` (or `(source, destination, before)` on `copy`) raise `ConflictError(Reason.AMBIGUOUS)` and invalid item dicts raise `ConflictError(Reason.CONSTRAINT)` (see [discriminated edit operation schemas](./cli-mcp-design.md#discriminated-edit-operation-schemas-mcp-5-op-vs-cli-6-op)). Because two or more sections extract into the same vacant `docs/faq.md`, the engine synthesizes a filename-derived `# faq` H1 `WrapperChange` above the `## FAQ` siblings (tagged `derived` in `files` mode and shown per file in `ops` mode).

### S22. Discard a preview and retry a committed apply

Preview a risky edit and discard it (zero disk writes), then preview and apply a safe edit and call `apply_edit` again on the committed ID.

```py
discarded = prepare_edit(
    {
        "op": "remove",
        "target": "guide.md/# Guide/## Setup",
    },
    diff="files",
).edit_id
# Review warnings and discard explicitly via undo_edit (deletes row/blobs, zero disk writes).
undo_edit(discarded)  # status="discarded", zeroed stats
undo_edit(
    discarded
)  # status="noop" (absent valid 8-hex ID; wrong-workspace IDs raise EDIT_EXPIRED)
apply_edit(discarded)  # TransactionError(EDIT_EXPIRED)

e22 = prepare_edit(
    {
        "op": "update",
        "target": "guide.md/# Guide/## Setup",
        "scope": "body",
        "old": "alpha",
        "new": "beta",
    },
    diff="trimmed",
).edit_id
prepare_edit(
    edit_id=e22, diff="full", files=["guide.md"]
)  # Re-preview pending ID (CLI adds --max-lines and -F patch)
apply_edit(
    e22
)  # Compact ApplyResponse: {edit_id, status: "applied", stats, replacements, warnings}
apply_edit(e22)  # Committed retry: status="verified", zeroed stats, no writes
prepare_edit(
    edit_id=e22, diff="trimmed"
)  # Undo preview (mode="undo_preview", reversed diff)
workspace(
    path="~/other-repo"
)  # Switch default root (or omit and pass per-call workspace="~/other-repo")
undo_edit(e22)  # Wrong-workspace ID -> TransactionError(EDIT_EXPIRED)
workspace(reset=True)
undo_edit(e22)  # status="undone"
```

Retrying a committed `apply_edit` returns `status="verified"` with zeroed counts without rewriting files. `prepare_edit(edit_id=..., diff=..., files=...)` (CLI adds `--max-lines`) never resets `updated_at` or touches disk. Calling `undo_edit` on a pending ID discards it immediately (`status="discarded"`, zero disk writes); repeating it on an absent valid 8-hex ID returns `status="noop"`, while `apply_edit` raises `EDIT_EXPIRED`. See [Orchestration, stores, and preview](./architecture-contracts.md#orchestration-stores-and-preview) for malformed-ID, wrong-workspace `EDIT_EXPIRED`, and immediate row/blob deletion rules.

### S23. Insert sections and update a document preamble

Insert `### Tips` before `### Steps`, append `## Appendix` at EOF (inferring `# Guide` as parent), and update the document preamble via `scope="body"` on the document path.

```py
e23a = prepare_edit(
    {
        "op": "insert",
        "destination": "guide.md/# Guide/## Setup",
        "before": "### Steps",
        "content": "### Tips\n\nUse a fresh virtual environment.\n",
    },
    diff="full",
).edit_id
apply_edit(e23a)

# Whole-fragment update on a leaf section (omit `old` on body/all/heading; `heading` passes full ATX/Setext heading line; ATX emitted on re-level)
e23d = prepare_edit(
    {
        "op": "update",
        "target": "guide.md/# Guide/## Setup/### Tips",
        "scope": "heading",
        "new": "#### Tips",  # Relevels within H1--H6 preserving hierarchy (ATX on re-level)
    },
    diff="full",
).edit_id
apply_edit(e23d)
undo_edit(e23d)

e23b = prepare_edit(
    {
        "op": "insert",
        "destination": "guide.md",
        "content": "## Appendix\n\nExtra references.\n",
    },
    diff="full",
).edit_id  # Appends at EOF; infers # Guide as parent
apply_edit(e23b)

e23c = prepare_edit(
    {
        "op": "update",
        "target": "guide.md",
        "scope": "body",
        "old": "draft handbook",
        "new": "operations handbook",
    },
    diff="full",
).edit_id  # Document + scope="body" targets Fragment.PREAMBLE only
apply_edit(e23c)

undo_edit(e23a)
undo_edit(e23b)
undo_edit(e23c)
```

Transactions `e23a`, `e23b`, and `e23c` undo independently in any order without interfering with one another or disturbing frontmatter (`e23d` modifies the `### Tips` leaf introduced by `e23a`, so it runs and undoes while `e23a` is applied). Passing `content` with a vacant `.md` destination (`"destination": "docs/new.md"`) creates a new full document (frontmatter, preamble, and zero or more root headings) defaulting to UTF-8 LF (`\n`).

### S24. Fast metadata-only rename and case-only file rename

Rename a standalone file with `repair_links=False` (zero workspace backlink scan), then perform a case-only rename (`Readme.md` -> `readme.md`).

```py
e24a = prepare_edit(
    {
        "op": "move",
        "source": "drafts/scratch.md",
        "destination": "drafts/notes.md",
        "repair_links": False,
    },
    diff="files",
).edit_id
apply_edit(e24a)

e24b = prepare_edit(
    {
        "op": "move",
        "source": "Readme.md",
        "destination": "readme.md",
        "repair_links": False,
    },
    diff="files",
).edit_id
apply_edit(e24b)
undo_edit(e24b)
```

With `repair_links=False`, pure physical relocations stay metadata-only. `EditWorkspace.is_same_entry` / `validate_relocations` allow `Readme.md` -> `readme.md` even on case-insensitive filesystems while rejecting other same-inode or case-folded aliases and collisions.

### S25. Create, update, and remove YAML frontmatter

Use `insert` (with `content`), `update`, and `remove` on `guide.md/@frontmatter.yaml` to create metadata, update one key inside the interior while preserving comments and key order, and remove the frontmatter block cleanly.

```py
e25a = prepare_edit(
    {
        "op": "insert",
        "destination": "guide.md/@frontmatter.yaml",
        "content": "# Owned by docs team\ntitle: Guide\nstatus: draft\n",
    },
    diff="full",
).edit_id
apply_edit(e25a)

e25b = prepare_edit(
    {
        "op": "update",
        "target": "guide.md/@frontmatter.yaml",
        "scope": "all",
        "old": "status: draft",
        "new": "status: published",
    },
    diff="full",
).edit_id
apply_edit(e25b)

e25c = prepare_edit(
    {
        "op": "remove",
        "target": "guide.md/@frontmatter.yaml",
    },
    diff="full",
).edit_id
apply_edit(e25c)
undo_edit(e25c)  # Restores exact Frontmatter block including delimiters and comments
```

Inserting frontmatter requires both YAML and TOML formats to be absent; `Frontmatter.with_interior()` enforces LF before closing delimiters and rejects premature closure. Frontmatter is excluded from link discovery and `FILE_LINK` repair.

### S26. Workspace-wide replacement (CLI pipeline) and explicit link rewrite (MCP)

Rename a prose term across all Markdown documents under `docs/` using CLI `mdrefit query` piped into `mdrefit prepare update --from-json -` with `--scope prose` (leaving code, headings, and link URLs untouched; in MCP, call `query(...)` first and pass explicit `target=[...]`), and separately rewrite a specific local link destination in MCP (explicit `FILE_LINK` takes workspace-root `VfsPath`s for `old`/`new`, has no `repair_links` flag, and always rewrites matched destinations).

```sh
e26a=$(mdrefit query docs --heading-depth 0 -s 'select(.kind == "document")' \
  | mdrefit prepare update --from-json - --scope prose --old OldTool --new mdrefit --diff trimmed -F json \
  | jq -r '.edit_id')
mdrefit apply "$e26a"
mdrefit undo "$e26a"
```

```py
e26b = prepare_edit(
    {
        "op": "update",
        "target": "docs/index.md/# Index/## Links",
        "scope": "file_link",
        "old": "docs/legacy.md",
        "new": "docs/current.md",
    },
    diff="full",
).edit_id  # Workspace-root VfsPaths; explicit FILE_LINK always runs (repair_links is only valid for scope="heading")
apply_edit(e26b)
undo_edit(e26b)
```

Multi-target `update` is limited to `DOCUMENT` + `PROSE`/`ALL`, skips individual 0-match documents and prunes untouched files from `PendingTransaction.operations` / `target_counts` at `prepare` (raising `ConflictError(Reason.MISSING)` only if total matches across all targets is `0`), rejects all writes on any single-file conflict, and lists each touched file with `+A -R` counts in `files` mode.

### S27. Contextually disambiguate a match (CLI) and edit across a section boundary (MCP)

Replace only the first occurrence in `foo bar` using CLI-only `--after-context " bar"` (in MCP, use `update` or the agent's built-in file-edit tool), and separately clean up text spanning one section body into the next in MCP while keeping `## Setup` unchanged (`scope="all"`).

```sh
e27a=$(mdrefit prepare update "guide.md/# Guide/## Setup" \
  --scope body --old foo --new bar --after-context " bar" --diff full -F json \
  | jq -r '.edit_id')
mdrefit apply "$e27a"
mdrefit undo "$e27a"  # Restores only the contextual occurrence, leaving other "bar" tokens alone
```

```py
e27b = prepare_edit(
    {
        "op": "update",
        "target": "guide.md",
        "scope": "all",
        "old": "Legacy note.\n\n## Setup\n\nOld start.",
        "new": "Updated note.\n\n## Setup\n\nNew start.",
    },
    diff="full",
).edit_id
apply_edit(e27b)
undo_edit(e27b)
```

Cross-section whole-document `ALL` replacements match once against original text, apply disjoint spans together, and reparse to confirm heading keys, `Frontmatter`, and `in_list` stay intact.

### S28. Undo extraction consistently with forward removal

Extract `## Installation` into a new `tutorials/setup.md`, then inspect undo behavior under three post-commit changes:

```py
e28 = prepare_edit(
    {
        "op": "move",
        "source": "guide.md/# Guide/## Installation",
        "destination": "tutorials/setup.md",
        "repair_links": True,
    },
    diff="full",
).edit_id
apply_edit(e28)
# Case A: index.md adds/has a file-level link [Setup](tutorials/setup.md),
#         and tutorials/setup.md has no independent user content ->
#         undo_edit(e28) restores Installation to guide.md, deletes tutorials/setup.md,
#         and emits a dangling-link warning (matching forward remove uniformly).
# Case B: index.md adds a late #fragment link [Setup](tutorials/setup.md#installation)
#         targeting the moving section -> undo_edit(e28) rejects with UNDO_FILE_CHANGED
#         under repair_links=True (strict reviewed-only repair rule).
# Case C: another edit added "## Extra Notes" to tutorials/setup.md ->
#         undo_edit(e28) restores Installation to guide.md while keeping tutorials/setup.md
#         and "## Extra Notes" intact.
undo_edit(e28)
```

Consistent with forward `remove`, undo never hard-blocks deleting an empty created receiver because of file-level inbound links (emitting a clear dangling-link warning instead), rejects late `#fragment` links targeting the moving section under `repair_links=True` (`UNDO_FILE_CHANGED`), and always preserves receivers that gained independent content.

### S29. Refuse silent target switch and unclosed code fences

First, `guide.md` contains two identical sibling `## Notes` headings while `index.md` links to `[Notes](guide.md#notes)`. Deleting `Notes[1]` would cause `Notes[2]`'s slug to shift from `#notes-1` to `#notes`, silently redirecting `index.md`'s link to `Notes[2]`; `remove` has no `repair_links` flag and rejects before writing with `ConflictError(Reason.AMBIGUOUS)`. Second, inserting a section after an unclosed top-level code fence fails with `ConflictError(Reason.CONSTRAINT)` naming the unclosed fence line rather than auto-closing it.

```py
# 1. Silent target-switch refusal (remove has no repair_links flag)
prepare_edit(
    {
        "op": "remove",
        "target": "guide.md/# Guide/## Notes[1]",
    },
    diff="full",
)  # Rejected: ConflictError(Reason.AMBIGUOUS)

# 2. Unclosed top-level code fence refusal on insert
prepare_edit(
    {
        "op": "insert",
        "destination": "notes.md/# Notes",
        "content": "## Summary\n\nDone.\n",
    },
    diff="full",
)  # Rejected: ConflictError(Reason.CONSTRAINT) naming the unclosed fence line
```

### S30. Uniform and grouped removal across any VFS node kind

Remove a Markdown document, an opaque file, or a directory with dangling-link warnings and undo restoration, and remove multiple queried sections in one grouped transaction.

```py
# 1. Remove an obsolete Markdown document (restores exact bytes and format on undo)
e30a = prepare_edit(
    {
        "op": "remove",
        "target": "docs/obsolete.md",
    },
    diff="files",
).edit_id
apply_edit(e30a)
undo_edit(e30a)

# 2. Remove a directory (enforces 5 MiB per-file and 20 MiB per-transaction caps; warns on dangling links)
e30b = prepare_edit(
    {
        "op": "remove",
        "target": "docs/legacy",
    },
    diff="files",
).edit_id
apply_edit(e30b)
undo_edit(e30b)

# 3. Grouped removal of all "## Deprecated" sections via CLI pipeline
#    (in MCP, call query(...) first and pass explicit target=[...])
```

```sh
e30c=$(mdrefit query docs -s 'select(.kind == "section" and .title == "Deprecated")' \
  | mdrefit prepare remove --from-json - --diff trimmed -F json \
  | jq -r '.edit_id')
mdrefit apply "$e30c"
mdrefit undo "$e30c"
```

Key removal rules:

- **Uniform across VFS kinds:** `Remove` applies to every `VfsEntryKind` (`SECTION`, `FRONTMATTER`, `DOCUMENT`, `FILE`, `DIRECTORY`). Deleting a Markdown file or directory warns on newly dangling inbound links (`remove` has no `repair_links` flag) and captures exact bytes and directory inventory for `PhysicalChange(action=PhysicalAction.RESTORE)` on undo.
- **Payload caps:** Deletions respect the `5 MiB` per-file and unified `20 MiB` per-transaction payload caps, failing with `StorageError(FILE_TOO_LARGE)` at preview (or at `apply` on live growth, leaving the pending transaction intact). See [Physical storage and guarded publication](./architecture-contracts.md#physical-storage-and-guarded-publication) for what the unified cap covers.
- **Directory scan order:** `Remove(directory)` scans with `include_ignored=True, on_skipped=None` _before_ `.gitignore` refusal, byte capture, and size caps.
  - Symlinks and junctions (even `.gitignore`d ones) are refused unconditionally with `StorageError(SYMLINK_UNSUPPORTED)` (CLI exit `1`; never bypassed by CLI `--include-ignored`).
  - `.gitignore`d entries refuse at preview (`ConflictError(CONSTRAINT)`, naming them) unless CLI `--include-ignored GLOB` matches the ignored directory or all entries inside it.
- **Grouped `Remove`:** Rejects duplicates and ancestor/descendant overlaps and applies or undoes all targets together. Explicit `target=[...]` lists (and CLI `--from-json` / `--from-lines`, which materialize into explicit `target=[...]`) allow mixed-kind grouped `Remove`.
