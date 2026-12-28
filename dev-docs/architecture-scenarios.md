# Architecture scenarios

Use the [scenario index](#scenario-index) to find a worked example. S01--S19 trace the [engine](./architecture.md) through a change or refusal. S20--S30 show CLI and MCP workflows and their expected results.

## Conventions

Each scenario starts in its own workspace and uses the [CLI and MCP design](./cli-mcp-design.md). The [current CLI reference](./cli-reference.md) describes the shipped commands.

- **Read the examples.** Python snippets use MCP pseudocode. `.edit_id` stands for the full ID in the returned edit page. See the [tool signatures](./cli-mcp-design.md#tool-signatures-and-response-types) for wire types.
- **Select targets.** Query first. Pass a nonempty `paths` array of strings for each `move`, `copy`, `remove` or `update`, even for one path. Expand each list in order into single-path steps with the same options, including the shared `destination` and optional `before` for transfers. Each step reads the previous result. A failure rejects the entire edit. Unique headings omit `[1]`. Duplicate siblings use `[1]`, `[2]` and so on. The CLI also accepts [JSON and line input](./cli-mcp-design.md#composable-json-pipelines-and-cli-workflows).
- **Review before applying.** Stop on failure or a [`noop` response](./query-and-preview.md#skipped-steps) without an ID. Otherwise inspect the changes and warnings. For a [complete diff](./query-and-preview.md#preview-and-diff-formats), run `mdrefit query EDIT_ID -F patch` using the returned full ID.
- **Follow a saved edit.** [S22](#s22-retry-undo-and-reapply-after-a-restart) shows retries and reapplication. [S15](#s15-publication-fails-after-a-receiver-write) shows recovery. See the [lifecycle matrix](./architecture-contracts.md#store-lifecycle-edge-case-matrix) for state and error rules.

### Scenario index

Examples use MCP unless marked CLI or both. Each row links to the scenario and the rule it illustrates.

| [Successful workflows](#successful-workflows) | What to check |
| - | - |
| [S01. Move one section](#s01-move-one-section-to-another-document) | Write the receiver first. Remove empty created directories on undo. |
| [S02. Split mutually linked sections](#s02-split-mutually-linked-sections) | Repair mutual links across two ordered moves. |
| [S03. Merge sections with duplicate titles](#s03-merge-sections-with-duplicate-titles) (both) | Check slug suffixes, document appends, metadata precedence and H6 limits. |
| [S04. Reorder siblings](#s04-reorder-siblings-within-a-file) | Resolve `before` prior to detaching the section. |
| [S05. Copy a reusable section](#s05-copy-a-reusable-section) (both) | Compare a two-path copy with a copy followed by an update. |
| [S06. Remove and restore a section](#s06-remove-an-obsolete-section-and-restore-it) | Warn about dangling links and verify the restoration gap. |
| [S07. Rename a heading](#s07-rename-a-heading-and-repair-inbound-links) | Repair incoming links and preserve independent body edits. |
| [S08. Relocate a directory](#s08-relocate-a-directory-with-assets-and-reject-unreviewed-late-links) | Include assets and reject new links needing repair. |
| [S09. Move several linked files](#s09-move-several-linked-files-together) | Check shared links and a failure on the second path. |
| [S10. Replace direct body text](#s10-replace-matching-text-inside-a-direct-body) | Check each match and its neighbors on undo. |
| [S11. Undo independent edits](#s11-independently-preview-and-undo-changes-in-one-paragraph) | Undo either replacement in one paragraph. |
| [S12. Apply a V4A patch](#s12-apply-a-two-hunk-v4a-patch) (MCP) | Apply or undo two ordered hunks together. |

| [Refusal and recovery](#refusal-and-recovery-workflows) | Why the edit stops |
| - | - |
| [S13. Stale patch](#s13-apply-fails-before-publication) (both) | A hunk changed after review. |
| [S14. Undo a split](#s14-undo-fails-before-publication) | Someone edited the extracted subtree. |
| [S15. Failure after a receiver write](#s15-publication-fails-after-a-receiver-write) | Check restoration and report an uncertain outcome. |

| [Grouped undo and selection checks](#grouped-undo-and-selection-checks) | What to check |
| - | - |
| [S16. Restore adjacent sections](#s16-restore-adjacent-sections-in-source-order) | Reverse the steps and preserve the original order. |
| [S17. Undo a folder merge](#s17-undo-a-folder-merge-into-an-empty-file) | Restore both source files and leave the existing receiver empty. |
| [S18. Refuse an unsafe reversal](#s18-reject-undo-after-a-merged-section-gains-content) | Protect a new child inside a merged section. |
| [S19. Detect a new ambiguity](#s19-reject-a-newly-ambiguous-unindexed-vfspath) | A once-unique heading now has a duplicate. |

| [Queries, edits and safeguards](#query-everyday-and-safeguard-workflows) | What to check |
| - | - |
| [S20. Inspect a workspace](#s20-query-workspace-structure-aggregate-read-slices-and-check-links) (both) | Compare queries, views, skipped paths and aggregation. |
| [S21. Move selected sections](#s21-move-queried-sections-into-a-new-file) (CLI) | Keep the selected H2s or add an explicit title in the same edit. |
| [S22. Retry and reapply](#s22-retry-undo-and-reapply-after-a-restart) (both) | Check references, drift, restarts and cleanup. |
| [S23. Insert sections and edit a preamble](#s23-insert-sections-and-update-a-document-preamble) | Choose a sibling or append at the end. |
| [S24. Rename a file](#s24-fast-metadata-only-rename-and-case-only-file-rename) | Skip repairs or change only letter case. |
| [S25. Edit frontmatter](#s25-create-update-and-remove-yaml-frontmatter) | Preserve YAML delimiters and the document body. |
| [S26. Replace text and links](#s26-workspace-wide-replacement-cli-pipeline-and-explicit-link-rewrite-mcp) (both) | Reject an unmatched path and retarget explicit links. |
| [S27. Narrow a match](#s27-contextually-disambiguate-a-match-cli-and-edit-across-a-section-boundary-mcp) (both) | Use context or replace text spanning headings. |
| [S28. Undo an extraction](#s28-undo-extraction-consistently-with-forward-removal) | Distinguish a file-level warning from an unreviewed fragment repair. |
| [S29. Refuse unsafe Markdown](#s29-refuse-silent-target-switch-and-unclosed-code-fences) | Prevent silent target changes and content hidden by a fence. |
| [S30. Remove several entries](#s30-remove-vfs-entries-in-order) (both) | Check mixed targets, ignore rules, symlinks and size limits. |

## Successful workflows

Preparation and bare edit IDs default to `files`. Paths default to `outline`. [S01](#reviewing-the-move-before-publication) shows how to inspect the same edit from both directions.

### S01. Move one section to another document

`guide.md` has `# Guide` above `## Installation` with a child `### Linux`. The workspace README links to `guide.md#linux`. Moving Installation into a new `tutorials/setup.md` carries Linux, rebases its relative image links, and updates the README reference to follow Linux.

```py
installation_move = [
    {
        "op": "move",
        "paths": ["guide.md/# Guide/## Installation"],
        "destination": "tutorials/setup.md",
        "repair_links": True,
    }
]
review = prepare_edit(operations=installation_move)
e1 = review.edit_id
```

#### Reviewing the move before publication

Suppose the extraction removes 18 lines, adds 18 and repairs one README line. `query(root=e1, view="files")` returns the same records as preparation while the workspace is unchanged. The query page carries `edit_id`, `mode` and `warnings` alongside `items`, `truncated`, `next_skip` and `meta`. Preparation also returns `stats`, `diff_stats` and `replacements`. The CLI renders the three files as follows.

```text
guide.md (+0 -18)
README.md (+1 -1, derived)
tutorials/setup.md (+18 -0, new)
```

`query(root=e1, view="stats")` counts affected files by action. Preparation reports `+19 -19` for the whole edit. Use `query(root=f"{e1}/README.md", view="ops")` to isolate the repair.

```text
README.md (+1 -1, derived)
  - repair links (1)
```

`query(root=f"{e1}/README.md", view="trimmed")` shows the changed destination. Suppose the README consists of this single line.

```diff
--- README.md
+++ README.md
@@ -1 +1 @@
-See [Linux](guide.md#linux).
+See [Linux](tutorials/setup.md#linux).
```

For a long change, `trimmed` keeps both ends and marks omissions. The CLI defaults to 40 lines and 40,000 characters for this view. Try `--max-lines 10` to shorten it (valid range `1..500`). Use `diff` to inspect every rebased image link. With the full ID in `e1`, export the complete forward patch and the resulting receiver outside the workspace. Assume a UTF-8 LF receiver and an existing empty export directory beside the workspace.

```sh
mdrefit query "$e1" -F patch > ../export/move.patch
mdrefit query "$e1/tutorials/setup.md" --view raw -F plain > ../export/setup.expected
```

Apply the patch in a disposable copy of the same base. The receiver must match the raw result and the README must point to it. In the original workspace, publish the reviewed move and compare the two directions.

```py
apply_edit(e1)
query(root=f"{e1}/README.md", view="diff")  # undo_preview, back to guide.md
query(root=f"{e1}/README.md", view="raw")  # preview, still points to tutorials/setup.md
undo_edit(e1)
```

Before undo, exporting the same ID with `-F patch` gives the inverse. Applying that patch to the forward result must restore the prior text. An unrepresentable change fails export before writing patch bytes.

The new file starts with `## Installation` and keeps `### Linux` and the donor's line endings. Its first section path is `tutorials/setup.md/## Installation`. To make Installation the page title instead, add an explicit step to the original request.

```sh
mdrefit prepare move "guide.md/# Guide/## Installation" --to tutorials/setup.md + \
  update "tutorials/setup.md/## Installation" --scope heading --new "# Installation" --view diff
```

`Move` transfers the original subtree inside `VfsDraft`. `ReferenceIndex` computes repairs from final virtual addresses. The engine builds a `BatchSpec` and `FileSystem.compile` produces a `FileBatch` that writes the receiver before the donor. Undo restores the subtree in its proven gap and removes the newly created file and directory if empty.

Extracting into an existing directory (`"destination": "tutorials"`) derives `tutorials/installation.md` from the original slug, including any duplicate suffix. An explicit vacant filename (`"destination": "new/tutorials/setup.md"`) creates missing parent directories after checking vacancy. A missing path without a `.md` suffix is invalid.

The diagram below follows the complete edit lifecycle. For shorter traces, see [directory relocation in S08](#s08-relocate-a-directory-with-assets-and-reject-unreviewed-late-links) and [publication failure in S15](#s15-publication-fails-after-a-receiver-write). The [table in S11](#s11-independently-preview-and-undo-changes-in-one-paragraph) shows how a paragraph changes as you apply and undo independent edits.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S01 section extraction lifecycle
    accDescr: Prepare one move, inspect its staged result by ID, then apply and undo under the workspace lock.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant Store as TransactionStore
    participant T as Transaction
    participant V as VfsDraft
    participant S as FileSystem
    C->>M: Preview move
    M->>M: Validate nonempty operations array
    M->>B: prepare(steps)
    B->>B: Acquire WorkspaceLock
    B->>T: plan(session, steps)
    T->>V: Stage Move in VfsDraft
    V->>S: Lazy virtual reads (donor, destination, referrers)
    S-->>V: Entries and normalized text
    V->>V: Transfer subtree & propose LinkRepairs
    T->>S: compile(spec)
    S-->>T: FileBatch
    T-->>B: PendingTransaction and CommitCandidate
    B->>B: Render files from the staged result
    B->>Store: register(pending, diff_stats)
    Store-->>B: e1 and any collection warnings
    B->>B: Release WorkspaceLock
    B-->>M: EditResult(e1)
    M-->>C: Files page with full ID
    C->>M: query(root=e1, view=raw)
    M->>B: query(e1, raw)
    B->>B: Acquire WorkspaceLock
    B->>B: Resolve reference once
    B->>Store: require(e1)
    B->>T: Revalidate pending steps
    B->>B: Read staged content over live files
    B->>B: Release WorkspaceLock
    B-->>M: EditResult(e1)
    M-->>C: Forward content page
    C->>M: Apply e1
    M->>B: apply(e1)
    B->>B: Acquire WorkspaceLock
    B->>B: Resolve reference once
    B->>Store: require(e1)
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
    B->>B: Resolve reference once
    B->>Store: begin_undo(e1)
    Store-->>B: COMMITTED
    B->>Store: get_if_present(e1)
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
    B->>Store: Complete undo with retained forward review (undone, busy=0)
    B->>B: Release WorkspaceLock
    B-->>M: ApplyResult(e1, status="undone")
    M-->>C: Success
```

### S02. Split mutually linked sections

`docs/operations.md` contains `## Move a guide` and `## Split a checklist`, each linking to the other with a same-document fragment. Use one move per destination in the same edit, leaving the introduction in the donor. Relative asset links inside either moved section rebase with an additional `../`.

```py
e2 = prepare_edit(
    [
        {
            "op": "move",
            "repair_links": True,
            "paths": ["docs/operations.md/# Operations/## Move a guide"],
            "destination": "docs/tutorials/move.md",
        },
        {
            "op": "move",
            "repair_links": True,
            "paths": ["docs/operations.md/# Operations/## Split a checklist"],
            "destination": "docs/tutorials/split.md",
        },
    ],
    view="diff",
).edit_id
apply_edit(e2)
undo_edit(e2)
```

The second move resolves its path in the draft left by the first. Check that the final links point to `split.md#split-a-checklist` and `move.md#move-a-guide`. If a moved paragraph uses `[setup][install]` and the definition `[install]: setup.md` stays behind, the preview warns that moving sections may separate reference definitions from their uses. Check the definition in the receiving document.

`FileSystem.compile` orders writes to both receivers and external referrers before changes to `docs/operations.md`. Undo reverses the second move first and checks both receivers and all committed link effects before publishing. An independent introduction added to the donor survives both apply and undo.

**Order matters.** Move a section first and its old child path disappears. Selecting that old path next fails with `MISSING` and discards both steps. Move the child first to extract it separately.

### S03. Merge sections with duplicate titles

Two documents, `intro.md` and `advanced.md`, each contain `## Examples`. Merge both sections after existing content in `handbook.md` in that order while a third file links to each original `## Examples`.

```py
e3 = prepare_edit(
    [
        {
            "op": "move",
            "repair_links": True,
            "paths": [
                "intro.md/# Intro/## Examples",
                "advanced.md/# Advanced/## Examples",
            ],
            "destination": "handbook.md",
        }
    ],
    view="diff",
).edit_id
apply_edit(e3)
```

Assuming `handbook.md` has no prior `Examples` heading, final anchors become `handbook.md#examples` and `handbook.md#examples-1` in destination order. Reference repair resolves each link to its exact original section object and checks the next source against the updated draft.

**Document merge.** In a separate workspace, `b.md` already contains "Read this first." and `a.md` contains "Install the package." Both start with YAML. Use the existing file as the receiver.

```sh
mdrefit prepare move a.md --to b.md
```

With the full returned ID in `merge`, inspect the combined document and its metadata.

```sh
mdrefit query "$merge/b.md" --view raw -F plain
mdrefit query "$merge/b.md" --view frontmatter
mdrefit query "$merge" --view trimmed
```

| YAML key | `b.md` before | `a.md` | `b.md` after |
| - | - | - | - |
| `owner` | `docs` | absent | `docs` |
| `status` | `draft` | `published` | `published` |
| `tags` | `[book]` | `[linux]` | `[linux]` |
| `build` | `{os: mac, arch: arm}` | `{os: linux}` | `{os: linux}` |
| `version` | absent | `2` | `2` |

The review identifies the overwritten keys `status`, `tags` and `build`. Applying with `mdrefit apply "$merge"` removes `a.md`. The resulting `b.md` has one frontmatter block followed by its original body and then the incoming body.

```md
---
owner: docs
status: published
tags: [linux]
build: { os: linux }
version: 2
---

Read this first.

Install the package.
```

Have another writer change `owner` to `operations`, then run `mdrefit undo "$merge"`. Undo restores the previous values of the three overwritten keys, removes `version`, keeps `owner: operations` and restores `a.md` verbatim. In a separate run, change the merged `status` before undo. The reversal fails with `UNDO_FILE_CHANGED` and leaves both paths as found.

**Path variants.** With `b.md` vacant, the same command renames `a.md` and preserves its metadata. With `b.md` present, `mdrefit prepare copy a.md --to b.md` merges the same content and retains `a.md` on apply. A paragraph stays a paragraph even in an empty file. If `a.md` starts with `### Linux`, the heading stays H3 whether `b.md` is new, empty or populated. After `## Installation` it naturally becomes a child. Inspect the result with `mdrefit query "$merge/b.md" --view outline`.

Direct transfers between matching frontmatter blocks use the same shallow merge. A document without metadata adopts the incoming block. Mixing YAML and TOML fails before publication. To move only the Markdown, remove the donor block first in the same edit.

```sh
mdrefit prepare remove guide.md/@frontmatter.yaml + move guide.md --to manual.md --view trimmed
```

For this variant, `manual.md` exists and `guide.md` has YAML. One undo restores both original documents, including the removed block. Substituting `copy` would also strip the original's metadata. Copy a section to leave the original intact and omit document metadata.

#### Folder variant of S03

Move `docs/notes` into `docs/installation.md/## Installation/### Notes`. The folder contains `01-install.md` and `02-debug.md`, each with an H1 and an H2. Both roots must be children of `### Notes`, so each subtree shifts three levels. The folder, ignored files, assets and subdirectories stay in place. Compare [S17](#s17-undo-a-folder-merge-into-an-empty-file), where the destination is a file.

```text
### Notes
#### Install
##### Requirements
#### Debug
##### Logs
```

If both donors set `status`, `02-debug.md` wins because it arrives last. Moves or merges that would push any heading beyond CommonMark H6 are rejected before writing with `ConflictError(Reason.CONSTRAINT)` naming the offending heading. If another eligible direct Markdown file appears in `docs/notes/` before apply, `apply` rejects (`FILE_CHANGED`). Before undo, all original donor paths must be vacant before reversing any transfer.

### S04. Reorder siblings within a file

`guide.md` starts with `# Guide`, then `## Setup`, then `### Steps` followed by `### Prerequisites`. Move `### Prerequisites` before `### Steps`.

```py
query(root="guide.md")
steps = [
    {
        "op": "move",
        "paths": ["guide.md/# Guide/## Setup/### Prerequisites"],
        "destination": "guide.md/# Guide/## Setup",
        "before": "### Steps",
        "repair_links": True,
    }
]
first = prepare_edit(steps, view="diff")
apply_edit(first.edit_id)
repeat = prepare_edit(steps, view="diff")
```

`VfsDraft` resolves source and sibling anchor before detaching anything, reorders the same section object in its parent child list, preserves descendants, and checks final slug bindings. With no anchor changes, the batch contains one file change.

**Repeat the move.** After apply the section already sits immediately before `### Steps`. The second response has `repeat.status == "noop"` and `repeat.warnings == ["guide.md/# Guide/## Setup/### Prerequisites (noop)"]`. It has no `edit_id`. Moving `## Setup` under its own descendant still fails the cycle check.

**Skipped levels.** In a separate example, move `## Install` with child `#### Linux` under `## Setup` before `### Steps`. The result is `### Install` with `##### Linux`. Both shift by one. If the original child were H6, the move would fail before registration. If `#### Install` already fits as the first child before `### Steps`, keep it at H4.

**File-level siblings.** Suppose `book.md` has `# Start` and `# End`. Moving `## Notes` to `book.md` with `--before "# End"` makes it `# Notes` so it sits between those two siblings. Omit `--before` and `## Notes` keeps its level, appearing at the end under `# End`.

### S05. Copy a reusable section

Copy `## Troubleshooting` from `guide.md` to the end of `support/faq.md`, retaining descendants. Repeating `copy` clones normally (uniform with `insert`).

```py
e5 = prepare_edit(
    [
        {
            "op": "copy",
            "paths": ["guide.md/# Guide/## Troubleshooting"],
            "destination": "support/faq.md",
            "repair_links": True,
        }
    ],
    view="diff",
).edit_id
apply_edit(e5)
apply_edit(e5)  # Committed retry: verify_applied without rewriting files
undo_edit(e5)

# A two-path copy to a new file keeps both H2s.
e5b = prepare_edit(
    [
        {
            "op": "copy",
            "paths": [
                "guide.md/# Guide/## Setup",
                "guide.md/# Guide/## Troubleshooting",
            ],
            "destination": "support/quickstart.md",
        }
    ],
).edit_id
```

`Insert(content=source_path, ...)` clones the subtree; original inbound links stay on the source while relative links inside the copy rebase to `support/faq.md`. A committed retry calls `CommittedTransaction.verify_applied(session)` without publishing. Undo removes only the owned clone.

**Follow the copy with an update.** Start again with `## Troubleshooting` absent under `# FAQ` in `support/faq.md` and `OldTool` in the source section's direct body. The second step can address the new copy. Both steps share one review and one undo.

```py
steps = [
    {
        "op": "copy",
        "paths": ["guide.md/# Guide/## Troubleshooting"],
        "destination": "support/faq.md",
    },
    {
        "op": "update",
        "paths": ["support/faq.md/# FAQ/## Troubleshooting"],
        "scope": "body",
        "old": "OldTool",
        "new": "NewTool",
    },
]
review = prepare_edit(operations=steps, view="trimmed")
query(root=f"{review.edit_id}/support/faq.md/# FAQ/## Troubleshooting", view="raw")
apply_edit(review.edit_id)
undo_edit(review.edit_id)
```

The staged copy says `NewTool`. The original still says `OldTool`. The CLI accepts the same array through `mdrefit prepare --from-json - --view trimmed` or the equivalent command below.

```sh
mdrefit prepare copy "guide.md/# Guide/## Troubleshooting" --to support/faq.md + \
  update "support/faq.md/# FAQ/## Troubleshooting" --scope body --old OldTool --new NewTool --view trimmed
```

Only a standalone `+` separates steps. `C++`, `a+b.md` and `--new=+` stay intact. Empty steps fail parsing. In `e5b`, the first copy creates the file and the second appends to it. Here the update binds after the copy. Reversing the steps fails because the target does not exist yet.

**Fail late.** Change the second step's `old` to an absent phrase. The copy stages successfully, then the update fails. The draft is discarded. History and both files stay as they were. To revise a successful request, edit the array and prepare again. The earlier ID retains its original steps.

**Fail during replay.** In a separate run, prepare the successful copy and update. Change `OldTool` in the source before applying. Revalidation fails with `FILE_CHANGED` and leaves the FAQ alone. After a successful apply instead, change the copied sentence and attempt undo. The owned copy has changed, so `UNDO_FILE_CHANGED` preserves it and the source.

### S06. Remove an obsolete section and restore it

`guide.md` contains `## Quickstart`, `## Legacy`, and `## Reference`. The README links to `guide.md#legacy`, with no other `Legacy` heading in the file.

```py
e6 = prepare_edit(
    [
        {
            "op": "remove",
            "paths": ["guide.md/# Guide/## Legacy"],
        }
    ],
    view="diff",
).edit_id
apply_edit(e6)
undo_edit(e6)
```

`Remove` detaches `## Legacy` and its descendants. `ReferenceIndex.evaluate` warns about the dangling README link while preserving its spelling (`remove` has no `repair_links` flag) and rejects any silent redirection to a duplicate sibling. Undo restores the subtree in the proven gap between `## Quickstart` and `## Reference`.

Inserting a section uses the same placement model: `{"op": "insert", "destination": "guide.md/# Guide", "before": "## Reference", "content": "## FAQ\n\nCommon questions.\n"}`.

### S07. Rename a heading and repair inbound links

Change `## Installation` to `## Setup` inside `guide.md` while README links to `guide.md#installation`. An independent paragraph is added inside `## Installation` after preview.

```py
e7 = prepare_edit(
    [
        {
            "op": "update",
            "paths": ["guide.md/# Guide/## Installation"],
            "scope": "heading",
            "old": "Installation",
            "new": "Setup",
            "repair_links": True,
        }
    ],
    view="diff",
).edit_id
apply_edit(e7)
undo_edit(e7)
```

`Update(scope=HEADING)` owns only the title and its derived link repair. Revalidation preserves the independent body paragraph while verifying the title and reviewed link bindings. Undo restores `Installation` and the old anchor while preserving the paragraph. A newly introduced unreviewed link repair invalidates this structural edit (`FILE_CHANGED`).

### S08. Relocate a directory with assets and reject unreviewed late links

**Discovery after a move.** Suppose `.gitignore` excludes `hidden/` and `hidden/r.md` links to `../guide.md#install`. Move the directory to `visible`, then rename the heading in the same edit.

```sh
mdrefit prepare move hidden --to visible + update "guide.md/# Install" --scope heading --old Install --new Setup
mdrefit query -1 --view broken-links
```

The second step repairs the visible link to `#setup`. Undo restores the original path and fragment. In the opposite direction the second step skips the newly ignored file unless explicitly included.

**Folder merge after a move.** Move `old/docs` to ignored `hidden`, then copy `hidden` into an existing `manual.md`. The named folder opts in at `hidden`. If its own `.gitignore` excludes `private.md`, only eligible siblings are appended. Moving the donors instead of copying them leaves `hidden/private.md` intact.

**Intermediate names.** Move `docs/a.md` to `docs/temp/a.md`, then to `docs/b.md`. A subsequent generated listing and the saved preview both omit `docs/temp` unless another entry or an existing directory keeps it present.

**Directory inventory.** Move `docs/tutorials` to `learning`. The subtree contains Markdown files, an opaque image and an empty directory. The following rules also apply to a rename within the same parent, such as `docs/tutorials` to `docs/guides`.

- Updates workspace backlinks targeting the directory itself, nested documents/`#fragment` anchors, and opaque assets.
- Rebases outbound relative links inside selected Markdown files. Include ignored sources when changing depth if their relative links should follow the move.
- Targeting an existing directory (such as `"archive"`) relocates under `"archive/tutorials"`.

In this sequence, another file introduces a new inbound link after preview; after a fresh preview and apply, a third note links to the relocated files before undo.

```py
e8 = prepare_edit(
    [
        {
            "op": "move",
            "paths": ["docs/tutorials"],
            "destination": "learning",
            "repair_links": True,
        }
    ],
    view="diff",
).edit_id
# Late unreviewed inbound link added after preview -> apply_edit(e8) rejects with FILE_CHANGED.
apply_edit(e8)
# Prepare the same array again to review the added link, then add a second link after apply.
e8b = prepare_edit(
    [
        {
            "op": "move",
            "paths": ["docs/tutorials"],
            "destination": "learning",
            "repair_links": True,
        }
    ],
    view="diff",
).edit_id
apply_edit(e8b)
# Add a new link requiring repair on reversal.
query(root=e8b, view="diff")  # UNDO_FILE_CHANGED
undo_edit(e8b)  # UNDO_FILE_CHANGED
```

**Inspect before applying.** In a fresh run, let `docs/tutorials/start.md` contain YAML, `# Start` and a link to `../intro.md`. A README links to `docs/tutorials/start.md`. An untouched note already links to the vacant `learning/start.md`. After preparing `e8`, inspect the result without publishing.

```py
query(root=e8, view="files")
query(root=e8, view="outline")
query(root=f"{e8}/learning/start.md/# Start", view="links")
query(root=f"{e8}/learning/start.md", view="frontmatter")
query(root=f"{e8}/learning/start.md", view="backlinks")
query(root=f"{e8}/docs/intro.md", view="raw")
query(root=e8, view="backlinks")
query(root=e8, view="broken_links")
```

The outline shows the surviving affected documents. The moved page keeps its metadata and now links to `../docs/intro.md`. The explicit root can read the unchanged introduction. Looking up `docs/tutorials/start.md` under the ID fails with `MISSING`. A live query still finds the source there. Both the repaired README and the untouched note point to the new page. Bare-ID backlinks search the workspace for links to surviving affected files. A bare-ID audit scans the whole result, including untouched pages. Check scan coverage for skipped files.

**Undo the inspected move.** The README originally used `[Start](./docs/tutorials/start.md)`. If you change its label to `Begin` after applying the move, undo restores `[Begin](./docs/tutorials/start.md)`. The untouched note keeps `learning/start.md` and becomes unresolved again. Undo also restores the moved page's link to `../intro.md`.

**Late links.** In the first run, the new inbound link makes both `query(root=e8)` and apply fail with `FILE_CHANGED`. After commit, a new link to the relocated page or a new relative link inside it that would need rebasing makes both the diff query and undo fail with `UNDO_FILE_CHANGED`. Moving a repaired link to another section also loses proof of ownership. A forward outline can still succeed when all applied effects verify. Remove the late link or review a separate reverse move. In [S28](#s28-undo-extraction-consistently-with-forward-removal), a file-level reference only needs a warning.

**Inventory.** Capture donor membership once when staging a relocation, before changing the draft. Include ignored entries, opaque assets and empty directories without reading opaque bytes. Revalidate membership on replay and check live identities before publication. Publication refreshes the identities of moved files it rewrites in `PhysicalEvidence`. Undo can then distinguish those writes from later external replacements.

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
    participant S as FileSystem
    C->>M: Preview directory relocation
    M->>B: prepare(steps, view=diff)
    B->>B: Acquire workspace lock
    B->>T: plan(session, steps)
    T->>V: Stage Relocation & propose link repairs
    T->>S: compile(spec) with relocation inventory
    T-->>B: PendingTransaction and CommitCandidate
    B->>B: Build diff, register e8 and release lock
    B-->>M: EditResult(e8)
    M-->>C: Diff page with full ID
    C->>M: query(root=e8, view=backlinks)
    M->>B: query(e8, backlinks)
    B->>B: Acquire lock and resolve e8
    B->>T: Revalidate pending steps
    B->>B: Read backlinks and release lock
    B-->>M: Incoming links over the staged workspace
    M-->>C: Repaired and unchanged referrers
    Note over S: New inbound link arrives before apply
    C->>M: Apply e8
    M->>B: apply(e8)
    B->>B: Acquire lock and resolve e8
    B->>T: pending.revalidate(session)
    T-->>B: ConflictError(Reason.MODIFIED)
    B->>B: Release lock
    B-->>M: TransactionError(FILE_CHANGED)
    Note over C,S: Prepare a fresh edit e8b and apply it via S01
    Note over S: Another inbound link arrives before undo
    C->>M: Undo e8b
    M->>B: undo(e8b)
    B->>B: Acquire lock and resolve e8b
    B->>T: committed.prepare_undo(session)
    T-->>B: ConflictError(Reason.MODIFIED)
    B->>B: Release lock
    B-->>M: TransactionError(UNDO_FILE_CHANGED)
```

### S09. Move several linked files together

Relocate `docs/setup.md` and `docs/usage.md` into existing directory `learning/` in one transaction. They link to each other and both link to `docs/assets/logo.png`.

```py
e9 = prepare_edit(
    [
        {
            "op": "move",
            "paths": ["docs/setup.md", "docs/usage.md"],
            "destination": "learning",
            "repair_links": True,
        }
    ],
    view="diff",
).edit_id
apply_edit(e9)
```

Move `docs/setup.md` first. The second move reads `docs/usage.md` with the first move's repairs already in place. Check that the final files still link to each other and that both image links read `../docs/assets/logo.png`. Repeat with `docs/usage.md` missing. The second move fails and the first stays unpublished.

**Same file.** Run `mdrefit prepare move docs/setup.md --to docs/setup.md` with the source present. Repeat with `copy`. After validation each skips the transfer before document merging, so the body appears once. A missing source fails for either command, even when both addresses have the same spelling.

**Reusing a destination.** Start with `a.md` and `c.md` present and `b.md` vacant. Prepare `move a.md --to b.md + remove b.md + move c.md --to b.md`. The preview shows deletion of `a.md` and a rename from `c.md` to `b.md`. Apply leaves only `b.md` with the contents of `c.md`. Undo restores both originals. The same rule applies to directories, even if they contain children with identical names.

**Archive and replace.** `move d --to archive + insert d/new.md --content "Start here"` leaves the original tree under `archive` and only `new.md` under `d`. The same ordering supports a new file at a moved file's old name. Undo removes the verified replacement before restoring the archive. A foreign child blocks restoration. With `remove d` as the first step, keep the parent for the new child and restore the old children on undo.

**Reusing an occupied source.** With the same inputs, `move a.md --to b.md + move c.md --to a.md + remove b.md` would rename `c.md` onto the original `a.md`. Preparation rejects the overlap with `CONSTRAINT`. Delete the original in a separate edit before renaming.

### S10. Replace matching text inside a direct body

`guide.md` contains `## Installation`, whose direct body mentions `SQLite` twice while its child `### Examples` also mentions `SQLite`. Replace only direct-body matches with `PostgreSQL`.

```py
e10 = prepare_edit(
    [
        {
            "op": "update",
            "paths": ["guide.md/# Guide/## Installation"],
            "scope": "body",
            "old": "SQLite",
            "new": "PostgreSQL",
        }
    ],
    view="diff",
).edit_id
apply_edit(e10)
undo_edit(e10)
```

Supplying `old` and `new` in MCP `update` selects all eligible matches inside `Fragment.BODY` (excluding title and children). Preview warns if `PostgreSQL` already appears in scope (without rejecting apply solely because `new` exists). If a pending scoped edit's reviewed `old` match set changed externally before apply, apply rejects with `FILE_CHANGED`. Undo verifies each committed occurrence together with its exact local context before reversing, rejecting (`UNDO_FILE_CHANGED`) if the surrounding prose was rewritten rather than mutating unrelated new text.

**Identical text.** Before applying `e10`, repeat preparation with both `old` and `new` set to `SQLite`. The matches qualify and preparation reports `guide.md/# Guide/## Installation (noop)`. Omitting `old` and supplying the exact current direct body as `new` also skips the step. A missing section or an absent search term still fails. In a separate request, replace `SQLite` with `PostgreSQL` and then reverse that change in the same draft. If the two changes cancel exactly, preparation rejects the empty net edit.

### S11. Independently preview and undo changes in one paragraph

`## Installation` contains `Use SQLite with Python.` Two previews start from the same initial file.

```py
a = prepare_edit(
    [
        {
            "op": "update",
            "paths": ["guide.md/# Guide/## Installation"],
            "scope": "body",
            "old": "SQLite",
            "new": "PostgreSQL",
        }
    ],
    view="diff",
).edit_id
b = prepare_edit(
    [
        {
            "op": "update",
            "paths": ["guide.md/# Guide/## Installation"],
            "scope": "body",
            "old": "Python",
            "new": "Rust",
        }
    ],
    view="diff",
).edit_id
apply_edit(a)
apply_edit(b)
undo_edit(a)
undo_edit(b)
```

| Action | Text after publication |
| - | - |
| `apply_edit(a)` | Use PostgreSQL with Python. |
| `apply_edit(b)` | Use PostgreSQL with Rust. |
| `undo_edit(a)` | Use SQLite with Rust. |
| `undo_edit(b)` | Use SQLite with Python. |

Either order works here because each edit preserves the other match and its immediate neighbors, including `with`. Changing `with` itself could invalidate both edits. Revalidation checks each edit's own `ChangeSet`, so an external atomic save that preserves this evidence is also safe. See [S01](#s01-move-one-section-to-another-document) for the calls involved in each publication.

### S12. Apply a two-hunk V4A patch

The `## Installation` direct body contains `Install using pip.` and `Run python app.py.`, each appearing once on its own line. Send both hunks in one MCP-only `patch` operation. The CLI can [export the reviewed diff](#reviewing-the-move-before-publication) with `-F patch`.

```py
e12 = prepare_edit(
    [
        {
            "op": "patch",
            "path": "guide.md/# Guide/## Installation",
            "patch": "@@\n-Install using pip.\n+Install using uv.\n@@\n-Run python app.py.\n+Run uv run app.py.\n",
        }
    ],
    view="diff",
).edit_id
```

Verify both replacements. Run `apply_edit(e12)` and confirm both lines change. Then `undo_edit(e12)` restores both. For S13, start again and stop at preview.

The MCP adapter calls `parse_v4a(target, patch)` on `guide.md/# Guide/## Installation`. It passes both contextual `BODY` updates to `Backend.prepare` in one step. Each hunk needs one exact full-line match in anchor order, respecting any end-of-file constraint. Both belong to the same `ChangeSet`. A stale or ambiguous hunk rejects the entire request.

For a document path, [V4A translation](./architecture-contracts.md#update-examples-and-v4a-translation) targets the Markdown after frontmatter and preserves heading structure. Invalid syntax raises `InputError(INVALID_OPERATION)`.

## Refusal and recovery workflows

### S13. Apply fails before publication

Save the full ID from [S12](#s12-apply-a-two-hunk-v4a-patch) as `e12`, then externally change `Run python app.py.` to `Run python demo.py.` before applying.

```sh
mdrefit apply "$e12"  # ExitCode.CONFLICT (3): TransactionError(FILE_CHANGED, reason=Reason.MISSING), no writes
```

The second hunk can no longer find its original text. `PendingTransaction.revalidate` discards the draft without writing. `Backend.apply` translates `ConflictError(MISSING)` into `TransactionError(FILE_CHANGED, reason=Reason.MISSING)` and leaves `e12` pending.

**A match in another section.** Prepare a document patch replacing `old` under `# Intro`. Before apply, replace that line externally and put `old` under `# Other`. Both `@@ # Intro` and a bare `@@` must fail with `FILE_CHANGED`. The workspace keeps the external edits and the review stays pending.

### S14. Undo fails before publication

Follow [S02](#s02-split-mutually-linked-sections) through `apply_edit(e2)`. Before undoing the split, change a paragraph under `# Split a checklist` in `docs/tutorials/split.md` and save the file. Use the ID from the split preview.

```py
undo_edit(e2)  # TransactionError(UNDO_FILE_CHANGED, reason=Reason.MODIFIED), no writes
```

`CommittedTransaction.prepare_undo` verifies every committed moved subtree and outer donor gap before publishing. Because the extracted subtree changed, `Backend.undo` translates `ConflictError(MODIFIED)` to `TransactionError(UNDO_FILE_CHANGED, reason=Reason.MODIFIED)`, leaving files and the committed `e2` record intact.

### S15. Publication fails after a receiver write

Apply `S01` with a missing `tutorials` directory. After `revalidate()` returns `ValidatedCommit`, `Backend.apply` enters `store.publication(e1)` (persisting `busy=1` before any workspace write) and calls `FileSystem.publish(batch)`. The receiver file publishes, then the donor write fails (or `KeyboardInterrupt`/`anyio` cancellation fires).

```py
e1 = prepare_edit(operations=installation_move).edit_id  # S01
apply_edit(e1)  # CommitError (compensated) or TransactionError(EDIT_INCOMPLETE)
```

Storage writes receivers before donors, verifies each replacement and rolls back completed steps in reverse order on failure. Exercise these outcomes separately.

- **Verified rollback.** Storage restores the prior state and removes only verified empty directories created by the edit. The guard clears the flag and leaves `e1` pending. A write failure reports `CommitError`.
- **Failure inside a moved tree.** Move `docs` to `archive`, then remove `archive/sub` or insert `archive/new.md`. If publication fails after that step, restore the removed subtree or unlink the new file before moving `archive` back. Verify the original tree under `docs` and leave the edit pending.
- **Uncertain rollback.** Storage cannot prove ownership or restoration. The guard leaves `busy=1` and reports `EDIT_INCOMPLETE` with known `uncertain_paths`. For example, another writer may add a file to a directory just after a rename. Leave the directory and new file at the destination, reverse earlier verified writes and report the uncertain rename.
- **Publication succeeded but recording failed.** After `guard.mark_published()`, a failed `guard.complete_commit(committed)` or cancellation before recording also leaves the flag set and reports `EDIT_INCOMPLETE`.

**Test the flagged cases.** Pause the simulated writer while it holds the lock. The table shows `busy` and competing calls that time out report `WORKSPACE_BUSY`. Once the writer exits with the flag still set, the table shows `incomplete`. JSON keeps `status="pending"` and `busy=true` for this interrupted first apply. Only `incomplete` changes from false to true. Inspection, apply and undo of `e1` now report `EDIT_INCOMPLETE`. See [Incomplete edits](../docs/src/content/docs/concepts/safety-and-transactions.md#incomplete-edits) before GC removes the diagnostics.

For example, suppose the receiver was written but its removal could not be verified. Under the [status format](./cli-mcp-design.md#maintenance-and-server-commands-cli-only), `mdrefit -W /work/book status -F json` could show this single record after the writer exits.

```json
[{
  "ref": "-1",
  "edit_id": "abc12345",
  "workspace_root": "/work/book",
  "status": "pending",
  "busy": true,
  "incomplete": true,
  "diff_stats": "+19 -19",
  "created_at": "2026-12-25T19:00:00+00:00",
  "updated_at": "2026-12-25T19:00:00+00:00",
  "uncertain_paths": ["tutorials/setup.md"]
}]
```

The counts describe the preview. Check whether Installation is still in `guide.md`, whether a second copy exists in `tutorials/setup.md` and where the README link points.

```mermaid
---
config:
  sequence:
    wrap: true
    actorMargin: 90
---
sequenceDiagram
    accTitle: S15 partial publication failure and compensation
    accDescr: Scoped store busy guard, WriteDependency check, reverse-order compensation yielding CommitError, mid-publish EDIT_INCOMPLETE, or post-publish mark_published failure.
    actor C as MCP client
    participant M as MCP
    participant B as Backend
    participant Store as TransactionStore
    participant S as FileSystem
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
        S-->>B: TransactionError(EDIT_INCOMPLETE, uncertain_paths)
        B->>Store: Guard __exit__ preserves busy=1 until GC
        B-->>M: EDIT_INCOMPLETE
    else Publish succeeds, then store finish fails or cancels
        S-->>B: PhysicalEvidence
        B->>Store: guard.mark_published() (deferred signals active)
        B->>Store: guard.complete_commit(committed) fails or cancels
        B->>Store: Guard __exit__ (published=True) preserves busy=1
        B-->>M: EDIT_INCOMPLETE
    end
    M-->>C: Recovery outcome
```

## Grouped undo and selection checks

### S16. Restore adjacent sections in source order

Under `# Guide`, H2 siblings are `Introduction`, `Install`, `Configure`, `Verify`, and `Reference`. Extract the middle three in scrambled request order (`Verify`, `Install`, `Configure`).

```py
e16 = prepare_edit(
    [
        {
            "op": "move",
            "paths": ["guide.md/# Guide/## Verify"],
            "destination": "verify.md",
        },
        {
            "op": "move",
            "paths": ["guide.md/# Guide/## Install"],
            "destination": "install.md",
        },
        {
            "op": "move",
            "paths": ["guide.md/# Guide/## Configure"],
            "destination": "configure.md",
        },
    ],
    view="diff",
).edit_id
apply_edit(e16)
# Edit Introduction's body independently.
undo_edit(e16)
```

The three moves leave a gap between `Introduction` and `Reference`. Undo restores `Configure` there first, then `Install` before `Configure` and `Verify` after it. This recovers the original order and keeps the edit to `Introduction`. If a new sibling occupies the first gap, undo fails with `UNDO_FILE_CHANGED` and retains all three files.

### S17. Undo a folder merge into an empty file

An existing empty `handbook.md` receives `notes/01-install.md` and `notes/02-configure.md`. Their titles are `# Install` and `# Configure`.

```py
e17 = prepare_edit(
    [
        {
            "op": "move",
            "paths": ["notes"],
            "destination": "handbook.md",
            "repair_links": True,
        }
    ],
    view="diff",
).edit_id
query(root=f"{e17}/handbook.md", view="outline")
apply_edit(e17)
undo_edit(e17)
```

The `files` preview lists both donor removals and the changed receiver. The outline shows `handbook.md/# Install` followed by `handbook.md/# Configure`. Both remain H1.

Undo verifies both inserted sections and both vacant donor paths before writing. It restores each file from `ConsumedDocument` and the original format in `CommittedFile.format`. Removing the owned text and separators leaves `handbook.md` empty. The file existed before the merge, so undo keeps it.

### S18. Reject undo after a merged section gains content

Repeat [S17](#s17-undo-a-folder-merge-into-an-empty-file) through apply. Add `## FAQ` to `# Configure` in a second edit, then try to undo the merge.

```py
e18 = prepare_edit(
    [
        {
            "op": "insert",
            "destination": "handbook.md/# Configure",
            "content": "## FAQ\n\nRead this first.\n",
        }
    ],
    view="diff",
).edit_id
apply_edit(e18)
undo_edit(e17)  # Rejected: TransactionError(UNDO_FILE_CHANGED, reason=Reason.MODIFIED)
```

Removing `# Configure` would also remove the new FAQ. The refusal leaves both sections and the FAQ in the handbook and restores neither donor. Undo `e18`, then retry `e17`. An independent H1 after the merged sections can survive reversal, just like the independent sibling in [S28](#s28-undo-extraction-consistently-with-forward-removal).

### S19. Reject a newly ambiguous unindexed `VfsPath`

At preview, `guide.md/# Guide/## Installation` is unique, so its unindexed `VfsPath` resolves cleanly. Before apply, another writer adds a second identical sibling `## Installation` directly under `# Guide`.

```py
e19 = prepare_edit(
    [
        {
            "op": "remove",
            "paths": ["guide.md/# Guide/## Installation"],
        }
    ],
    view="diff",
).edit_id
# Another writer adds a second "## Installation" directly under "# Guide".
apply_edit(e19)  # Rejected: TransactionError(FILE_CHANGED, reason=Reason.AMBIGUOUS)
```

Revalidation resolves the pinned unindexed `VfsPath`, detects two matching siblings, and rejects apply without writing. A new preview using `guide.md/# Guide/## Installation[1]` disambiguates explicitly.

## Query, everyday, and safeguard workflows

Scenarios `S20`--`S30` cover the remaining workflows in [use cases](./use-cases.md) using the MCP and CLI surfaces.

### S20. Query workspace structure, aggregate, read slices, and check links

Inspect `docs/` before deciding which pages to change. Start with the outline, then select only the metadata, text or references needed for the task.

````py
# 1. Direct entries in docs/ + all nested headings, no subdirectory recursion
query(root="docs", max_depth=1, heading_depth=None)

# 2. This physical listing needs only metadata and opens no Markdown files.
query(root="docs", max_depth=None, heading_depth=0)

# 3. Select H2 FAQ sections for S21 (default limit=100 per page, up to 1000).
query(
    root="docs",
    select='select(.kind == "section" and .level == 2 and .title == "FAQ") | .path',
)

# 4. Filter by parsed YAML 1.2 / TOML frontmatter, byte size, suffix, slug, or source line span
query(
    root="docs",
    view="frontmatter",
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

# 5. Resolving a section still reads its document. Depth zero stops at the section.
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

# 6. Only broken_links returns scan counts in meta. Backlinks requires a non-empty root.
query(root="docs", view="broken_links")
query(root="docs/guide.md/# Guide/## Setup", view="broken_links")
query(root="docs/guide.md/# Guide/## Setup", view="backlinks")
query(
    root="docs",
    view="links",
    select='select(.kind == "image") | {source, target}',
)
# Section-scoped lazy .resolved_links (auto-enabled by select AST)
query(
    root="docs/guide.md",
    select='select(.kind == "section" and .title == "Setup") | .resolved_links[]',
)
````

#### Comparing query results

For a complete [section record](./query-and-preview.md#reading-a-section-record) and all [query fields](./query-and-preview.md#node-fields), see the output reference.

The two depth limits are independent. In the [sample workspace](../tests/fixtures/workspace/), the following query stays in the same file and visits one level of children.

```sh
mdrefit query "docs/setup.md/# Setup" --max-depth 0 --heading-depth 1 \
  -s '{path,fs_depth,heading_depth}' -F ndjson
```

```text
{"path": "docs/setup.md/# Setup", "fs_depth": 0, "heading_depth": 0}
{"path": "docs/setup.md/# Setup/## Requirements", "fs_depth": 0, "heading_depth": 1}
{"path": "docs/setup.md/# Setup/## Install", "fs_depth": 0, "heading_depth": 1}
```

Suppose `docs/guide.md` has two subsections under `# Guide`. Run `query(root="docs/guide.md", select='select(.kind == "section" and .level == 2) | .path', limit=1)` to read the first match.

```json
{ "items": ["docs/guide.md/# Guide/## Setup"], "truncated": true, "next_skip": 1, "meta": null }
```

Repeat with `skip=1` for the second match. On the CLI, project the path and line span of both headings with `mdrefit query docs/guide.md -s 'select(.kind == "section" and .level == 2) | {path, line, end_line}' -F ndjson`. Each line is a separate result.

```text
{"path":"docs/guide.md/# Guide/## Setup","line":7,"end_line":12}
{"path":"docs/guide.md/# Guide/## FAQ","line":13,"end_line":17}
```

To read Setup alone, run `mdrefit query "docs/guide.md/# Guide/## Setup" --view raw -F plain`. The heading and body appear once. To inspect the target of its first link, use `select=".links[0].target"` on the same section in MCP. See [query contracts](./architecture-contracts.md#read-only-vfs-query-layer) for the node and link fields.

**Refresh navigation after editing.** In a guide with one H1, insert a Contents section and [generate its body](./query-and-preview.md#generate-a-contents-list). Rename a chapter and refresh again within one edit. The preview links to the new slug and omits Contents itself. Applying and refreshing again yields `noop`. An intervening heading change that alters the generated list must fail forward verification. Undo restores the previous list and heading.

**Replace the last chapter.** End the page with two shared link definitions used by an earlier chapter. Replace the last chapter's body, append another heading and inspect `@references`. Both definitions survive below the new chapter. Undo restores the exact source.

**Expose earlier definitions.** Remove chapter B from each layout below. Both results end with the same `@references` block. Undo uses the saved boundary to restore B, even if the user has since changed the target of `[y]`.

| Before removal | After removal | Where undo restores B |
| - | - | - |
| A, `[x]`, B, `[y]` | A, `[x]`, `[y]` | Between the definitions |
| A, B, `[x]`, `[y]` | A, `[x]`, `[y]` | Before both definitions |

**Return to the original text.** Start with A followed by `[x]`. Insert B, replace the document text to put B after `[x]`, then remove B. The next step can update `[x]` through `@references` or replace A's body without losing the definition.

**Generate a replacement.** Use a query returning `"Install"` to rename a heading. The replacement has no added newline. A filter that returns no rows cannot clear a body. An explicit empty string can.

Now let `docs/install.md` be missing. The call `query(root="docs", view="broken_links")` reports the broken destination and scan coverage together.

```json
{
  "items": [
    {
      "source": "docs/guide.md",
      "document": "docs/guide.md",
      "target": "./install.md#linux",
      "resolved": null,
      "fragment": "linux",
      "kind": "link",
      "status": "broken_file",
      "line": 9
    }
  ],
  "truncated": false,
  "next_skip": null,
  "meta": {
    "scanned": 12,
    "excluded": ["docs/drafts"],
    "skipped": ["docs/assets/big.md: file exceeds 5 MiB"],
    "total": 1
  }
}
```

`mdrefit check-links docs -F json` writes just the `items` array to stdout and the scan report to stderr. The broken link sets exit code `4`. Fix it and rerun while the oversized file remains skipped. The result becomes `[]` with exit code `5` for an incomplete scan.

#### Aggregating and auditing on the CLI

```sh
# Count H2 headings per document.
mdrefit query docs --heading-depth 2 --slurp \
  -s 'map(select(.level == 2) | .document) | group_by(.) | map({doc: .[0], h2s: length})'

# Exclude fixture trees before symlink probing, or include .gitignore'd trees and inspect stderr for skipped paths
mdrefit check-links docs -E 'docs/tests/fixtures/**'
mdrefit query docs --view broken-links -I
```

For one document with two H2s, the first command returns `[[{"doc":"docs/guide.md","h2s":2}]]`. Append `| .[]` to the final filter to get one object per document inside the outer array. See [query output formats](./cli-mcp-design.md#query-output-formats).

Compare the scan reports after excluding fixtures and including ignored files. A skipped target needs inspection before you can conclude its link is broken. See the [query contract](./architecture-contracts.md#read-only-vfs-query-layer) for traversal, view and error rules.

### S21. Move queried sections into a new file

Suppose `docs/a.md` and `docs/b.md` each have a `## FAQ`. A separate `## Keep` in A has a `### FAQ` child. Collect just the two H2 sections into a new `docs/faq.md`. Select by heading `level` because `heading_depth` measures ancestry. In MCP, [read every page](./cli-mcp-design.md#mcp-query-tool) before passing the selected paths as `paths` in one move inside the `operations` array.

```sh
faq=$(mdrefit query docs -e -F ndjson \
  -s 'select(.kind == "section" and .level == 2 and .title == "FAQ") | .path') &&
  printf '%s\n' "$faq" | mdrefit prepare move --from-json - --to docs/faq.md --view diff
```

`-e` makes an empty selection fail. The shell starts preparation only after the query succeeds. Check the preview for both removals and the new file. The H3 under Keep stays in A. The first move creates the file and the second appends to it. The new file has two sibling H2s, `docs/faq.md/## FAQ[1]` and `docs/faq.md/## FAQ[2]`. One match would give `docs/faq.md/## FAQ`.

**Choose a page title.** Alternatively, with the same successful selection and `docs/faq.md` still absent, create the title first. Both operations share one review and one undo.

```sh
printf '%s\n' "$faq" | mdrefit prepare insert docs/faq.md --content "# Help" + \
  move --from-json - --to "docs/faq.md/# Help" --view outline
```

Both `## FAQ` sections now appear under `# Help`. Inspect the complete patch with `mdrefit query EDIT_ID -F patch`. Apply with `mdrefit apply EDIT_ID` and reverse with `mdrefit undo EDIT_ID`.

**Different destinations.** In a separate workspace, archive draft pages with one step per destination. Collect the steps as a JSON array and pass it to `prepare --from-json`. Keeping the directory structure prevents basename collisions.

```sh
drafts=$(mdrefit query docs --view frontmatter -e -F json \
  -s 'select(.frontmatter.status == "draft") | {op: "move", paths: [.path], destination: ("archive/" + .path)}') &&
  printf '%s\n' "$drafts" | mdrefit prepare --from-json - --view files
```

**Input errors.** An empty or whitespace-only stream passed directly to a transfer subcommand raises `ConflictError(MISSING)`. An object in a path stream, such as `{"path":"docs/a.md"}`, fails [input validation](./cli-mcp-design.md#choosing-an-operation) with `INVALID_OPERATION` (exit `2`). Moving the same section twice from its original address fails on the second lookup. A repeated copy can still read its source and must satisfy the ordinary destination rules. Successful preparation saves the effective operations under one ID. Apply never replays the query.

### S22. Retry undo and reapply after a restart

A second registration can shift `-1` between calls. Retry by the full ID returned by the first call. For this example, keep registration and GC paused until the concurrency checks.

For the retained-history scenario, commit an independent change to `notes.md` (`def67890`). Then preview replacing the only `alpha` with `beta` in the body of `guide.md/# Guide/## Setup` (`abc12345`). Both adapters return the resolved full ID. Assume no registration or GC changes the list during these steps.

1. Run `mdrefit undo -1`. The pending edit becomes `undone` with zero file changes. Retry with `undo_edit("-1")` after losing the response. It returns `noop`. The older edit stays committed.
2. Restart the server in the same workspace. `query(root="abc/guide.md", view="diff")` shows the forward diff under `abc12345` with `mode="preview"`. Run `mdrefit apply abc12345` to change `alpha` to `beta`. Retrying with `apply_edit("-1")` returns `verified` with zero changes. `mdrefit query abc --view diff` now shows the reversal with `mode="undo_preview"`. `query(root="-1/guide.md/# Guide/## Setup", view="raw")` still shows `beta` with `mode="preview"`.
3. Call `undo_edit("-1")` to restore `alpha`. Retry with `mdrefit undo -1`. The results are `undone` and `noop`. The change to `notes.md` survives both calls. Restart again and use `apply_edit("abc12345")` to restore `beta` under the same ID.
4. Run `mdrefit undo -2` and then `apply_edit("def")`. Only `notes.md` changes. Even if both creation timestamps tie, the larger `rowid` keeps `abc12345` first in `status` and at `-1`.
5. Undo `abc12345`, then add a second `alpha` in the same body. Both `mdrefit query abc` and `apply_edit("abc12345")` fail with `FILE_CHANGED`. Both occurrences survive and the edit remains undone. A new review requires a new ID. In separate runs, introduce a newly ambiguous heading as in [S19](#s19-reject-a-newly-ambiguous-unindexed-vfspath) or change a restored merge donor from [S03](#s03-merge-sections-with-duplicate-titles) **after undo**. Reapplication must reject both changes.

**Colliding names.** Add a directory called `abc` containing a different `guide.md`. `query(root="abc/guide.md")` still resolves the unique prefix, even if the live path exists. `query(root="./abc/guide.md")` reads the literal file without opening history. If the prefix becomes ambiguous or expires, the bare spelling still selects history.

**Concurrent queries.** Pause `query(root="-1", view="files")` after lookup under the workspace lock. A second client tries to register a new edit. The first call returns `abc12345` and its own file records. After registration, `-1` points elsewhere. Repeat a paged read using the returned full ID and the page's `next_skip`. In a separate run, let GC remove an unflagged row before lookup. Querying the full ID fails with `EDIT_EXPIRED`. No inspection registers an edit or refreshes retention.

**Workspace selection.** Start the server in `/work/book` with no active override. While the edit is retained there, compare a one-call override with a change to the [workspace default](./cli-mcp-design.md#mcp-workspace-tool-and-per-call-override).

```py
workspace()  # /work/book
query(root="abc12345", workspace="/work/notes")  # EDIT_EXPIRED
workspace()  # Still /work/book
workspace(path="/work/notes")
undo_edit("abc12345")  # EDIT_EXPIRED, even though undo allows an absent ID
workspace(reset=True)  # /work/book
```

**Reference failures.** Register another edit starting with `abc`. Both adapters reject the ambiguous prefix even if one match is undone. If the newest entry is incomplete, `undo -1` raises `EDIT_INCOMPLETE` and leaves older entries alone. A lock timeout raises `WORKSPACE_BUSY`. Once GC removes `abc12345`, undo by that full ID returns `noop` while it remains absent globally. Apply and query by that ID raise `EDIT_EXPIRED`.

**Collection during undo.** In separate runs, pause after resolving `-1` under the workspace lock. Let global GC collect the selected unflagged row before the pending status update or just before the committed undo enters its publication guard. In both runs, a globally absent ID gives `noop` with zero changes. The next edit stays untouched. If another workspace has since claimed the ID, return `EDIT_EXPIRED` instead. A writer in the original workspace cannot register a replacement until the call releases the lock. After collection, read `status` again before using positions.

**Retention across workspaces.** Leave a pending edit idle for 25 hours. Listing and preview still find it and preserve its timestamp. Plain `mdrefit gc` removes it in the selected workspace and leaves the other workspace alone. In a separate run, register an edit with both workspaces near the shared 1 GiB target. The registration sweep collects old entries in the selected workspace first. If retained payload and blob lengths still exceed the target, it collects old entries in other workspaces before pruning more recent entries in batches, least recently updated first, warning when it removes recent history. Pending, committed, undone and incomplete entries compete equally. Allow roughly 10% variation and temporary overshoot for active writers. SQLite can reuse freed pages, so an unchanged database file size alone never triggers more pruning. Manual GC handles compaction.

**Concurrent cleanup test.** Leave an eligible flagged edit in each test workspace. Registration reuses its own workspace lock. While a simulated writer holds the other lock, GC tries it without waiting and skips that row. Let the writer finish or exit, then retry with `mdrefit gc --all`. Under the lock, GC rechecks eligibility and deletes only rows that still qualify. A writer that just committed keeps its newly updated history. An old incomplete edit loses its diagnostics and history while its workspace files stay intact.

### S23. Insert sections and update a document preamble

Insert `### Tips` before `### Steps`, append `## Appendix` at EOF (inferring `# Guide` as parent), and update the document preamble via `scope="body"` on the document path.

```py
e23a = prepare_edit(
    [
        {
            "op": "insert",
            "destination": "guide.md/# Guide/## Setup",
            "before": "### Steps",
            "content": "### Tips\n\nUse a fresh virtual environment.\n",
        }
    ],
    view="diff",
).edit_id
apply_edit(e23a)

# Whole-fragment update on a leaf section (omit `old` on body/all/heading; `heading` passes full ATX/Setext heading line; ATX emitted on re-level)
e23d = prepare_edit(
    [
        {
            "op": "update",
            "paths": ["guide.md/# Guide/## Setup/### Tips"],
            "scope": "heading",
            "new": "#### Tips",  # Relevels within H1-H6 preserving hierarchy (ATX on re-level)
        }
    ],
    view="diff",
).edit_id
apply_edit(e23d)
undo_edit(e23d)

e23b = prepare_edit(
    [
        {
            "op": "insert",
            "destination": "guide.md",
            "content": "## Appendix\n\nExtra references.\n",
        }
    ],
    view="diff",
).edit_id  # Appends at EOF; infers # Guide as parent
apply_edit(e23b)

e23c = prepare_edit(
    [
        {
            "op": "update",
            "paths": ["guide.md"],
            "scope": "body",
            "old": "draft handbook",
            "new": "operations handbook",
        }
    ],
    view="diff",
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
    [
        {
            "op": "move",
            "paths": ["drafts/scratch.md"],
            "destination": "drafts/notes.md",
            "repair_links": False,
        }
    ],
).edit_id
apply_edit(e24a)

e24b = prepare_edit(
    [
        {
            "op": "move",
            "paths": ["Readme.md"],
            "destination": "readme.md",
            "repair_links": False,
        }
    ],
).edit_id
apply_edit(e24b)
undo_edit(e24b)
```

With `repair_links=False`, pure physical relocations stay metadata-only. Start each example with only `Readme.md` present.

| Request | Expected result |
| - | - |
| Query or update `readme.md` | Report `MISSING` and suggest `Readme.md`. |
| Remove `readme.md` | Skip the step. The original survives. |
| Copy `Readme.md` to `readme.md` | Reject an occupied alias. If the names are independent, create a second file. |
| Move `Readme.md` to `readme.md`, apply and undo | After apply only `readme.md` is listed. Undo restores only `Readme.md`. The renamed entry itself does not block undo. |

### S25. Create, update, and remove YAML frontmatter

Use `insert` (with `content`), `update`, and `remove` on `guide.md/@frontmatter.yaml` to create metadata, update one key inside the interior while preserving comments and key order, and remove the frontmatter block cleanly.

```py
e25a = prepare_edit(
    [
        {
            "op": "insert",
            "destination": "guide.md/@frontmatter.yaml",
            "content": "# Owned by docs team\ntitle: Guide\nstatus: draft\n",
        }
    ],
    view="diff",
).edit_id
apply_edit(e25a)

e25b = prepare_edit(
    [
        {
            "op": "update",
            "paths": ["guide.md/@frontmatter.yaml"],
            "scope": "all",
            "old": "status: draft",
            "new": "status: published",
        }
    ],
    view="diff",
).edit_id
apply_edit(e25b)

e25c = prepare_edit(
    [
        {
            "op": "remove",
            "paths": ["guide.md/@frontmatter.yaml"],
        }
    ],
    view="diff",
).edit_id
apply_edit(e25c)
undo_edit(e25c)  # Restores exact Frontmatter block including delimiters and comments
```

Inserting frontmatter requires both YAML and TOML formats to be absent; `Frontmatter.with_interior()` enforces LF before closing delimiters and rejects premature closure. Frontmatter is excluded from link discovery and `FILE_LINK` repair.

### S26. Workspace-wide replacement (CLI pipeline) and explicit link rewrite (MCP)

Select Markdown documents under `docs/` and replace a term in prose. This leaves code, headings and link URLs untouched. In MCP, call `query` first and pass explicit `paths`. The second example uses `file_link` to change a local destination. It takes workspace-root addresses for `old` and `new` and has no `repair_links` flag.

```sh
pages=$(mdrefit query docs --heading-depth 0 -e -F ndjson -s 'select(.kind == "document") | .path') &&
  printf '%s\n' "$pages" | mdrefit prepare update --from-json - --scope prose --old OldTool --new mdrefit --view trimmed
```

Suppose only A mentions OldTool. Updating A and B fails with `MISSING` at B, so A stays unchanged. Select A alone and prepare again. Adding OldTool to B after preparation leaves B outside the review. Run `mdrefit apply EDIT_ID` after checking the diff, then verify that only A changed. `mdrefit undo EDIT_ID` reverses the replacements in A.

```py
e26b = prepare_edit(
    [
        {
            "op": "update",
            "paths": ["docs/index.md/# Index/## Links"],
            "scope": "file_link",
            "old": "docs/legacy.md",
            "new": "docs/current.md",
        }
    ],
    view="diff",
).edit_id  # Workspace-root VfsPaths; explicit FILE_LINK always runs (repair_links is only valid for scope="heading")
apply_edit(e26b)
undo_edit(e26b)
```

To edit two disjoint sections in one file, use `mdrefit prepare update "guide.md/# Guide/## Setup" "guide.md/# Guide/## Usage" --scope body --old OldTool --new mdrefit`. Each path uses the same scope and replacement. Each step [checks for a match](./architecture-contracts.md#update-examples-and-v4a-translation) in the current draft. A missing match or ambiguity under a uniqueness constraint rejects the whole request. The `files` view lists each affected file with line counts.

### S27. Contextually disambiguate a match (CLI) and edit across a section boundary (MCP)

Suppose the body of `## Setup` contains `foo baz, foo bar`. Replace the `foo` immediately followed by a space and `bar`. A CLI context flag requires exactly one match in the target.

```sh
mdrefit prepare update "guide.md/# Guide/## Setup" \
  --scope body --old foo --new bar --after-context " bar" --view diff
```

Check that the preview reads `foo baz, bar bar` before running `mdrefit apply EDIT_ID`. If the input were `foo bar, foo bar`, both matches would qualify and preparation would fail.

MCP `update` replaces every eligible match. To make the same edit in the original example, use `old="foo bar"` and `new="bar bar"` after checking that the longer phrase occurs only once in the selected body.

In a separate example, change text on both sides of `## Setup` in one MCP request. Keep the heading intact.

```py
e27b = prepare_edit(
    [
        {
            "op": "update",
            "paths": ["guide.md"],
            "scope": "all",
            "old": "Legacy note.\n\n## Setup\n\nOld start.",
            "new": "Updated note.\n\n## Setup\n\nNew start.",
        }
    ],
    view="diff",
).edit_id
apply_edit(e27b)
undo_edit(e27b)
```

With `scope="all"`, mdrefit finds all disjoint matches in the original document, applies them together and reparses the result to check heading keys, frontmatter and list placement.

### S28. Undo extraction consistently with forward removal

Extract `## Installation` into a new `tutorials/setup.md`, then inspect undo behavior under three post-commit changes:

```py
e28 = prepare_edit(
    [
        {
            "op": "move",
            "paths": ["guide.md/# Guide/## Installation"],
            "destination": "tutorials/setup.md",
            "repair_links": True,
        }
    ],
    view="diff",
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

Run these examples separately. Each stops at preparation.

**Removing a repeated heading.** In `guide.md`, two sibling headings read `## Notes`. The link `[Notes](guide.md#notes)` in `index.md` points to the first. Removing it would give the second heading the anchor `#notes` and silently redirect the link. `remove` refuses the edit and has no `repair_links` option.

```py
prepare_edit(
    [
        {
            "op": "remove",
            "paths": ["guide.md/# Guide/## Notes[1]"],
        }
    ],
    view="diff",
)  # Rejected: ConflictError(Reason.AMBIGUOUS)
```

**Inserting after an unclosed fence.** In `notes.md`, a top-level code fence remains open at the end of `# Notes`. The error identifies the opening line so the author can close the fence before retrying.

```py
prepare_edit(
    [
        {
            "op": "insert",
            "destination": "notes.md/# Notes",
            "content": "## Summary\n\nDone.\n",
        }
    ],
    view="diff",
)  # Rejected: ConflictError(Reason.CONSTRAINT)
```

### S30. Remove VFS entries in order

Remove a Markdown document, an opaque file or a directory. Check dangling-link warnings and undo restoration. Then remove several queried sections in order in one edit.

```py
# 1. Remove an obsolete Markdown document (restores exact bytes and format on undo)
e30a = prepare_edit(
    [
        {
            "op": "remove",
            "paths": ["docs/obsolete.md"],
        }
    ],
).edit_id
apply_edit(e30a)
undo_edit(e30a)

# 2. Remove a directory and check for dangling links.
e30b = prepare_edit(
    [
        {
            "op": "remove",
            "paths": ["docs/legacy"],
        }
    ],
).edit_id
apply_edit(e30b)
undo_edit(e30b)
```

**Ordered removal.** Choose sections under distinct parents so earlier removals leave later addresses valid. Select every `## Deprecated` section. A `### Deprecated` below an unrelated parent must survive. In MCP, collect every page of results and pass the paths as `paths=[...]`.

```sh
obsolete=$(mdrefit query docs -e -F ndjson \
  -s 'select(.kind == "section" and .level == 2 and .title == "Deprecated") | .path') &&
  printf '%s\n' "$obsolete" | mdrefit prepare remove --from-json - --view diff
```

Stop if either command fails. Verify the deletions and any dangling-link warnings. Removing an H2 removes its whole subtree, including child headings of any title. Inspect `mdrefit query EDIT_ID -F patch` for a complete export. After review, `mdrefit apply EDIT_ID` removes the group. Check that the unrelated H3 survives. `mdrefit undo EDIT_ID` restores the group.

**When the group is too large.** Suppose the [size filter in S20](#s20-query-workspace-structure-aggregate-read-slices-and-check-links) returns five PNG files of 5 MiB each. Every file fits the limit, but removing them together needs 25 MiB of undo data. Preparation fails with `FILE_TOO_LARGE` before registering an edit or changing any files.

All steps in one edit share the [20 MiB undo budget](./architecture-contracts.md#file-size-and-undo-limits). Prepare and review three files together (15 MiB), then the other two as a separate edit (10 MiB). Apply or undo each group by its own ID.

If a single file exceeds 5 MiB, use another tool to delete it. `mdrefit` cannot undo that deletion.

Key removal rules:

- **Uniform across VFS kinds:** `Remove` applies to every `VfsEntryKind` (`SECTION`, `FRONTMATTER`, `DOCUMENT`, `FILE`, `DIRECTORY`). Deleting a Markdown file or directory warns on newly dangling inbound links (`remove` has no `repair_links` flag) and captures exact bytes and directory inventory for `PhysicalChange(action=PhysicalAction.RESTORE)` on undo.
- **Directory scan order:** `Remove(directory)` scans with `include_ignored=True, on_skipped=None` _before_ `.gitignore` refusal, byte capture, and size caps.
  - Removal refuses symlinks and junctions, including ignored ones, with `StorageError(SYMLINK_UNSUPPORTED)` (CLI exit `1`). Query and copy can still read their targets.
  - `.gitignore`d entries refuse at preview (`ConflictError(CONSTRAINT)`, naming them) unless CLI `--include-ignored GLOB` matches the ignored directory or all entries inside it.
- **Ordered removal.** `mdrefit prepare remove a.md b.md` and `mdrefit prepare remove a.md + remove b.md` produce the same review. Removing a directory first skips a subsequent removal of its now-missing child. Repeating a file path likewise skips the second removal.

**Mixed result.** Start with only `a.md` present. Run `mdrefit prepare remove b.md a.md a.md --view files`. The CLI prints the changed row for `a.md` on stdout and the warnings `b.md (noop)` and `a.md (noop)` in order on stderr. Only the first removal of `a.md` counts. Create `b.md` before apply. Query, apply and undo use only the saved removal of `a.md`. The skipped steps leave no history or later warnings and `b.md` survives.

**All skipped.** With both files absent, prepare `[{"op":"remove","paths":["b.md","a.md"]}]` in MCP. The successful response is `{"status":"noop","warnings":["b.md (noop)","a.md (noop)"]}`. There is no edit ID or history entry. `-1` still selects the previous edit.

**Validation still applies.** After a valid removal, try removing an ambiguous heading, a malformed address or a path through a symlink. Each request fails as a whole and leaves the first file intact.
