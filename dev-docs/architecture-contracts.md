# Markdown editing engine contracts

These contracts describe what each layer guarantees to its callers. See the [module layout](./module-layout.md) for implementation and test locations.

Internal choices may change as long as each layer preserves observable behavior, ownership boundaries, performance guardrails and safety guarantees. Add optimizations only for demonstrated costs.

The engine assumes one trusted user on a local PC. It runs `purejq` and `ruamel.yaml` in process without a sandbox. See [design decisions and deliberate non-goals](./architecture.md#design-decisions-and-deliberate-non-goals).

**Upgrade warning.** Upgrading to schema 20 resets all history, including incomplete edits, once the store rules out active publication.

See [architecture](./architecture.md) for the lifecycle, [scenarios](./architecture-scenarios.md) for component interactions and [use cases](./use-cases.md) for user workflows. [CLI and MCP design](./cli-mcp-design.md) and [query and preview](./query-and-preview.md) define the public interfaces.

## Contents

- [Class diagrams](#class-diagrams)
- [Unified error taxonomy](#unified-error-taxonomy)
- [Engine contracts](#engine-contracts)
  - [Virtual addresses, document model, and frontmatter](#virtual-addresses-document-model-and-frontmatter)
  - [Source coordinates and logical evidence](#source-coordinates-and-logical-evidence)
  - [Virtual workspace port and draft](#virtual-workspace-port-and-draft)
  - [Reference resolution](#reference-resolution)
  - [Operations](#operations), [Move endpoints](#move-endpoints), [Update scope](#update-scope), and [Update examples and V4A translation](#update-examples-and-v4a-translation)
  - [Logical changesets and immutable transactions](#logical-changesets-and-immutable-transactions) and [live input checks](#live-input-checks)
  - [Physical storage and guarded publication](#physical-storage-and-guarded-publication)
  - [Orchestration, stores, and preview](#orchestration-stores-and-preview)
    - [SQLite storage](#sqlite-storage), [retention and GC](#history-retention-and-garbage-collection), [lifecycle matrix](#store-lifecycle-edge-case-matrix), [schema reset](#schema-reset) and [publication guard](#publication-guard)
  - [Preview rendering rules](#preview-rendering-rules)
  - [Read-only VFS query layer](#read-only-vfs-query-layer)
- [Operations and compensation](#operations-and-compensation)

## Class diagrams

Composition shows ownership. Dashed arrows show use or protocol implementation. Layers can share values such as `VfsPath`, `Operation`, `Frontmatter` and `EditResult`. Live drafts and physical storage guards stay inside their owning layers.

### Pure virtual domain and operations

#### Document structure

A [document](#virtual-addresses-document-model-and-frontmatter) owns the preamble, ordered sections and closing definitions. A section owns its heading and direct body. Both use `Sections` for their children.

```mermaid
classDiagram
    accTitle: Markdown document and section tree
    accDescr: A document has optional frontmatter and nested sections. A link scan covers one Markdown revision.
    Document *-- "0..1" Frontmatter : frontmatter
    Document *-- Sections : children
    Sections *-- "0..*" Section : ordered
    Section *-- Heading
    Section *-- Sections : children
    Document --> "0..1" LinkScan : cached analysis
    LinkScan --> "0..*" Link : source order
```

[Link discovery](#reference-resolution) covers the preamble, section bodies and closing definitions. It excludes YAML and TOML frontmatter from indexing and `FILE_LINK` repair, even when a value looks like a Markdown link.

#### Workspace views

The [draft](#virtual-workspace-port-and-draft) keeps opened documents and staged files. Its overlay tracks created, moved and removed paths. Reads through `DraftWorkspace` see earlier steps in the same edit before anything is published.

```mermaid
classDiagram
    accTitle: The workspace seen by an edit
    accDescr: The draft view reads staged files and resolves paths through an overlay backed by the edit workspace.
    class VirtualWorkspace {
        <<interface>>
    }
    class EditWorkspace {
        <<interface>>
    }
    EditWorkspace --|> VirtualWorkspace
    VfsDraft *-- DraftBindings : bindings
    VfsDraft *-- StepChanges : step
    VfsDraft *-- VirtualOverlay : namespace
    VfsDraft *-- DraftWorkspace : view
    DraftWorkspace --> VirtualOverlay : lookup
    DraftWorkspace ..|> VirtualWorkspace
    VirtualOverlay --> EditWorkspace : backing entries
    VfsDraft *-- "0..*" Document : opened documents
    VfsDraft *-- "0..*" DraftFile : staged content
    DraftWorkspace --> DraftFile : reads
```

[Staging](#operations) uses consistent transfer endpoints throughout each attempt at a step. Reuse bindings while their inputs stay unchanged. A plain rename verifies the move and follows the [link policy](#reference-resolution) without section placement or merge work. Section identities and the reference index last for one pass. Replay stages the inverse from committed effects.

The engine compiles the draft and net effects into a guarded batch. Only the backend requests publication and records its outcome under the [publication guard](#publication-guard). The virtual domain never inspects physical evidence. `Operation`, `Change` and `TransactionRecord` are unions and need no runtime base classes. See the [transaction lifecycle](./architecture.md#immutable-transaction-lifecycle-apply-undo-and-rollback).

## Unified error taxonomy

Parse [edit references](../src/mdrefit/common.py) and [query roots](./query-and-preview.md#views-and-scope) before workspace access. Never use file existence to disambiguate. `EditRef` accepts three to eight lowercase hexadecimal characters or a negative stack position such as `-1`. `EditRef.parse` returns an `EditId` for all eight digits. Full IDs bypass history listing. Explicit `resolve(ids)` checks membership even for full IDs. See [dispatch and lookup](#store-lifecycle-edge-case-matrix).

All [expected errors](../src/mdrefit/errors.py) derive from `MdrefitError`. Classify conflicts by `reason` and other failures by `code`. Keep the original detail separate from the code. `CommitError` means publication failed and every completed write was verifiably reversed. Uncertain restoration leaves the edit incomplete.

`Backend` is the single error-translation boundary (see [Error formatting and exit codes](./cli-mcp-design.md#error-formatting-and-exit-codes) for CLI exit-code mapping):

| Phase | Logical `ConflictError(reason)` outcome | Other failures & special returns |
| - | - | - |
| `Backend.prepare` | Propagates `ConflictError(reason)` directly | `InputError`, `StorageError`, `TransactionError` (`WORKSPACE_BUSY`) |
| `Backend.query` on an edit | `FILE_CHANGED` for forward checks or `UNDO_FILE_CHANGED` for inverse checks, preserving `reason=err.reason` | `InputError`, `TransactionError`, `StorageError`. Path lookup after validation uses ordinary query errors. |
| `Backend.apply` | `TransactionError(FILE_CHANGED, reason=err.reason) from err` | `InputError`, `TransactionError`, `CommitError`, `StorageError` |
| `Backend.undo` | `TransactionError(UNDO_FILE_CHANGED, reason=err.reason) from err` | `InputError`, `TransactionError`, `CommitError`, `StorageError`; returns `NOOP` if absent or already undone |

Boundary details:

- `Backend.prepare` registers no transaction when raising `ConflictError(reason)`.
- Reject invalid operations with `InputError(INVALID_OPERATION)`. Examples include empty patches, hunks following EOF and a `Step` with an external write target. The adapters reject invalid path syntax and external write paths during parsing with `INVALID_PATH`. A structural precondition that fails after resolving the target remains a conflict.
- Reject moving, copying or removing the workspace root before staging. A query may read the root to generate text, and a transfer may name it as a destination. A heading update needs a path inside a document, even when a filename starts with `#`.
- Reject malformed edit references before workspace access with `InputError(INVALID_OPERATION)`. See the [lifecycle matrix](#store-lifecycle-edge-case-matrix) for lookup, locking and publication errors.

## Engine contracts

### Virtual addresses, document model, and frontmatter

[`VfsPath`](../src/mdrefit/domain/paths.py) combines physical components with an optional address inside a Markdown document. Callers need no prior knowledge of the entry kind. The [document model](../src/mdrefit/domain/documents.py) preserves heading spelling and resolves siblings in source order without persistent section IDs. [Frontmatter](../src/mdrefit/domain/frontmatter.py) owns its delimiters, validation and parsed value.

- `VfsPath.parse` uses POSIX-style `/` separators on all platforms, including Windows:
  - `""` represents the workspace root, and a single unescaped trailing `/` is normalized away.
  - Literal `/`, `\`, `[`, and `]` characters escape as `\/`, `\\`, `\[`, and `\]`. In a multiline Setext heading, each soft or hard line break contributes a space to the visible title. Use that title in selectors. Generate the link anchor from the title using the usual slug rules.
  - `VfsPath.parse_read` accepts slash-separated absolute paths (such as `/home/me/notes.md` or `C:/notes/guide.md`) and leading `../` components for query roots, generated inputs and copy sources. `VfsPath.parse` keeps mutation targets workspace-relative, including both ends of a move. Reject empty interior components, `.`, interior `..`, malformed escapes and zero occurrences. Each ordinary physical segment decodes to one filename without slashes or backslashes.
  - Address headings by level markers, one space and parsed title. Follow the actual ancestor chain across skipped levels and preserve the original ATX or Setext spelling separately. Number siblings of the same title and level from one. Physical segments reject occurrence indexes. Resolve `before` as a document fragment anchor (such as `guide.md#setup-1` or `# Notes/guide.md#setup`, excluding single virtual segments) or as a single sibling segment such as `## Setup[2]` where `\/`, `\\`, `\[`, and `\]` are recognized escapes, other `\` sequences stay literal in heading siblings, and physical sibling names reject `/` and `\`. Check literal sibling names first. Operation sources, destinations and MCP patch targets accept a leading `./`. A root spelling of `.` or `./` still has to be valid for the operation.
  - Resolve `guide.md#heading-slug` wherever a virtual path addresses an existing node. Check the exact literal name first. Otherwise use the document's Markdown fragment lookup, including percent decoding and duplicate suffixes. Return the canonical heading path. Resolve against the requested live or projected view, including external reads where allowed. Resolve each operation and generated input against its current draft. Reject unresolved fragment destinations even when the document is missing. Require a full heading path for creation.
  - Untitled headings remain in the Markdown tree and count toward slug numbering. They have no path, so address listings and suggestions omit their branches. Unrelated named sections remain editable. If an edit needs an address inside an untitled branch for replay or placement evidence, reject it with `CONSTRAINT`.
  - Heading segments and the document leaves `@frontmatter.yaml`, `@frontmatter.toml` and `@references` are virtual. Physical entries have no virtual segment.
  - `VfsEntryKind.for_file(path)` classifies regular files by the current case-insensitive `.md` suffix. Directories keep their observed kind.
  - Match each physical component exactly. A missing query root or update target raises `MISSING`. Suggest an unambiguous case correction when available. Removing a missing path skips that step.
  - Reuse the exact `path` from [query](./query-and-preview.md#node-fields). For example, the unique heading `## Input/Output` under `# Guide` is `guide.md/# Guide/## Input\/Output`. In a JSON string the escaped slash becomes `Input\\/Output`. Only duplicate siblings receive occurrence suffixes in query results. Adding `[1]` to a unique heading can make lookup fail.
- `ParsedSource` parses post-frontmatter Markdown without frontmatter detection (`Frontmatter.extract` is the sole frontmatter parser). Character offsets start at zero in the unmodified body. This immutable revision defines the preamble, heading parents, direct bodies, whole subtrees and closing definitions for both queries and editable trees. Slice text on demand and keep the last line even without a newline.

**Closing definitions.** Use the existing block tokens and their source ranges to find the final run of top-level `definition` blocks with only blank lines between them and after them. Leave embedded definitions, fenced examples, list and quote contents where written. The optional document child `@references` owns the run through EOF. Exclude it from every enclosing section and preamble. Preserve the source in raw document reads, link scans and serialization. Append sections before this child. Use the same boundaries in outline ranges, editing, verification and undo.

**Step boundaries.** Keep node identities stable through placement and link repair. Compare the rendered result with the input to this step, even when the result matches the original workspace text. Check the frontmatter boundary in the complete file. Reuse an existing full analysis only when its Markdown matches the resulting body exactly. Validate heading structure, list ownership and closing definitions before adopting the parsed tree for the next step. Only a structural edit can expose a suffix of the last body ahead of the existing closing definitions.

**Undo.** Record the former owner and newly exposed prefix in `ChangeSet.exposed_definitions`. Before verifying or reversing that step, check that the owner still ends the document and the prefix still matches. Return just that prefix to its body. Later changes to unrelated definitions survive. Parse a saved subtree with `Section.parse`. Its source already excludes document-level definitions, so the final body extends through the end of the supplied text. Literal insertions still use document parsing to detect a separate closing block.

Share definition checks for literal and generated inserts, copies, moves and document merges. Compare normalized labels and effective targets after resolving relative paths from each source. Skip equivalent incoming definitions and reject conflicts. Preserve unrelated spelling, order and titles. Rebase transferred links. A merge appends the donor body before the combined definitions. Explicit updates can change targets or labels. Warn when removing, moving or editing definitions leaves unresolved uses in a surviving document, including its preamble.

- Structural queries skip inline processing. Require full tokens for slugs, inline exclusions and editing. A structural parse must never supply invented slugs or list ownership.
- Lines with 7+ `#` characters parse as plain paragraph text.
- A requested [placement](#move-endpoints) or heading update outside H1-H6 fails with `ConflictError(Reason.CONSTRAINT)` naming the offending heading.
- `Frontmatter` parsing and mutations stay isolated at the document boundary:
  - File decoding consumes at most one UTF-8 BOM. `Frontmatter.extract(source)` splits normalized text at a leading YAML (`---`, closing `---` or `...`) or TOML (`+++`) block. Preserve any remaining U+FEFF as content. Never detect frontmatter on body fragments, even when they start with thematic breaks.
  - `Frontmatter.with_interior()` enforces LF before the closing delimiter for nonempty interiors, preserves closing newline state, and validates delimiter closure only (no full YAML/TOML syntax rejection on `Insert`/`Update`).
  - `Frontmatter.data()` reads YAML 1.2 with safe `ruamel.yaml` and TOML with `tomllib`. It freezes nested mappings and sequences and returns `None` for invalid or non-mapping input.
  - `incoming.merge_into(receiver)` returns the merged block, incoming keys and overwritten keys in donor order under the [shallow merge rules](#move-endpoints). Reuse the parsed mappings for review and validation. Preserve comments, key spelling, order and whitespace outside changed values. Respect significant trailing lines in YAML block scalars and include all subtables of a replaced TOML key. Reparse the result and verify values and types at every depth.
  - Add the removed frontmatter line prefix back when reporting 1-based document line positions.
  - Frontmatter has no sibling position, so reject `before`. For insertion, supply the interior without delimiters. For transfers, follow [move endpoints](#move-endpoints). Relocating a document preserves its frontmatter verbatim. Extracting a section creates no frontmatter.
- Reuse the resolved update target while its revision is unchanged. Traverse fragments in source order and keep the current owner through matching and splicing. Convert to paths for diagnostics and replay evidence. Verification counts the same matches without building replacement edits.
  - `BODY` selects the document preamble or the section's direct body. `PROSE` skips headings and protected spans. A document-wide `ALL` match may span fragments.
  - For a prose replacement, bind all matches to the same input revision. Apply independent fragment edits together and record protection spans from the input and final revisions. Retry checks all matches against the same live revision. Undo checks the owned matches before reversing them together, preserving unrelated text. Keep sequential changes to the same fragment, link repairs and separate operations in their original order.
- Preamble and section bodies are immutable LF-normalized strings. Preserve final newline distinctions. Use the same ordered fragment offsets for placement, prose protection and link binding.
- A literal subtree inserted into an existing document starts with its heading. If a single subtree has a blank preamble, explain that the separator belongs at the end of the preceding body. A full document created at a vacant path can have a preamble.
- Ignore insignificant trailing prose spaces only for matching and duplicate detection. Preserve two-space hard breaks, tabs, indentation, code, literal data and unrelated bytes. Check whether an edit is already satisfied before adjusting separators.
- Reject insertion or transfer after an unclosed top-level code fence with `ConflictError(Reason.CONSTRAINT)` naming the opening line. A heading swallowed by code, HTML or a blockquote fails structural validation.
- Resolve `before` to a direct child before detaching anything. Account for the removed slot when reordering siblings. Implicit append at EOF infers the enclosing parent from the last shallower heading. Reject `before` on physical relocations and new files.
- `VfsDraft` owns the mutable `Document` and `Section` tree. Only domain operations mutate it. Two revisions can have identical text and different section objects, for example after removal and reinsertion. Bind source spans to the current owners on each traversal.
- List-embedded headings (`Section.in_list`) and whole-document splices (`Fragment.DOCUMENT`) preserve structural identity:
  - Whole-document `ALL` splices apply only to post-frontmatter Markdown, update existing section nodes in place so link bindings survive, project link offsets through document edits back to fragment offsets, and enforce `heading_key`, `frontmatter`, and `in_list` preservation.
  - Structural moves, copies, extractions, merges, and removals of list-embedded headings fail with `ConflictError(Reason.CONSTRAINT)`.
  - Section text edits enforce list-ownership invariants via `Document.check_body_edits` and `crosses_list_item` (checking whether an edit crosses an enclosing list-item boundary). Verify restored content in its parent document because isolated parsing loses outer list context.

### Source coordinates and logical evidence

[Edits](../src/mdrefit/domain/edits.py) use zero-based character offsets and half-open ranges. Line indices start at zero and displayed line numbers at one. A splice applies one batch to a live fragment. [Placement evidence](../src/mdrefit/domain/changes.py) pairs the exact subtree with its sibling slot.

- `Edit` requires `0 <= start <= end <= len(source)` and disjoint ranges (allowing an empty insertion range at EOF).
- `TextSlice` is a temporary view of one occurrence for matching. Its value must equal `source[start:end]` within the fragment. Persist the original fragment and ordered edits once per splice.
- Resolve the owning document, ancestor chain and fragment before locating a range. Check the reviewed source on apply and the exact committed text on undo, including adjacent context or explicit fragment edges. Treat an empty endpoint as a gap between neighbors. Never infer ownership from fuzzy similarity, a nearby offset or guessed indentation.
- Materialize every match for a substitution or link repair before splicing the disjoint ranges. Keep whole-document `ALL` ranges and independent predicates for uniqueness, vacancy and link bindings. A contextual EOF insertion may shift with verified boundaries. An occupied sibling gap fails the strict `left == right` check even at the former EOF.
- Capture each step's restoration gap using the neighbors present at that step. Undo the steps in reverse order on the draft. Check each gap against the reconstructed tree before restoring its section. Reject occupied gaps before publication. [S16](./architecture-scenarios.md#s16-restore-adjacent-sections-in-source-order) shows why adjacent extractions need no special ordering.

### Virtual workspace port and draft

The [workspace port](../src/mdrefit/domain/workspace.py) serves live reads through `FileSystem.workspace`, staged reads through the [draft](../src/mdrefit/domain/draft.py) and saved previews through `ProjectedWorkspace`. `EditWorkspace` adds mutation checks. A lexical read path can be relative to the workspace unless it crosses drives.

A `VfsEntry` exposes the path and kind without retaining live draft nodes. Report byte size only for documents and files. Prefer the staged size, including zero for an empty file. Hide shadowed live entries before probing them.

- `resolve` and `list_children` operate strictly on physical workspace entries (`DIRECTORY`, `DOCUMENT`, `FILE`) with zero Markdown parsing, heading resolution, or frontmatter awareness.
- `list_children` omits `.git` at every depth before converting a child to a virtual path or calling scan callbacks. For other entries it applies `.gitignore` (when `not include_ignored`), any explicit non-blank `include_ignored_glob`, and any `exclude_globs`:
  - Matched ignored candidates from `include_ignored_glob` must still satisfy discovery scope, and live membership is rechecked before apply.
  - Passing `include_ignored=True` exposes all safe non-excluded entries for occupancy/relocation checks or read-only `--no-ignore` queries. Never treat an ignored destination as vacant.
  - An explicitly named non-empty `.gitignore`d `root` on read-only `query` and folder-merge source directories is auto-opted in (still honoring deeper `.gitignore` rules inside that directory and always excluding `.git/`); `root=""` and tracked directories keep full `.gitignore` enforcement. Pass the root only to that traversal, including projected reads. Checking one path must never change a later scan. An excluded directory copy fails with a `.gitignore` diagnostic naming `include_ignored_glob`.
- Discover only the exact filename `.gitignore` in both live and projected directories. Apply its rules and `exclude_globs` before following links. Excluded entries go to `on_excluded`. They never cause an incomplete scan.
- Query and copy read regular files and directories through symlinks and junctions, including external targets during scans. Preserve the requested path and treat hard links as ordinary files. Stop cycles along the current traversal branch. Report unreadable links and cycles in audit diagnostics. A copy must never silently omit a required source.
- Only workspace entries can be changed. Reject mutation through a symlink or junction with `SYMLINK_UNSUPPORTED`. Keep external and linked inputs out of the set of writable backlink owners. Recheck copy inputs on replay. Undo affects the independent copy.
- Scope `IgnoreCache` to one scan. Reuse `igittigitt.IgnoreParser` for the same inherited rules, folding case on Windows. Load ancestors first and each directory's rules before descending so deeper negations take effect. Reject unreadable or invalid UTF-8 ignore files and incomplete trailing escapes in non-comment rules with `StorageError(IO_ERROR)`. Treating the rules as empty could expose excluded files.
- `include_ignored_glob` and `exclude_globs` share one glob dialect: workspace-relative POSIX `/` separators supporting `*`, `**`, `?`, and `[seq]`, case-folded on Windows matching `.gitignore` (`igittigitt`). Blank, leading `/`, drive-prefixed, backslash-separator, `..`-escaping, or malformed patterns raise `InputError(InputErrorCode.INVALID_GLOB)`.
- `read_text` decodes document UTF-8 LF text; `read_bytes` reads raw file bytes within `MAX_FILE_BYTES`. Both raise `StorageError(IO_ERROR)` on missing, unreadable, or directory paths, and `StorageError(FILE_TOO_LARGE)` above `MAX_FILE_BYTES`. `read_text` also raises `StorageError(DECODE_ERROR)` on invalid UTF-8.
- `resolve` checks exact spelling. When a parent permits traversal but denies listing, a read may use the known name accepted by the filesystem. Writes still require verified spelling. `occupied_entry` returns the actual entry reached by the filesystem, including its original spelling. A case-folded string match alone cannot prove occupancy. Reuse directory names within a read pass and check live names again at publication. The `case_insensitive` flag controls glob matching and listing order.
- For names that do not exist yet, use the parent directory's case behavior and a common lowercase comparison for each component. Keep distinct spellings such as `Straße.md` and `STRASSE.md` separate. This estimate guides planning only. On disk, verify the actual spelling and identity and create new entries exclusively.
- `is_same_entry` compares physical identities. Collapse consecutive renames of the same entry. Reject overlapping physical moves, including relocating a directory and independently relocating one of its members. Updates and removals inside the moved directory still apply. Verify subtree membership before publication in either direction. Upper layers never inspect physical paths or file identities.
- Each query root supplies its own immutable `ListingOptions`. Draft and preview listings omit removed or replaced physical children before filtering or reporting diagnostics. Only the projected entry can count as scanned, skipped or excluded. A renamed file takes its kind from the destination suffix. Directories remain directories regardless of their name. Read nested `.gitignore` files from the projection and apply rules to the destination path and kind. Preserve live workspace order.

- An explicit ignored folder opts in at its current address, including after a change of depth. Its own ignore file still filters children. Traverse an excluded parent when the include glob can reach a matching descendant. Yield the parent only when it also qualifies.
- Use surviving relocation destinations for implicit directories. A path used only between two moves disappears from later lookups and listings. Keep the ordered moves for original-address lookup, replay and undo.
- A new file or directory can reuse a removed name. Retain the removal behind that replacement. If the replacement moves away, publish the original deletion and the new contents at their final path. Never rename the old physical entry on behalf of its replacement.

#### Draft ownership

- Select writable link owners before each move, including an inverse move. Keep that selection through repair even when the destination is ignored. Undo also checks every recorded repair. If a previously excluded link is now visible and would need an unreviewed rewrite, refuse undo. Include the source in the original review to cover such links.
- Discover backlinks for subsequent steps using the staged names, file kinds and nested ignore files visible to a query at that step. Keep original paths for reading bytes, verifying identity and undo. Respect explicit operands and each step's own ignore opt-in.
- Match against the selected owner in the same document revision. Recheck counts and anchors against the resulting draft. A retry restores the step's inputs and discards its partial effects while preserving earlier steps. Keep creation evidence with each new physical root. Verify its members against the repaired result and complete donor evidence before accepting the step.

- The draft owns staged visibility, document trees, bytes, formats and receivers created in the current step. Visibility needs only paths and kinds. Compute staged byte sizes for query entries. The engine derives a storage-neutral [batch specification](#physical-storage-and-guarded-publication) from the draft and net changes.
- Isolate each attempt's ordered changes, splices, moves, warnings and replacement count. Preserve placement order even when repairs defer the final evidence. Record the original gap before insertion and the final content, address and neighbors after repair. Only immutable changes survive a successful step.
- Keep each step's input available for verification even after removal. Preserve the format source with staged text or exact bytes. Opening a document for link checks creates no write. Omit net-zero writes by comparing final and original bytes. Retain newly created empty files.

- Use the draft view to list and walk directories. Use query traversal for Markdown children. Bind a selected section with its parent and document for the current revision. Capture placement and restoration gaps from the affected documents and refresh addresses after detaching a section.
- A copy owns an independent tree. Bind links in the donor and map original owners to their clones without rendering and reparsing the document. Exclude read-only inputs from repair targets even when a later step reuses cached documents. For a physical copy, record the created paths after repairs and verify ownership before undo. The copy needs no second copy of the output bytes in history. For external donors, keep links between copied files within the copy and rebase remaining relative links from the new location.
- Read placement and gap neighbors from consistent addresses for each revision. Reuse the receiving document and parent while unchanged. Refresh addresses when section ownership, titles or numbering change.
- `DraftBindings.resolve` looks up edit operands, including headings and blocks inside documents. It returns `None` for an absent leaf when allowed. A missing intermediate heading or an address inside an opaque file raises `ConflictError(Reason.MISSING)`.
- `DraftBindings.read_text` reads a document, rendered section subtree, frontmatter interior or closing definitions. It refuses directories and opaque files.

Single-pass caching assumes no concurrent external mutations during one `prepare`, `apply`, `undo` or `query` pass. Invalidate affected cached entries between steps:

- Reuse the selected documents while membership and visibility are unchanged. Skip anchor verification when no anchor changed. Reuse filesystem observations, directory listings, ignore rules, file reads and parsed documents within the pass. Text equality permits reuse of syntax and decoded metadata. Address maps, anchor owners and resolved targets depend on the current tree and workspace.
- Discard all caches when the pass returns. `FileSystem.publish`'s live pre-replace time-of-check to time-of-use (TOCTOU) checks guard visible writes (see [performance guardrails and hotspot catches](./architecture.md#performance-guardrails-and-hotspot-catches)).

### Reference resolution

Reuse CommonMark tokens for the same source revision. Keep reference labels and definition locations so each normalized label binds to its first definition. Check section moves and copies against definitions travelling with them. Use the same evidence for links and images left behind. Avoid reparsing isolated sections to infer uses from counts.

A [syntactic link](../src/mdrefit/domain/links.py) retains the whole source spelling, the path as written and the raw destination including query and fragment without surrounding angle brackets. Track angle brackets separately. An occurrence binds the link to its document, owner and fragment. The [reference index](../src/mdrefit/domain/references.py) proposes repairs with warnings and post-edit expectations.

| Case | Reference resolution behavior |
| - | - |
| A query evaluates `.backlinks`, `.audit` or `.resolved_links`, directly or through a computed key | Resolve VFS links. Open target documents for slugs only on non-empty `#fragment` targets of `DOCUMENT` entries. |
| Section moves, extractions, merges, removals and heading updates | Discover backlinks for safety checks even if repairs are off. |
| Physical relocation with `repair_links=True` | Discover inbound links and rebase relative links. |
| Literal `Insert` | Preparation and preview inspection discover backlinks only if an existing slug shifts. Before applying a subtree insertion, also check for previously dangling links to the new headings so undo can distinguish them from later links. This check can fail on unreadable Markdown even with repairs off. |
| `copy` | Discover backlinks before copying into an existing document or section. Such a transfer can merge several owners. For a vacant receiver, resolve the operands and their fragment targets without scanning unrelated documents. |
| `Update(FILE_LINK)` | Match destinations lexically (`update(scope="file_link")` has no `repair_links` flag and always rewrites matched destinations) |
| Pure `BODY`/`PROSE`/`@frontmatter.*`, `Fragment.DOCUMENT` splices (whole-document or cross-fragment `Update(ALL)`, document `patch`), section-body `patch`, `repair_links=False` pure relocation | Skip backlink discovery and link target resolution. Omit unrelated pre-existing broken-link warnings. |

Additional reference rules:

- Within-fragment `Update(ALL)` matches can edit a `Fragment.HEADING` and rename its section, triggering a retry with workspace-wide backlink discovery and repair when an anchor slug shifts. By contrast, `Fragment.DOCUMENT` splices (whole-document `Update(ALL)` with `old=None`, cross-fragment `Update(ALL)`, and document `patch`) preserve `heading_key`s and skip workspace-wide backlink scans; `PROSE` performs syntactic link scanning only for exclusion spans.
- Reuse parsed syntax and discover links on demand for each immutable source. Bound inline labels, backticks, destinations and titles to the same Markdown block. A multiline label can continue within a paragraph but cannot cross a heading or fence. Keep offsets relative to the original source.
- Bind reference uses inside image descriptions, including nested images. Explicit file-link edits reuse the step's bindings and target only selected writable owners. Recheck repaired text against the resulting workspace.
- Split destinations into paths, queries and fragments only on demand. Only the workspace can resolve targets. Query and backlink discovery skip link parsing unless the text contains `]:` or `](` followed by a later `)`. Prose still protects code in link-free text and titles across quoted continuation lines.
- Check target existence in the staged workspace on removals, section moves, merges, heading renames, anchor-shifting inserts and extraction undo even when `repair_links=False`.
  - Emits dangling-link warnings on deleted sections, documents, directories, or removed extraction receivers.
  - Rejects silent target switches when deleting one of identical sibling headings would retarget an inbound link to a remaining sibling (`ConflictError(Reason.AMBIGUOUS)`).
- Both safety checks and repairs warn when a section using reference-style links moves or is copied into another document. The definition may remain in the source. See [the split in S02](./architecture-scenarios.md#s02-split-mutually-linked-sections).
- On a document merge, bind links to the donor file itself to the receiving document, or to the explicit destination section. Map links to donor headings by their actual final slugs. After repairs, verify shared definitions for both copies and moves. For moves, collect final heading addresses and slugs once across all consumed donors. Keep each donor's evidence in original heading order, including an empty sequence for a heading-free donor. During undo reverse only the reviewed repairs. A pre-existing link to the receiver must keep its target. A copy keeps inbound links pointing to the original.
- Ordinary links and shared definitions preserve fragment spelling when the decoded slug still matches. When a slug changes, percent-encode its replacement if the original fragment used percent encoding. A link without a fragment gains one when its donor root moves into a section.
- With `repair_links=True`, evaluation also proposes repairs.
  - Plan edits for originals, copies and appended fragments together against the same staged text. Apply those edits once, then verify the result against that proposal. A later evaluation cannot replace its evidence.
  - Computes canonical relative destinations from final addresses, including rebasing missing local links inside moved, copied, or relocated content with warnings while leaving remote URLs and raw HTML tags untouched.
  - Supports titled inline links and angle-bracket destinations, wrapping rebased paths containing spaces or parentheses in `<...>`.
  - Verifies heading-title link edits do not change heading slugs.
- Reject encoded separators before URL decoding. Check the decoded relative path before and after normalization. A parent segment can reach a sibling directory. If the normalized path still escapes the workspace, keep its spelling and report `LinkStatus.EXTERNAL` with `resolved=None` without opening it.
- **Relocation undo.** Restore the exact destination tokens that the move changed, including redundant `./` prefixes, queries and fragments. Retry, undo and reapplication accept label-only edits when the owner address is unchanged and the destination identifies one link in that fragment. Changing a label in a heading can rename its section and invalidate that address. Refuse missing, replaced or ambiguous repairs. Never substitute a link in another section.
- **Previously dangling links.** Record links into a vacant relocation destination and broken fragment links that a new heading in an existing document makes valid. Count occurrences by original owner, fragment and syntax. Undo may restore those broken links unchanged. Additional or changed links still require review. See [S08](./architecture-scenarios.md#s08-relocate-a-directory-with-assets-and-reject-unreviewed-late-links).
- **Section removal.** With `repair_links=True`, remember dangling local links in the removed subtree and the working reference labels it uses. Check each label against its first definition in the document, even outside the section. Verify the actual restored subtree even if sibling numbering changed. Load additional heading targets only for its links and referenced definitions. Before publishing undo, refuse with `UNDO_FILE_CHANGED` if a required definition disappears or a working link would point to a missing file or heading. A repaired definition can follow a moved file. Existing broken links may return unchanged.
- **Late links.** With `repair_links=True`, reject any newly required repair outside the review on apply (`FILE_CHANGED`) or undo (`UNDO_FILE_CHANGED`). This includes new links to relocated files. A file-level link to an empty receiver being deleted needs no rewrite, so [S28](./architecture-scenarios.md#s28-undo-extraction-consistently-with-forward-removal) warns about the dangling link. A late fragment link that must follow a section still blocks undo.

### Operations

The [adapters](./cli-mcp-design.md#selecting-targets-and-ordering) expand each nonempty path list in input order. Each [`Step`](../src/mdrefit/domain/intents.py) pairs one operation with its link repair policy (on by default) and optional ignore glob. Repeat the options, destination and `before` anchor for each source.

Move, remove and update map directly to their operations. Copy uses `Insert` with a source path. Literal insertion uses one destination and a string. Resolve [generated text](#logical-changesets-and-immutable-transactions) before staging. MCP translates [V4A input](#update-examples-and-v4a-translation) into one atomic `Patch`. Each step sees the preceding result. Any failure discards the entire draft.

### Move endpoints

[Move and copy](../src/mdrefit/domain/transfers.py) share endpoint rules. Pin the move kind, resolved destination and ordered donors at review. A newly occupied name must never turn a rename into a merge. Warn once per document or folder merge. Name the source and destination, whether the transfer appends or inserts before a sibling and whether it removes or keeps the source files.

| Source | Destination | Result |
| - | - | - |
| Document, opaque file, or directory | Directory or vacant physical name | Relocate/copy under original basename or target path (rejecting opaque-binary -> `.md` copies) |
| Section | Existing document or section | Transfer, reorder, or copy the subtree at the requested position |
| Section | Directory or vacant Markdown filename | Extract/copy the subtree into a new document (`<dir>/<slug>.md` for an existing directory) |
| Document | Another document or its section | Merge (or merge-copy) the source into the receiver (`move` removes the donor in the same batch) |
| Directory | Document or section | Merge the direct Markdown files in filename order, keeping the originals on copy |
| Frontmatter | Matching-format leaf in an existing document | Adopt the block if absent or merge its keys. Move removes the source block. Copy keeps it. |
| Closing references (`@references`) | Existing document or `@references` leaf | Append closing definitions without retargeting labels (skipping identical targets, rejecting conflicts). Move removes the source block; copy keeps it. |

Validate the source and placement before [skipping a step](#logical-changesets-and-immutable-transactions). Skip a transfer onto the same file, frontmatter or references block and a section move to its current slot. Reject a directory targeting itself, missing sources (`Reason.MISSING`) and endpoint combinations outside the table.

- Transfer handling supplies a `RepairPlan` with the affected documents and source mappings. Trim donor tails before repair. Physical transfers account for captured bytes and record created Markdown from the repaired result so undo verifies exactly what was published. Keep forward separator creation and verification with placement. The merger supplies the mappings used for repairs.
- Preserve both spellings of a case-only rename (`Readme.md` -> `readme.md`). The destination must be vacant or verified as the same entry under new casing. Reject other same-inode aliases (`is_same_entry`), binary merges and occupied generated paths.
- Reject moving a document into its own section, a section into itself or a descendant, or a directory below itself.
- **Physical copies.** A directory copy includes discovered entries only. Ignored children stay behind unless the applicable ignore rules include them. With link repair enabled, a copied document's own `#fragment` links stay local. Links between copied files point to their copies. Rebase relative paths to targets outside the copy so they still reach the originals. Existing links into the source keep pointing there.
- Extraction naming and `ResolvedMove` pinning:
  - Heading slugs approximate GitHub-style anchors: lowercase visible heading text, map spaces to `-`, retain `-`, `_`, and Unicode letters/marks/numbers (`L`/`M`/`N`) while dropping other punctuation, and deduplicate collisions with `-1`, `-2`, and so on.
  - Extracting into an existing directory derives `<slug>.md` from the selected heading's original document slug (including duplicate-heading suffix); reject empty/unsafe slugs and collisions.
  - For missing parent directories, supply an explicit final filename (`tutorials/installation.md`); bare missing directories are rejected.
  - `ResolvedMove.destination.path` pins the final physical path (including any derived filename) for `RELOCATE` and `EXTRACT_SECTION`, and the resolved parent for `MOVE_SECTION`, `MERGE_DOCUMENT`, and `MERGE_DIRECTORY`.
- **Heading placement for move, copy and insert.** This includes extraction and document or folder merges.
  - **File destination without `before`.** Keep incoming heading levels, including skipped levels. This applies to one or many inputs and to new, empty and populated files. Never add a title. Preserve the donor's uniform line endings on single-source extraction or copy to a new file.
  - **Append in order.** Parse the combined Markdown to determine ancestry. For example, an H3 after an H2 belongs to that H2, even across a donor boundary. A paragraph can join the preceding section. Show the resulting paths with `traverse | sections | .path` on the receiving document. For an explicit title, insert it in a separate step.
  - **Named section or `before` sibling.** Each incoming root must become a direct child of the named parent or a direct sibling immediately before the named child, in input order. Keep levels if the placement fits. Otherwise shift each incoming subtree by the smallest uniform offset that satisfies the placement. Preserve gaps within it. Never relevel existing neighbors or change their parent.
  - Verify the rendered tree, including the previous and next siblings. Reject an impossible placement, a shift outside H1-H6 or a structural edit to a list-owned heading with `CONSTRAINT`. Set heading levels before choosing spelling. Preserve Setext between H1 and H2 and use ATX for H3-H6.
  - Cross-document section transfers and merges use the receiver's [heading style](../docs-source/jq/types.yaml) before insertion. Convert incoming H1/H2 only for an unambiguous preference and only when meaning survives. Preserve original spelling for a mixed or absent preference, same-document moves and explicit Markdown input. Leave existing neighbors unchanged. Show conversions in the preview and restore original spelling on undo.
  - A [heading update](#update-scope) explicitly changes the selected heading. It must preserve the hierarchy.
- Merge receivers, drift, and donor frontmatter:
  - `DocumentMerger` selects and validates the full donor list before appending content. Record the ordered donor paths for a folder, even when it contains one eligible file. An individual document already has an explicit source path. `DocumentMerger.merge(..., keep_source: bool)` controls whether donors are kept (copy) or consumed (move).
  - Keep closing definitions separate from the last paragraph, including when a later donor contributes only prose. Preserve a blank line at that boundary so Markdown still recognizes the definitions.
  - Pin the document end for a file append, including empty and multi-root documents. Resolve a `before` sibling once for the whole folder so a matching donor heading cannot replace it. Verify the parent, insertion gap and required shifts before replay.
  - Folder merges expand direct eligible Markdown files (case-insensitive `.md` suffix) in ascending filename order, leaving the folder, subdirectories, ignored files, and assets in place (rejecting an empty folder or a receiver inside the source folder). Bind these same donors before indexing links so relative links resolve from the donor and are rewritten for the receiver. An explicitly named `.gitignore`d source directory auto-opts in its direct Markdown files while still honoring deeper `.gitignore` rules inside it and always excluding `.git/`; non-ignored source folders still exclude `.gitignore`d files unless `include_ignored_glob` matches.
  - Apply one shallow merge to direct frontmatter transfers and document or folder merges, including copies. Adopt an incoming block if absent. Otherwise require matching formats and valid mappings. Preserve receiver-only keys and replace each duplicate with its entire incoming value, including lists and nested mappings. Later donors win in filename order. Show overwritten keys in review. Reject YAML/TOML mismatches before publication.
  - Preserve the receiver's delimiters and unrelated text. Record absence or the prior value of each affected key and its reviewed result. Undo verifies ownership, restores overwritten values and removes owned additions while retaining independent changes. Restore consumed blocks and documents verbatim. To omit metadata from a move, remove the source block in a preceding step. Section transfers omit document metadata.
  - Unlike a physical rename (which carries independent body edits with the file), a document merge consumes the donor completely, so changed donor text invalidates apply. Retry and undo recheck donor absence and refuse to overwrite a recreated donor.
  - On folder-merge undo, validate all owned insertions and affected keys before restoring any donor. Independent edits outside those insertions can survive.

### Update scope

`VfsPath` selects where to edit. Each update takes one `UpdateScope`. To rename a heading and replace its old name in prose, use two steps in one review. Select the renamed heading by its new path in the second step.

| `UpdateScope` | Region | Eligible content |
| - | - | - |
| `ALL` | Document, section subtree, `@frontmatter.*` or `@references` | Includes code and can span headings. Within-fragment matches can edit headings and trigger backlink discovery/repair on a slug shift; `Fragment.DOCUMENT` splices preserve heading keys and skip backlink scans. Preserve list placement and use `HEADING` for explicit renames. Only an explicit metadata path selects raw metadata interior. An explicit `@references` path selects only the closing definitions. |
| `BODY` | Document, section, `@frontmatter.*` or `@references` | Direct text after frontmatter (`Fragment.PREAMBLE` on `Document`) or heading (`Fragment.BODY` on `Section`) before the first child section or end of record. `@frontmatter.*` selects the raw metadata interior. `@references` selects the closing definitions. |
| `HEADING` | Selected section's heading | Title text or H1-H6 level (`parent_level < new_level < min_child_level`). Omit `old` for a plain title in the current style or an explicit ATX/Setext heading (e.g. `"### Setup"`); pass `old` for substring replacement (e.g. `old="Installation"`, `new="Setup"`). |
| `PROSE` | Selected document or section subtree | Body text including visible link labels. Exclude headings, frontmatter, code, link destinations, titles and complete reference definitions, even those with empty destinations. |
| `FILE_LINK` | Document, section subtree or `@references` | Rewrite the path of a matching local destination. Preserve its query string, fragment and link title. An explicit `@references` path limits rewrites to closing definitions. |

Omitting `old` replaces an entire fragment. For `ALL` this requires a document or an explicit frontmatter or references path. For a section, use `BODY` to replace its direct text or `HEADING` to replace the heading. `PROSE` and `FILE_LINK` always require `old`.

Each path uses the same scope, `old`, `new` and match options against the draft left by the preceding step. With context or `unique=True`, require exactly one match at that path. For replacements that change text, warn if `new` already appears in scope. Its presence alone does not block apply.

Scoped and contextual updates must still match the whole reviewed set on apply or reapplication. Partial satisfaction raises `FILE_CHANGED`. [S11](./architecture-scenarios.md#s11-independently-preview-and-undo-changes-in-one-paragraph) shows how changes to distinct terms in one paragraph remain independent.

### Update examples and V4A translation

`UpdateContext` selects one exact occurrence or gap within eligible content. `None` replaces all eligible matches; empty `UpdateContext()` requires exactly one match.

[`parse_v4a`](../src/mdrefit/domain/v4a.py) translates MCP patch text for one target into ordered hunks. Each hunk uses complete LF-terminated lines and advances a cursor independently of `UpdateContext`. Use `update` for frontmatter. [Patch export](#preview-rendering-rules) is a separate CLI output format.

```diff
@@ Windows
@@ PowerShell
-install old
+install new
*** End of File
```

The grammar follows OpenAI Agents SDK `apply_diff.py`. All hunks succeed or fail together.

- **Hunk grammar:** Optional `@@` (unanchored) or `@@ <anchor>` header lines (one or more consecutive anchor headers before a hunk; subsequent hunks require a header), followed by lines prefixed with `" "` (context; an empty line counts as blank context), `"-"` (remove), or `"+"` (add), and an optional trailing `*** End of File`.
- **Normalization and syntax errors:** Normalizes `\r\n` to `\n` and never falls back to whitespace-insensitive matching. Raises `InputError(INVALID_OPERATION)` on empty patches, lone `\r`, git headers (`---`/`+++`), outer envelopes (`*** Begin Patch` / `*** Update File:`), empty hunks, hunks after `*** End of File`, and unsupported directives.
- **Target scope.** A document patch covers its Markdown after frontmatter (`Fragment.DOCUMENT`). A section patch covers its direct body (`Fragment.BODY`). An explicit `@references` patch covers the closing definitions (`Fragment.REFERENCES`).
- **Replay.** Revalidate every direct hunk against its reviewed anchor or line context. For a document patch, check ownership across the entire matched block, including context lines. For example, changing a code fence can turn a literal `# Other` into a heading halfway through a hunk. Reject the entire edit before writing if placement is ambiguous or has changed. Unrelated text outside the reviewed context may change.
- **Anchor and cursor matching:** In the example above, `parse_v4a` records `PatchHunk(..., anchors=("Windows", "PowerShell"), eof=True)`. Locate anchor lines in order from the previous hunk's cursor (never replacing anchors), require the exact old block after them and at the end of the target fragment when `eof=True`, or require a unique match in the remaining search region otherwise.
- **Pure insertions and conflicts:** For an insertion without old lines, an anchor marks the gap immediately after it and EOF marks the final gap. Hunk-not-found or ambiguous placement raises `ConflictError`.

| Old | New | `UpdateContext` | Result |
| - | - | - | - |
| `pip` | `uv` | `UpdateContext(before="Install using ", after=".")` | Change only the unique matching instruction |
| `""` | `"recommended "` | `UpdateContext(before="Install the ", after="package.")` | Insert at the gap in `Install the package.` |
| `"recommended "` | `""` | Same neighbors | Delete the word and its space; keep the gap for undo |
| `pip` | `uv` | `UpdateContext()` | Reject two eligible occurrences |
| `pip` | `uv` | `None` | Replace both occurrences |

`FILE_LINK` parses `old` and `new` as escaped workspace-root file addresses. Match supported local destinations resolving to `old` and preserve relative spelling where possible. Leave remote URLs and code examples untouched. Reject an empty `old` or any `UpdateContext`, including a uniqueness check, with `InputError(INVALID_OPERATION)`. See [adapter matching options](./cli-mcp-design.md#matching-an-update).

For literal replacements with `context=None`, zero matches at any path raise `ConflictError(Reason.MISSING)` during preparation and reject the entire edit. Even when `old` equals `new`, check the target, match and requested uniqueness first. Skip a validated identity substitution or an exact whole-fragment replacement that leaves the fragment unchanged.

### Logical changesets and immutable transactions

Each effective step retains an immutable [`ChangeSet`](../src/mdrefit/domain/changes.py) and a [`ReviewFingerprint`](../src/mdrefit/engine.py). The change set records what the step did. The fingerprint records the inputs that must still match when the step runs again.

| Effect | What retry and undo need |
| - | - |
| `TextChange` | Keep the source fragment, edits and protection spans. Distinguish direct replacements from derived link repairs and separators. Use exact matching for contextual edits, whole fragments, metadata, separators, link destinations and V4A hunks. Scoped replacements can relocate within the reviewed scope. |
| `FrontmatterChange` | Keep the affected top-level keys and both source blocks so unrelated keys can survive. |
| `SubtreeChange` | A move or extraction connects two placements. A removal leaves a gap. Insertion, copy or restoration fills a gap. Save the original slot after detaching a moved section and the donor's final address when needed. |
| `ConsumedDocument` | Record the donor text, receiver and anchor changes so undo can restore the donor independently of the appended text. |
| `Relocation` | Keep the resolved virtual endpoints in execution order. Map them to physical paths only during compilation. |
| `PhysicalChange` | Save removed bytes and directory membership for restoration. For creation, keep a digest to verify ownership before deletion. Inserting into a vacant Markdown file is a physical restoration regardless of content shape. |

Count only direct substitutions in `replacements`. Leave it unset for operations without a replacement count. Keep anchor targets as document and slug pairs before and after the edit. The fingerprint distinguishes a new receiver from an existing empty file, even if a later step consumes it. It also retains generated input queries, relocation membership and byte digests for consumed donors and indexed selections.

The [engine](../src/mdrefit/engine.py) pairs the combined effects with a temporary [`FileBatch`](#physical-storage-and-guarded-publication) in a `CommitCandidate`. Never retain that batch across the review pause. Revalidate before publishing the forward or inverse candidate. Only a verified forward publication supplies the evidence for `ValidatedCommit.commit`.

1. Expand path lists and validate the syntax of every step before planning. Require at least one step. A saved edit cannot supply a step.
2. Stage in order on one `VfsDraft`. Resolve the source, destination and placement before detaching a subtree. Enforce containment, vacancy and match rules against the current draft. Check structure and complete required link checks and repairs before the next step sees the result. A later step may overwrite the same key or move a section just created. Revalidate each intermediate value even when only the last one appears in the file diff.
3. After validation, skip an [identical update](#update-examples-and-v4a-translation), a [transfer onto the same file, metadata block or reference block or current-slot section move](#move-endpoints), or a `remove` whose valid target is already absent. Missing move, copy or update sources, unmatched updates, ambiguity, invalid input, unsafe paths and descendant cycles still fail the entire request. Append `<path> (noop)` for each skipped step in input order to the preparation response only. Exclude these steps and warnings from saved evidence, counts, replay and undo.
4. If every step was skipped, return [`NoopResult`](./query-and-preview.md#skipped-steps) without allocating an ID or registering a review. Otherwise retain one `ReviewedStep` per effective step in execution order. Each change set owns its replacement count, resolved moves, anchor shifts and automatic repairs, even when the next step revisits the same path. Keep target paths fixed and review all effects, including records omitted from the display.
5. Compare the initial state with the final state after repairs. Coalesce physical writes, retaining all predicates needed by surviving effects. A path can be an intermediate destination and then a source. If the compiled batch is empty, return `noop` without an ID or history. Steps that cancel were executed, so do not report them as skipped. Revalidation of an existing review must still match its saved effects. Report identical unresolved references once in first-seen order and preserve other warnings.

**Step scope.** Planning and replay keep the staged tree but start each step with fresh effects and its own ignore selection. Apply that selection before reading inputs or discovering backlinks. A step without an opt-in never inherits one. Reuse listings or reference bindings only while the relevant entries and ignore selection still match. A retry starts from the same step inputs.

**Indexed headings.** Bind each occurrence to its physical document in that step. A folder named `# Notes` or `@references` remains a directory. Pin the full extraction destination for vacancy checks. At retry and undo, trace surviving documents through later renames to the committed file before comparing its digest. Keep that digest even if intermediate text edits cancel and only a rename or another file changes on disk. Reject revision drift before selecting an indexed sibling. A deleted file or a replacement at a reused name cannot supply proof for the original.

**Generated input.** Resolve query-valued insert and update inputs at the step boundary. Selected copy is an insert with its source as the query root. Query the current draft through a read-only workspace view. Compile repeated expressions once per pass, evaluate against each step's current data and compile the publication batch only after staging. Follow the [generated string rules](./query-and-preview.md#generate-a-contents-list). Retain the resolved step and put its query in the review fingerprint. Regenerate on forward inspection, apply and reapply. Reject differing output before publication. Undo uses saved effects.

**Text evidence.** Each `TextChange` owns one ordered batch of non-overlapping edits in a fragment's input coordinates. Derive the result and occurrence offsets from the original text and edits. Keep protection spans once per side. Count individual substitutions and link repairs, even when they share one record. A missing `derived_kind` denotes a direct edit. Preserve separate records for sequential revisions, including appends followed by repairs.

**Placement.** Retry and undo verify the placed subtree's source and order. Unrelated insertions may separate it from its recorded neighbors. Check each surviving neighbor against its expected side, subject to the indexed heading checks above. Restoring a section to its [original gap](#source-coordinates-and-logical-evidence) is stricter. Each recorded boundary must resolve and the gap must be vacant.

| Matches for an unindexed neighbor in the same parent | Order check |
| - | - |
| None | No order constraint from this neighbor |
| All on the expected side, including duplicates | Pass |
| All on the opposite side | Reject with `Reason.MODIFIED` |
| On both sides | Reject with `Reason.AMBIGUOUS` |

**Implementation note.** The draft tracks each placed section once with its ledger entry and optional donor parent. Retry and undo include indexed neighbors from `after.paths()`. A text splice records its input address and immediate result (`final_owner`). If later changes in the step shift sibling numbering or rename a parent, record the address after link repairs as `retry_owner`. Undo visits intermediate addresses in reverse order. A relocation binds its repairs at the final addresses.

**Append evidence.** Keep owned ranges disjoint. Use `TextChange` for prose appended to an existing receiver. A section placed in this step already owns its final text, including later donor prose and repaired links. Record that text only in its `SubtreeChange` and retain the original and placed heading levels. Undo nested placements in reverse order. Track independent separators and changed metadata keys separately. A move records one `ConsumedDocument` per donor with the original text, receiving path and moved anchors. A copy needs only the receiver changes and source checks. [S03](./architecture-scenarios.md#s03-merge-sections-with-duplicate-titles) works with zero headings.

**Merge evidence.** `FrontmatterChange` keeps the affected keys and their source blocks. Locate each key even if an unrelated edit moved it. Check its presence, value and nested types before retry or undo. An absent key differs from a YAML null, and `true`, `1` and `1.0` are distinct. Refuse to overwrite or remove independently reformatted TOML arrays within an affected key. Compare comments by key so moving a comment onto a key cannot silently lose it during undo.

Restore the other side's value or absence. Retain unrelated keys and comments, including additions to a block the edit created. Remove that block only if it has no independent content. Refuse ambiguous ownership, incompatible formats, a changed owned value or restoration that would lose a new comment. Restore a consumed source block verbatim.

**Reversal.** Retry and undo share occurrence matching, including protection, contextual constraints and link destinations. Replay changes from last to first against the reconstructed tree. Undoing a removal followed by a merge first restores the consumed document without metadata, then restores its removed block. Only the final inverse reaches storage.

**Independent undo.** Undo preview and execution check later active commits in the same workspace in application order. Refuse reversal before any write or history change if a later edit makes ownership or placement uncertain. Report the newest blocker, affected path and next action (`Undo <id> first, then retry.`). The engine rejects missing history required for structural or container checks with `ConflictError(Reason.MODIFIED)`.

| Later change | Effect on undo |
| - | - |
| Independent prose, append or change under an unrelated parent | Allow if ownership, content and placement still match |
| Insert `Middle` before `Ref` after moving `Ref` into an existing `Guide` section | Allow undoing the move first. The insertion is beside `Ref`. |
| Add a sibling to a document created by extracting `Ref` | Block undo of the extraction because it would remove the new document |
| Insert or copy inside a subtree that undo would remove | Block until the dependent change is undone |
| Move or remove a section in the same sibling list | Block even if the remaining neighbors appear unchanged |
| Change an enclosing address or overlap a changed container | Block when the original placement or ownership depends on it |

**Implementation note.** [Structural conflict detection](../src/mdrefit/domain/restore.py) compares sibling-list parents, placed paths and changed containers across all steps and both endpoints. It ignores occurrence numbers for overlap while retaining exact identity checks. Containers include relocations, physical changes, consumed documents and receivers, heading or document splices and moved or removed subtrees. Pass later history explicitly so unavailable history cannot look empty. Edits with no structural or container effects skip decoding later history.

Reversal also needs vacant intermediate names. If a copy to `b.md` followed by a move to `c.md` leaves only `c.md` on disk, a new, independent `b.md` blocks undo. Return `UNDO_FILE_CHANGED` before writing. Hiding the new file would change how links resolve during the inverse move.

For a physical move, bind all repaired fragments at their final step addresses before any heading changes. Verify the destinations together, reverse their splices, then relocate the entry back. Check unchanged links for target changes in both directions, including relative links inside the moved tree. Keep the metadata-only path when repairs are disabled, still marking any empty created directories for cleanup without scanning workspace links.

**Transaction states.** Only a validated edit may be recorded as committed. Only a committed edit can prepare an inverse. The backend enforces [publication order](#publication-guard) under the workspace lock because types alone cannot prove where evidence came from.

**Implementation note.** `ValidatedCommit` and `CommittedTransaction` represent these stages. Pending and undone edits share the immutable forward record. Row status distinguishes them without a separate replay flag.

#### Live input checks

After the [store checks](#store-lifecycle-edge-case-matrix), validate against live input in step order. A conflict invalidates the entire candidate.

- **Pending or undone inspection and apply.** Replay each fingerprint against its step's input, including a donor modified earlier in the draft. Check effects, context and match counts. A mismatch preserves the row and requires a new review. Compile one guarded batch after all steps pass. Apply takes file and line counts from the revalidated candidate and replacement counts and operation warnings from the applied effects. It commits fresh physical evidence under the same ID.
- **Committed content and retry.** Verify post-images without publishing. Reverse later steps in the draft to check earlier results. Stop before restoring the first step's gap. Committed change inspection and undo both prepare the inverse and require every gap.
- **Three-way merge.** Verify identity and predicates first. If live equals base, take proposed. If proposed equals base, keep live. Equality alone cannot authorize removing a donor or overwriting an occupied destination.
- **Drift.** Never overwrite a surviving file with its preview copy. After drift, an occurrence number alone cannot distinguish identical siblings. If a new identical `Notes` appears before a recorded `Notes[2]`, refuse removal unless independent evidence (`GapEvidence`, `ReviewFingerprint.ambiguous_base` or `TextSlice`) proves ownership.

| Live observation | Decision |
| - | - |
| Required file or section missing | Reject (`FILE_CHANGED` / `UNDO_FILE_CHANGED` with `Reason.MISSING`). Never search for a replacement. |
| Destination expected absent now occupied | Reject (`Reason.OCCUPIED`) before overwriting. |
| Reviewed content, ownership, placement or link evidence changed | Reject (`FILE_CHANGED` / `UNDO_FILE_CHANGED` with `Reason.MODIFIED`). |
| Relevant ownership and predicates unchanged | Reuse reviewed selections and compile the validated candidate from live input. |
| Unrelated content changed in the same file | Verify affected evidence and reconstruct the edit against live text, preserving independent edits. |

### Physical storage and guarded publication

[`BatchSpec`](../src/mdrefit/storage/batch.py) adds one translation step between the engine and [batch compilation](../src/mdrefit/storage/compilation.py) so storage needs no dependency on logical `Change` types. Use virtual paths for writes, format donors, raw restores, removals with optional digests, ordered relocations, directory changes, cleanup and absence guards. A `WriteOrderSpec` gives the receiver priority over its donor, subject to the publication rules below.

**Publication order.** [`FileBatch`](../src/mdrefit/storage/batch.py) fixes the order of file writes, directory changes and moves before registration. Store case-exact relative `PurePosixPath` values and join them to the canonical disk root only for filesystem access. See the [size and undo limits](#file-size-and-undo-limits) before capturing content.

| Stage | Required evidence |
| - | - |
| Observe | An [`FsEntry`](../src/mdrefit/storage/batch.py) records spelling, identity and kind. A live [`FileRevision`](../src/mdrefit/storage/workspace.py) adds bytes and permissions. A timestamp change alone does not invalidate a publication with identical identity, bytes and mode. |
| Publish | Distinguish a missing file from an empty one. Keep the original [format](../src/mdrefit/domain/text.py) for a deletion and the written format otherwise. Verify move membership and refresh identities for rewritten members. |
| Retain | Treat `PhysicalEvidence` as opaque above storage. Its frozen revision map holds `FsEntry`, `FileGuard` or verified absence. Replace live file bytes with identity, digest and mode, including guards for indexed survivors without a byte write. Keep created directory identities separately. |
| Verify undo | Group committed replacements by vacated source once with `PhysicalEvidence.replacements(path_key=...)`. Check each move against its own group. Respect case-only renames and exclude paths under that move's destination from its replacements. Only verified, still-owned directories qualify for cleanup. |

[Preview projection](../src/mdrefit/domain/changes.py) exposes virtual file and directory changes. Each file side carries text, a binary byte count or neither for absence. A zero-byte file is still present.

Open a fresh [filesystem pass](../src/mdrefit/storage/filesystem.py) for every operation that reads current disk state. Use that pass for [evidence checks](../src/mdrefit/storage/evidence.py).

Global state directory, path safety, and OS kernel locks:

- No `.mdrefit/` folder, `.gitignore`, or lock file is created inside user workspaces, and workspaces do not reserve `.mdrefit/`. Global runtime state lives under `~/.mdrefit/` (overridable via `MDREFIT_STATE_DIR`).
- Windows reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`--`COM9`, `LPT1`--`LPT9`) and trailing dots/spaces raise `StorageError(PATH_RESERVED)`. Write paths outside the workspace raise `StorageError(PATH_OUTSIDE_WORKSPACE)`. Queries and copy sources can read outside the workspace.
- [Workspace locks](../src/mdrefit/storage/locks.py) and SQLite use the [same key](../src/mdrefit/storage/roots.py) for a resolved root, normalized for case on Windows. Resolve the root once when constructing the lock and check it again on acquisition. A zero timeout tries once.
- `WorkspaceLock(root, timeout=5.0)` acquires an OS lock at `~/.mdrefit/locks/<sha256(canonical_workspace)>.lock` via `filelock`. Poll for cancellation while waiting and raise `TransactionError(WORKSPACE_BUSY)` on timeout. The OS releases locks on process exit. Never unlink the empty lock files during GC because another process can still hold the old file open.
- [`FileSystem`](../src/mdrefit/storage/filesystem.py) shares observations across views and compilation within a pass. Ignore rules belong to each view. A test `Snapshot` infers parents and preserves spelling. Publishing to it raises `RuntimeError`.
- Both live and retained inventories distinguish an unobserved path (missing key) from verified absence (`None`).
- Raw and text reads share a revision within one session. Decode only on demand. A cached revision never replaces the live check before writing.

**Encoding and line endings.** Detect BOM and newline style independently. Interpret CRLF as one break, then normalize remaining CR in mixed text to LF.

- Decode UTF-8 before interpreting line endings. Invalid bytes raise `DECODE_ERROR`. Decoded reads reject uniform bare CR with `UNSUPPORTED_LINE_ENDINGS`. Metadata queries and unchanged relocations need no decoding.
- Normalize CRLF and mixed endings to LF in literal and generated Markdown, matches and context. Reject uniform bare CR with `INVALID_OPERATION`. Ignore an initial UTF-8 BOM on inserted Markdown and on replacement text at the beginning of a file. Keep embedded U+FEFF characters. If an edit leaves U+FEFF as the first character of the document text, reject it before publication because rereading would treat that character as a BOM. Preserve unrelated whitespace and hard breaks.
- Keep the receiver's format on merge and the source's uniform format on relocation or single-donor extraction or copy into a vacant `.md` file. Preserve the uniform format of surviving files. A path vacated earlier in the draft counts as vacant. New files otherwise use UTF-8 with LF and no BOM. Preserve the final newline state independently.
- Preserve bytes for unchanged moves, copies and cancelled edits. For an actual rewrite, including automatic link repair, convert mixed endings to LF. Warn once per affected path, including a new copy that needs a rewrite. A new file replacing a removed one starts with its own content and does not convert the removed file. Persist approved paths and refuse a newly required conversion with `FILE_CHANGED` before publication. Projected bytes and patches must match publication.
- Undo keeps LF on surviving normalized documents. If an external change introduces mixed endings before undo, refuse the unreviewed conversion with `UNDO_FILE_CHANGED`. Pin reapplication to the exact LF bytes that undo restores. Follow those bytes through moves and copies so later indexed edits, removals and merges can verify their inputs.
- Restore removed files and consumed mixed merge donors byte for byte. If an earlier step edited the file, the removal captures its intermediate LF text. Charge the original mixed bytes to the undo budget too and use them only after reversing those earlier edits. Failed publication restores the original bytes.
- Flush and close normally without `fsync`.

`Remove(directory)` and `Move(directory)` symlink and `.gitignore` checks:

- `Remove(directory)` enumerates with `ListingOptions(include_ignored=True, links="reject")` **before** `.gitignore` / `include_ignored_glob` refusal, byte capture, or size-cap checks. Even ignored symlinks or junctions fail with `StorageError(SYMLINK_UNSUPPORTED)` (CLI exit `1`).
- `.gitignore` refusal raises `ConflictError(Reason.CONSTRAINT)` naming ignored entries unless `include_ignored_glob` matches them. For `Remove(ignored_dir)`, the glob must match the directory or all entries inside it.
- `Move(directory)` relocates `.gitignore`d `.md` members opaquely without opening or rebasing them unless `include_ignored_glob` matches, emitting the ignored-files preview warning when skipped under `repair_links=True`.
- When `repair_links=True` and an edit explicitly targets an ignored operand without `include_ignored_glob`, warn that link repair skipped ignored files.

Batch compilation and verification:

- [Batch compilation](../src/mdrefit/storage/compilation.py) produces at most one net file change per path. Pure renames need none. Undo includes cleanup of directories created by the edit, even when cleanup is the only work left. Inverse relocations must reverse the committed endpoints.
- Collapse consecutive renames and check the whole group for occupied or overlapping paths. Reuse verified endpoints. Include ignored files and empty directories in both the recorded inventory and verification. Recheck the live tree immediately before renaming.
- Removing a moved file or directory cancels its rename and deletes the original tree. Another move can reuse the vacant name. If two files pass through the same pair of names, cancel only the steps taken by the removed file. Undo restores the deleted bytes separately from reversing the surviving move. Reject any remaining duplicate destination with `CONSTRAINT` before registration. Never move files added independently below a created directory during undo. Preserve them in place or refuse before publication.
- A later deletion cannot legitimize overlapping moves into or out of a relocated directory. Copies and inserts may change its contents. When deleting the tree, discard staged directory creations and retain only explicit or originally present directories for restoration. Implicit parents exist only while their children need them. Removing a directory and inserting a child under it retains the required parent directories. The removed children stay absent unless recreated.
- Each forward physical rename needs a vacant destination, a spelling change of the same entry or a differently spelled occupant scheduled for removal first. Reject an exact occupied destination before registration. An inverse rename may target a verified replacement created in that same edit. Check the replacement and the archive against the committed evidence.
- Resolve preimages by physical origin for rewritten and removed files. Reuse an exact revision or read one. Establish vacancy for creations. A name-only observation cannot establish an absent file. Keep pure moves free of content reads. Share physical observations across projections and isolate ignore decisions per view. Collect final guards after format reads. Undo uses the committed format for deleted files and for CRLF files that lost their last newline. Respect an explicit current line ending on surviving files.
- Storage verifies every write, relocation and directory change and returns compact physical evidence. Keep verified file transitions, rename identities and completed actions available in memory through rollback. Record each successful write as it happens, including a deletion that vacates a replacement. Reverse only proven effects, including an interrupted rename whose completion can be verified. Compensation must never count as a new forward action.
- For pending and undone edits, the engine checks each consumed donor and ambiguous selection against the input bytes for that step. This includes changes staged earlier in the edit. Only storage checks the exact bytes of committed replacements at vacated move sources.
- Every committed edit requires physical evidence. Skip persistence for no-op edits.
- When verifying an applied edit or preparing undo, storage checks absent paths, created directories and relocation inventories. Limit cleanup to verified directories. A missing directory needs no cleanup. A replaced directory blocks reversal.
- Match inverse moves by exact endpoints. For a single regular file whose original path was vacated, retry and undo follow the file currently at the destination, even after an atomic save. Recheck the file kind, original vacancy and link repairs. Never follow a later edit to another path. A move that also replaced the original entry and a directory move still require the committed inventory and identities.
- Capture current identities when compiling the inverse. Recheck them at publication and during rollback. Interleaved chains can finish in a different order during undo. Publication still observes the physical dependencies.

Ordered publication, Windows mechanics, and compensation:

- Preserve file permissions and Windows writability; publish via staged files using atomic replacement (with non-clobber create fallback for new files). Distinguish a pre-creation collision from a failure after creation succeeded: once creation takes effect (whether via hard link or exclusive open), missing ownership evidence (such as a failed descriptor `fstat` or write-offset probe) or a subsequent replacement cannot establish a pre-creation foreign collision, must leave unverified bytes untouched, and must fail with `EDIT_INCOMPLETE` (retaining `uncertain_paths` and `busy=1`). If exclusive creation fails during a write, remove the partial file only when identity and contents still match what this write produced. Preserve uncertain results for inspection.
- Compile one publication order for disk and the [snapshot test helper](../tests/backend/support.py). Write receivers before donors where possible. Ignore self-dependencies and relax reciprocal ordering only for swaps between surviving in-place rewrites. Compensate a failed swap from the verified preimages. Always enforce parent creation, child removal, relocation and name reuse constraints. Reject remaining cycles during planning.
- On undo, clear verified replacements before inverse renames. An owned directory that blocks a restored spelling must be empty after scheduled deletions and moves out. Inspect all direct names, including ignored entries and links, without following them. A foreign child blocks undo before publication. Other owned directories still receive best-effort cleanup.
- After rollback, a removed spelling may resolve to the original entry under a different spelling. Accept that lookup only when the observed entry matches the verified restoration or the original guarded identity. A foreign occupant still makes recovery uncertain.
- Pre-replace TOCTOU checks verify expected identity and bytes before writing, and each published file is verified immediately after replacement. Only redundant post-batch re-reads of unrelated non-deleted files are omitted.
- For case-only renames, record the destination and omit the separate source absence key. Verify the destination inventory and reject any new occupant at the old name unless the lookup returns the renamed entry itself.
- Record a successful directory removal before checking the vacated name. If another writer reuses it, preserve their entry. If a directory was created but its identity cannot be established, leave it in place. Both cases require `EDIT_INCOMPLETE` with the affected path.
- Record visible effects before honoring cancellation. Finish recording success and committing store state before delivering deferred cancellation.
- Record each completed rename immediately. Keep an attempted rename separate until the session knows whether it took effect. Reverse completed steps on `Exception`, `KeyboardInterrupt` or `anyio` cancellation, retaining the original exception with cleanup diagnostics on failure.
- Before reversing a directory rename, remove any still-owned empty parents created inside the moved tree. Verify the original member set with the current identities of entries restored by compensation. A recreated directory has a fresh identity. A file created and then removed by the edit is absent. Never adopt unexpected children from a live directory scan.
- Raise `CommitError` only when compensation proves the prior state; raise `TransactionError(EDIT_INCOMPLETE, uncertain_paths=...)` whenever ownership or restoration is uncertain.
- Skip replaced or populated parents during directory cleanup and report cleanup issues as `cleanup_warnings` without failing an already-verified commit.

#### File size and undo limits

**Per file.** Budget about 5 MiB (`MAX_FILE_BYTES`) for reads, text rewrites and files captured for removal. Use file metadata or the length of bytes already available. Avoid extra serialization to estimate storage overhead. Larger files can still be listed by metadata or relocated unchanged. Warn on oversized relocations using known metadata. Independently verify the opened file's identity and size and reject a short or growing read.

**Per edit.** All steps share an approximate 20 MiB undo budget (`MAX_UNDO_PAYLOAD_BYTES`). Count retained operation inputs, including generated queries, along with restoration data and link evidence. Include removed bytes and original mixed endings needed for restoration. Count shared text fragments and frontmatter sources once across the edit. Created files need ownership evidence. Avoid retaining or charging their output bytes again solely for undo. Use available sizes without an extra serialization pass.

See the [transaction estimate](../src/mdrefit/engine.py), [operation inputs](../src/mdrefit/domain/intents.py) and [change accounting](../src/mdrefit/domain/changes.py) for the current field breakdown.

Exceeding either limit during preparation raises `StorageError(FILE_TOO_LARGE)` before registration. If live changes push the edit over budget during apply, the same error leaves the pending or undone edit intact. See [S30](./architecture-scenarios.md#s30-remove-vfs-entries-in-order) for a removal that fits only as separate edits.

### Orchestration, stores, and preview

The [backend](../src/mdrefit/backend.py) holds `WorkspaceLock` throughout each prepare, edit-root query, apply or undo pass. Release it before returning for review. Live path queries use neither the lock nor `state.db`. Both adapters use `Backend.for_workspace` for retained edits.

Keep [workspace inputs](./cli-mcp-design.md#workspace-resolution) as text until storage checks them and the selected root as a `Path` until display. MCP collects inputs on the event loop, resolves them once in a worker and opens only the resources needed. The CLI has no client or scope.

Apply and undo return compact results. Count each file once, with moves taking precedence. A verified retry reports zero file changes. Include replacement counts for apply, verified retry and published undo when applicable. Combine operation and cleanup warnings. MCP marks both tools `idempotent_hint=False` because registration and collection can change relative references.

#### SQLite storage

The [SQLite store](../src/mdrefit/persistence/store.py) uses `state.db` in the [global state directory](#physical-storage-and-guarded-publication). Reuse the backend's lock only while held for the matching canonical root. Probe other locks without waiting during schema checks and collection. The caller releases its own lock.

- Require SQLite 3.46+ for JSONB and `json_pretty`. Use WAL, a 5000 ms busy timeout and foreign keys on every connection. Keep write transactions short and outside workspace filesystem I/O.
- Eight hexadecimal digits give $2^{32}$ edit IDs across all retained workspaces. Retry only an `edit_id` primary-key collision. Exhaustion raises `STORE_ERROR`.
- Initialize both UTC timestamps together. Update rows in place and advance `updated_at` only on a successful status transition. List every retained row newest first by `created_at DESC, rowid DESC`, including undone, busy and incomplete edits. A status change cannot redirect `undo -1`. Registration and GC can change positions, and [compaction](https://www.sqlite.org/lang_vacuum.html) can change row IDs. Use full IDs after collection.
- Store complete forward line counts (`+<added> -<removed>`) separately for status without decoding the payload. Register reviewed totals and replace them with actual counts atomically with the payload on commit or reapplication. The read-only `transactions_readable` view shows local times and expanded JSON in history order.
- A crash can leave `uncertain_paths` empty even for an [incomplete edit](../docs/src/content/docs/concepts/safety-and-transactions.md#incomplete-edits). Inspect every involved file before clearing diagnostics in that case.

Lookups leave history unchanged.

- `TransactionStore.list_records` returns ordered metadata without probing locks or exposing batches and guards. Status and reference lookup share this order. Row methods require full IDs and reject malformed values with `InputError(INVALID_OPERATION)` before matching both `edit_id` and `workspace_root`.
- `require()` and `get_if_present()` read every retained age without refreshing timestamps. Both raise `StorageError(STORE_ERROR)` on corrupt rows or SQLite failures. Under the workspace lock, `busy=1` means the previous publication did not complete cleanly. Raise `TransactionError(EDIT_INCOMPLETE)` with any recorded `uncertain_paths` before using its payload.
- `require()` reads status and payload in one snapshot so a concurrent GC cannot change the status seen by an in-flight query. Undo preview (`require_for_query`) and committed undo (`load_for_undo`) read the target edit and any required later active committed edits inside a single SQLite `BEGIN` snapshot, failing closed with `STORE_ERROR` on missing or corrupt `applied_seq` or corrupt later payloads. When the target needs later history, refuse with `EDIT_INCOMPLETE` before decoding payloads if any other row in that workspace is `busy=1` with `applied_seq IS NULL` or `applied_seq` greater than the target's sequence. A workspace miss raises `TransactionError(EDIT_EXPIRED)`. On the same miss, `get_if_present(edit_id)` performs a single PK lookup, raising `TransactionError(EDIT_EXPIRED, "Transaction belongs to another workspace")` if the ID exists elsewhere and returning `None` only when genuinely absent.
- Only `Backend.list_records` for [status output](./cli-mcp-design.md#status-output) derives `incomplete`. For each flagged workspace, try its lock once without waiting. If acquired, recheck the flag in a fresh read snapshot while holding the lock. A still-flagged row has `incomplete=True`. On contention keep `incomplete=False`.

**Payload validation.** The [tagged codec](../src/mdrefit/persistence/codec.py) stores UTF-8 text in JSONB. Intern each source fragment once per record. Keep only binary `RemovedFile.raw` in `payload_blobs`, keyed by edit and zero-based ordinal with cascading deletion. Both count toward the [undo budget](#file-size-and-undo-limits).

- Pending and undone rows encode `PendingTransaction`. Committed rows encode `CommittedTransaction` with applied effects and physical evidence for the entire batch. Keep original fingerprints in both. Replace live revision bytes with size and SHA-256 digest. Omit the forward `FileBatch`.
- Decode a nonempty ordered sequence of complete `ReviewedStep` records. Validate status, types, fields, step options, ignore globs, patch invariants, edit order, bounds and protection spans. Check path syntax and containment. Copy sources and generated inputs may be external. Writes and physical changes must be workspace-relative.
- Reject corrupt rows with `STORE_ERROR` before replay, including duplicate decoded keys, nonbinary blobs and gaps in blob ordinals. Never renumber surviving blobs.

#### History retention and garbage collection

- Only automatic or manual GC removes history during normal operation. Every row remains visible until collection, and every non-busy edit remains usable subject to live checks. Undo retains the content of even a never-applied preview.
- Registering an edit can collect old history in its workspace. Defer cleanup when the store is busy. The default age is one day since `updated_at`. Setting `ttl=None` disables automatic age-based collection.
- Target about 1 GiB of retained history across all workspaces. SQLite can reuse freed pages, so database file size alone cannot justify pruning. Under pressure, collect age-eligible edits first, then the least recently updated edits needed to meet the target. Warn when removing recent edits.
- In every GC path (age-based, size-pressure, opportunistic, and manual `gc`), collect committed rows strictly oldest application order (`applied_seq ASC`) per workspace, stopping at the first protected or ineligible row (age-protected under age GC, or `busy=1` when the workspace lock is unavailable). Under size pressure, propagate effective recency and timestamp forward along each workspace's committed chain so a later committed edit is never evicted while an earlier committed edit remains, while counting true per-row recency for warnings. Pending and undone rows remain independently collectible.
- Allow temporary overshoot when publication locks prevent collection. The target requires no hard write limit, per-edit byte counter, background worker or automatic compaction.
- Manual `mdrefit gc` uses the age threshold in the current workspace unless `--all` selects all workspaces. Only manual GC may compact SQLite (`VACUUM` via `compact=True`). Use `mdrefit gc --older-than 0s` to remove all eligible history in the current workspace immediately. Collection removes evidence and never reverses partial workspace changes.
- `Backend.sweep_expired(...)` rejects `older_than < timedelta(0)` with `InputError(INVALID_OPERATION)`; `older_than == timedelta(0)` sweeps immediately.
- Incomplete edits follow the same retention rules. Recheck scope, eligibility, order and publication state before deletion in a short write transaction. Unflagged rows need no workspace lock. Protect concurrent publication by deleting a flagged row only while holding its workspace lock through commit. Skip locked workspaces for flagged rows and continue collecting elsewhere. Never wait for a workspace lock inside a SQLite write transaction.

#### Store lifecycle edge-case matrix

**Before dispatch.** Under the workspace lock, use a full ID directly or call `EditRef.resolve` once on the [ordered history](#sqlite-storage) for a prefix or position. Dispatch and respond with that same ID even if collection intervenes. Lock timeout gives `WORKSPACE_BUSY`. An ambiguous prefix raises `ConflictError(Reason.AMBIGUOUS)` without file-change translation. A missing prefix or position raises `EDIT_EXPIRED`.

**Public outcomes for a full ID.** A row in another workspace gives `EDIT_EXPIRED` for all three actions. A local flagged row gives `EDIT_INCOMPLETE` with its recorded paths. These checks take precedence over the stored state.

| Record | Content query | Change query | Apply | Undo |
| - | - | - | - | - |
| Absent globally | `EDIT_EXPIRED` | `EDIT_EXPIRED` | `EDIT_EXPIRED` | `NOOP` |
| Pending | Revalidate and read staged result (`preview`) | Same candidate (`preview`) | Publish and return `APPLIED` | Mark undone and return `UNDONE` |
| Committed | `verify_applied` and read current result (`preview`) | `prepare_undo` and inspect inverse (`undo_preview`) | Verify and return `VERIFIED` | Reverse, retain and return `UNDONE` |
| Undone | Revalidate and read staged result (`preview`) | Same candidate (`preview`) | Reapply and return `APPLIED` | `NOOP` |

**Store operations.** Each single-record method rejects a malformed ID, a foreign workspace or a flagged local record as above. [Listing](#sqlite-storage) includes flagged rows without waiting for a writer.

| Method | Absent globally | Pending | Committed | Undone |
| - | - | - | - | - |
| `require` | `EDIT_EXPIRED` | `PendingTransaction` | `CommittedTransaction` | `PendingTransaction` |
| `get_if_present` | `None` | `PendingTransaction` | `CommittedTransaction` | `PendingTransaction` |
| `begin_undo` | `None` | Mark undone and return `PENDING` | Return `COMMITTED` | Return `UNDONE` |

`begin_undo` checks ownership and incomplete status and returns the previous state in one metadata transaction. Only a pending row changes, advancing `updated_at` and retaining the encoded review and blobs. Already undone and globally absent edits return `NOOP` with zero file counts. Only a committed undo loads the payload and opens a filesystem session. If GC has removed the record before that read, return `NOOP`.

**Collection during committed undo.** [GC](#history-retention-and-garbage-collection) can remove an unflagged record after inverse validation but before [guard entry](#publication-guard). If guard entry raises `EDIT_EXPIRED`, discard the candidate without writing. Recheck that full ID with `get_if_present` under the same workspace lock. Return `NOOP` with zero counts only for global absence. A foreign record still gives `EDIT_EXPIRED`. Never convert an error after publication begins into `NOOP`. See [S22](./architecture-scenarios.md#s22-retry-undo-and-reapply-after-a-restart).

#### Schema reset

The store compares `PRAGMA user_version` with `SCHEMA_VERSION` before using the database.

- Schema 20 adds nullable `applied_seq INTEGER` on `transactions`, constrained `UNIQUE(workspace_root, applied_seq)` and `CHECK ((status = 'committed') = (applied_seq IS NOT NULL))` with positive values. Allocate the next per-workspace sequence atomically on successful apply or reapplication inside `BEGIN IMMEDIATE`; clear it to `NULL` on successful undo. A compensated undo that refreshes identities advances `updated_at` while preserving the existing `applied_seq`. Preview, verified retries, `list_records()`, and `transactions_readable` preserve preparation display order (`created_at DESC, rowid DESC`), and the payload codec is unchanged.
- Schema 19 separates dangling link occurrences from working reference labels in the saved effects. A pending review also records the paths approved for LF conversion. Undo leaves surviving normalized files in LF and deletes new copies. Keep conversion approvals only for copies that reapplication can recreate from a mixed source.
- Reset removes all history across workspaces, including incomplete edits, outstanding previews and undo data. There is no per-row `schema_version` column or migration code.
- On a `PRAGMA user_version` mismatch, identify every distinct workspace with `busy=1`. Reuse held locks and try the remaining locks without waiting before starting a write transaction. If a lock is unavailable, release newly acquired locks and refuse reset with `StorageError(STORE_ERROR)` naming `state.db`.
- Inside `BEGIN IMMEDIATE`, recheck the version and flagged roots. If another process already reset the schema, use it. If any flagged root lacks a held lock, abort the reset. Otherwise hold the locks through commit, drop and recreate the tables, stamp `PRAGMA user_version = SCHEMA_VERSION` and log a warning to `stderr` / Python logging (never MCP `stdout`).

#### Publication guard

`publication(edit_id)` spans publication and recording the outcome.

- Entering runs `UPDATE transactions SET busy = 1 WHERE edit_id = ? AND workspace_root = ? AND busy = 0` inside `BEGIN IMMEDIATE` and verifies `rowcount == 1` before any workspace write. It raises `EDIT_EXPIRED` if GC removed the row or `EDIT_INCOMPLETE` if already `busy=1`.
- Immediately after `publish()` succeeds (still inside deferred signal handling covering `publish()` through completion), `Backend` calls `guard.mark_published()`.
- After reversing workspace files, construct a `PendingTransaction` from the committed steps, applied effects and original fingerprints. Drop stale physical evidence. Undo can succeed even when a fresh forward plan would fail or pick up extra matches.
- `guard.complete_commit(committed)` sets `committed` and `guard.complete_undo(pending)` sets `undone`. Each atomically replaces the payload and associated blobs in the same row, advances `updated_at`, clears `busy` and verifies `rowcount == 1`.
- If undo fails and compensation recreates owned entries, keep the edit committed. Record only the new identities verified during restoration by calling `guard.mark_published()` and `guard.complete_commit(refreshed)` on the same guard with the original review. Report the compensated write failure. Retrying undo must still check the restored tree. Failure to save the refreshed evidence leaves the edit incomplete.
- Exiting on verified non-destructive failure (`CommitError`, `StorageError`, `FILE_CHANGED`, `UNDO_FILE_CHANGED`) or cancellation sets `busy=0` **only while `not published`**.
- Exiting on `EDIT_INCOMPLETE` persists `err.uncertain_paths` into `transactions.uncertain_paths` when SQLite is writable and leaves `busy=1` persisted. Any error or cancellation after `mark_published()` also leaves `busy=1` persisted and raises `EDIT_INCOMPLETE`.

### Preview rendering rules

Preparation and later review share [one edit object](./query-and-preview.md#preview-and-diff-formats). The same selector on an unchanged forward review yields the same data. See [output formats](../docs/src/content/docs/reference/output-formats.md) for rendering and stream routing.

- Validate syntax and bounds before registration. Plan once. Failed or net-zero plans leave no row or workspace writes. If selection or paging fails after registration, return the retained full ID so callers can narrow the query. MCP limits skipped-step warning examples to five. CLI keeps all.
- Choose direction from the [lifecycle matrix](#store-lifecycle-edge-case-matrix). Use `ValidatedUndo.inverse` for committed change reviews. Inspection never registers an edit, writes files, changes status or refreshes `updated_at`.
- Render virtual `BatchPreview` and `FilePreview` descriptors without importing physical paths or storage. Pair relocations with repairs. Derive operation notes from the reviewed step and fingerprint, distinguishing direct copies from generated text and retaining the query origin (`.` for the workspace root).
- Name both endpoints and distinguish renames, moves into directories and merges. Report donor removal, overwritten keys and heading shifts. Attribute separators, notes and repairs to the longest matching physical file prefix at each step, including intermediate names. A directory can be named `# Notes` or `@references`.
- Expand `FsMove.members` into file pairs and empty leaf directory pairs. Omit implied parents and mark both directory endpoints with trailing slashes. Exclude directories from file counts.
- Keep the full ID, direction and warnings across pages. Count lines before clipping. Preparation totals cover the edit. CLI text totals cover displayed rows and mark partial pages `Shown`. Warn about hidden changes and return `next_skip`. [Excerpt omissions](./query-and-preview.md#trimmed-and-full-diffs) are independent of paging.
- Parsing and excerpts use normalized text. Complete diffs preserve absolute hunk positions, relocations and missing final newlines. Use compiled byte images for complete patches. Whole-file `raw` uses the staged after-image or reads the corresponding live source for unchanged or purely relocated files. Preserve BOM and line endings.
- [CLI patch export](./query-and-preview.md#exporting-patches-and-raw-content) implies `diff` and requires the entire edit. Before emitting bytes reject clipping, partial selection, binary changes including NUL, explicit directory effects and moves with empty leaves. Directories implied by file moves need no extra operation. Keep diagnostics on stderr. Applying the patch to its base must reproduce the result byte for byte in either direction.

### Read-only VFS query layer

[`query_vfs`](../src/mdrefit/query.py) reads only through `VirtualWorkspace`. Only the backend handles history. Follow the [query root rules](./query-and-preview.md#views-and-scope) to select a review or any node in its projected workspace, including unaffected paths. Deleted entries and old names remain visible through `.changes`.

- Live queries read the ordinary workspace. For pending or undone edits, overlay the revalidated batch on current files, including directory membership and both ends of moves. For committed content verify applied effects and read live files even if an occupied restoration gap prevents undo. Never persist a workspace copy or expose a mutable draft.
- Use the same discovery, ignore, skip and size checks for all views. Read heading ranges from a source snapshot without building mutable document trees.
- Validate exclusions, limits, patch restrictions and excerpt size before reading. Patch export rejects every paging option, including `max_page_bytes`, before preparing or loading an edit. Compile the selector once with its bindings. Give jq one object with arrays for children or changes. Page emitted values after jq, preserving order, duplicates and errors. A selected array counts as one value. Budget the compact UTF-8 JSON items array.
- Reject jq `halt` and `halt_error`, including code zero, with `INVALID_QUERY`. Report the jq code without exposing its payload or terminating the host. A halted scan cannot certify a complete audit.
- Reject non-finite numbers anywhere in an emitted JSON result with `INVALID_QUERY`. Filters can still transform non-finite inputs into valid JSON values.
- When an explicit non-empty `root` does not resolve, raise `ConflictError(Reason.MISSING)`. For headings in an existing document, match the requested title independently of its ancestors and return up to five close, fully qualified paths with occurrence indices. Suggest only another frontmatter format for a missing frontmatter block.

#### Query field loading

The [jq adapter](./purejq-lazy-fields.md) exposes the [catalogued fields and helpers](../docs-source/jq/) to literal and computed lookups alike. Use the same [whole-record summaries](./query-and-preview.md#query-record-reference) at every nesting depth, regardless of which values are cached or read by a filter. Preserve explicitly projected keys. Convert results to ordinary JSON values before byte budgeting.

Let actual field access drive the work. Avoid guessing field usage by parsing jq syntax. Collect inexpensive related data together when that simplifies parsing. Avoid extra caches, wrappers or separate passes just to defer cheap work. Reuse observations within a pass. Selection never bypasses validation of a saved edit.

- Use the same child ordering, visibility rules and jq helpers for live, projected and draft nodes.
- Filesystem traversal (`traverse_fs`) uses directory entries and metadata. Listing paths and sizes, discovering names with `keys` or inspecting declared types with `describe` reads no listed file contents. Compute `n_chars` and `n_lines` from normalized text without Markdown parsing.
- For `traverse`, `tree` and `toc`, parse only the structure needed to find headings and block boundaries. Check depth before reading children. Defer YAML or TOML decoding, inline analysis, target resolution and backlink scans until the requested fields or helpers need them.
- Inspect the selected file's bytes for `bom`, `newline` and `final_newline` only on demand. Share line-ending detection with `FileTextFormat.decode`. Expose mixed endings and bare CR for inspection as distinct styles. A file without line breaks has no observed style, even though a rewrite defaults to LF.
- Use the workspace-relative spelling for lookups when an absolute input names a path inside the workspace. Apply the same rule to drafts, projected entries, link resolution, audits and backlink keys. Preserve the requested spelling and depth origin on returned nodes. Do not follow symlinks to decide path identity or expand write permissions.
- Bind the receiving file's path components once per generated step, including replay. A cached filter can write to several destinations. `md_link` and `toc` use the receiving file as their link origin. Validate explicit [link origins](./query-and-preview.md#built-in-jq-helpers) when jq evaluates them.
- Use the same heading addresses for traversal and direct link ownership. Share each written occurrence across link fields and resolve its target only on demand. Share successful results and the exact-target backlink index within one query. A skipped probe during an audit cannot mask a later required read.
- A path-only review skips operation notes, before and after text, counts and diff rendering. Reuse line work within a review. Load saved-edit operations and file statistics only when selected. Preparation still returns its required totals.

#### Query views and scan metadata

A backlink matches the exact canonical destination. Include self-links and repeated occurrences. Distinguish files from their fragments and directories from their members. Traverse descendants explicitly to aggregate links. These display rules do not narrow relocation or undo checks.

Ordinary queries return `meta=None`. A required read of an unreadable (`IO_ERROR`), invalid-UTF-8 (`DECODE_ERROR`) or oversized (`> 5 MiB`, `FILE_TOO_LARGE`) file raises `StorageError`. All queries [follow readable links](#virtual-workspace-port-and-draft).

Aggregate [audit metadata](./query-and-preview.md#audit-metadata-and-mcp-pagination) by source occurrence across evaluated scopes. Two links to the same target count separately, even on one line. A skipped target has `LinkStatus.SKIPPED`. Collect diagnostics as follows.

- Record only the topmost excluded `VfsPath`. With `no_ignore=True`, bypass `.gitignore` while honoring `exclude` and still excluding `.git/`.
- Deduplicate skipped diagnostics (`"<vfs_path>: <reason>"`) and exclusions by path in first-seen order across roots. Cover oversized, unreadable or invalid-UTF-8 files, broken filesystem links and directory cycles, including referenced targets outside `root`.

#### Query records

Follow the [field catalogue](../docs-source/jq/types.yaml) when choosing between an omitted key and an explicit null. Checking `has("frontmatter")` must work before the field is read.

- Serialize `VfsPath` as a canonical string without a trailing slash and enums by value. Keep the actual parent address even when a query starts below it.
- Keep `.depth_h` relative to the document even when the query starts at a section.
- Share decoded metadata between the document and its frontmatter node, including a null result.
- Compute slug suffixes in document order. Count occurrences only among siblings with the same level and title. Keep resolution and slug caches local to the query pass.

## Operations and compensation

| Operation | Read set and apply checks | Net write set | Undo or conflict |
| - | - | - | - |
| Frontmatter | Check source, destination format and owned keys, or absence on insertion | Merge matching blocks, removing the source only on move. A literal insert requires a vacant leaf. | Restore owned keys and any consumed source block while preserving unrelated keys and body edits |
| Insert or copy | Verify parent, slot, and any copy source (section, frontmatter, document, opaque file, or directory) | Fresh subtree, frontmatter block, document/directory merge without donor removal, or `PhysicalChange(RESTORE)` with rebased outbound links | Remove only the intact owned insertion, created files, and empty created directories |
| Remove | Check ownership (any `VfsEntryKind`), separators, inventory, [ignore and symlink rules](#physical-storage-and-guarded-publication) and [file size and undo limits](#file-size-and-undo-limits). | Vacated slot or `PhysicalChange(REMOVE)` plus dangling-link warnings | Restore into a verified gap, restore frontmatter verbatim or use `PhysicalChange(RESTORE)` at a vacant path with exact bytes and format |
| Section move | Verify intact donor and destination slot | One `SubtreeChange` per moved subtree | Return intact, uncrossed subtree to proven gap; reject occupied gaps and inverted sibling order |
| Extract section | Verify sources and resolved filename vacancy | Create receiver, transfer subtrees and repair links by default | Restore donor gaps and original levels. Remove owned content and delete the receiver only if empty. |
| Merge document | Verify complete donor, affected receiver keys, placement and references | Merge keys, append text and sections, repair links by default and remove donor on move | Verify owned keys and insertions, restore prior values and any consumed donor at its vacant path, preserve unrelated keys |
| Merge folder | Verify ordered direct donors and shared placement | One document merge per donor in one final batch | Preflight all donor paths and owned roots before reversing any transfer |
| Heading update | Check title/level (H1-H6, hierarchy preserved), ancestry, and affected bindings | Title/level `TextChange` and requested repairs | Restore title/level and bindings while preserving unrelated body edits |
| Contextual update & `patch` | Locate exact slice or gap with required hunk constraints | Exact `TextChange`(s) | Verify committed slice or both sides of deletion gap; reject ambiguity (`UNDO_FILE_CHANGED`) |
| Scoped update | Verify reviewed `old` match set unchanged on apply | Only substitutions actually made | Verify each committed occurrence and its local context before reversing; never mutate unrelated rewritten prose |
| Physical move | Verify source ownership, inventory, destination vacancy (preserving case-only renames), and reviewed link bindings | `Relocation`, exact repairs and prior destination links | Restore repaired tokens, reverse the move and reject any [newly required repair](#reference-resolution) |

For placement and case-only renames, see [move endpoints](#move-endpoints). For changes after preview, see [update scope](#update-scope) and [reference resolution](#reference-resolution).
