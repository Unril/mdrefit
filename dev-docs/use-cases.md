# Markdown refactoring use cases

Plain file edits break relative links, churn unrelated formatting, drift when line numbers shift, and leave partial changes behind when a multi-file edit fails halfway. `mdrefit` addresses these failure modes by modeling directories, Markdown files, frontmatter, and nested headings as one virtual tree behind a shared MCP and CLI operation model.

Companion docs cover the deeper details: [engine architecture](./architecture.md) (invariants, lifecycle, and [design decisions and non-goals](./architecture.md#design-decisions-and-deliberate-non-goals)), [architecture contracts](./architecture-contracts.md) (types and matrices), [architecture scenarios](./architecture-scenarios.md) (runnable sequences `S01`--`S30`), [CLI and MCP design](./cli-mcp-design.md) (5-tool / 5-op MCP vs. 6-op CLI schemas and pipelines), and [module layout](./module-layout.md) (package mapping).

Two global defaults govern edits across the guide:

- **Automatic link repair (`repair_links=True`):** Moves, copies, inserts, and heading updates (`scope="heading"`) update inbound links and rebase relative links inside moved or copied content unless you opt out with `repair_links=False` (or `--no-repair-links` in the CLI).
- **Single vs. multi-section wrapper rule:** Target file shape depends on how many sections or donors land in a vacant or empty `.md` file:
  - One lone non-list root without preamble promotes to H1 with no wrapper.
  - Two or more sections extracted or copied into the same vacant `.md` file -- or multiple donors, or a single donor with preamble or multiple/zero roots, merged into an existing empty file -- wrap as H2 siblings under `# <receiver-stem>`, preserving filename stem casing (for example `docs/FAQ.md` -> `# FAQ`).

## Targeting a workspace and inspecting structure

### Select a workspace

Both CLI and MCP can target multiple workspaces, while each transaction operates on one resolved workspace root (cross-workspace transactions are not supported):

- **MCP:** Use the `workspace` tool to inspect, set, or reset a default root (conversation-scoped on Antigravity; process-scoped otherwise), or pass an optional per-call `workspace` directory argument to any read or edit tool.
- **CLI:** Pass `--workspace PATH` / `-W PATH`, set `MCP_WORKSPACE_ROOT`, or run inside the target directory.

See [workspace resolution](./cli-mcp-design.md#workspace-resolution) for full precedence order.

### Address nodes with `VfsPath`

Every workspace entry and vacant destination has a canonical trailing-slash-free `VfsPath` string using `/` separators (always `/`, including on Windows):

- Physical entries: `docs`, `docs/guide.md` (a single unescaped trailing `/` such as `docs/` is normalized automatically).
- Virtual children: `docs/guide.md/# Guide/## Setup`, `docs/guide.md/@frontmatter.yaml`.
- Escapes: literal `/`, `[`, `]`, and `\` in heading titles -- plus `[`, `]`, or `\` in physical filenames -- use backslash escapes (for example `## Input\/Output`). Multi-line Setext headings cannot be moved or extracted.

Unique headings never need an index. When duplicate sibling headings (same title and level) appear, disambiguate with 1-based `[2]` (`docs/guide.md/# Guide/## Notes[2]`) or `.occurrence == 2` in a query. When a heading path does not exist inside an existing document, the error suggests up to 5 close candidate `VfsPath` values from that document.

### Inspect structure, content, and links (`query` / `mdrefit query`)

Read-only inspection runs lazily over the virtual tree (unless `include_meta=True` or `slurp=True`) and **never creates or writes state files**. Passing an explicit non-empty `root` that does not exist raises `ConflictError(Reason.MISSING)`, suggesting up to 5 close candidate `VfsPath` values when the owning document exists:

- **Bounded traversal:** Filter upfront with `root`, `max_depth`, `heading_depth`, and CLI-only `no_ignore` (`-I`) and `exclude` (`-E`). Filter node `.kind` (`directory`, `document`, `section`, `frontmatter`, `file`) in `select`.
  - Explicitly naming a `.gitignore`d `root` traverses it while still honoring deeper `.gitignore` rules inside `root` and excluding `.git/`.
  - `heading_depth=0` lists directories and files without parsing Markdown unless a template or `select` requests `.content`, `.body`, `.links`, or `.frontmatter`.
  - `max_depth=1, heading_depth=1`: direct entries plus frontmatter and root headings, without recursing into subdirectories.
  - `max_depth=1, heading_depth=None`: direct entries plus all nested headings, without recursing into subdirectories.
  - `max_depth=None, heading_depth=2`: recursive heading overview stopping at H1 and H2.
  - `root="docs/guide.md/# Guide/## Setup", heading_depth=0`: that section alone with no child subsections (use `heading_depth=1` for its direct child headings).
- **Node metadata and `jq` filtering:** Without `select` or a template, `query` emits compact 2--4 key summaries (`path`, `kind`, plus `size` on files/unopened docs or `line`/`end_line` on opened nodes).
  - Standard `jq` expressions (`select`, plus CLI `--arg` / `--argjson`) filter full non-null `VfsNode` records (`select="."` returns full records; omitted fields evaluate to `null`). See [query return formats and examples](./architecture.md#query-return-formats-and-examples).
  - Common fields include `.path`, `.kind`, `.title`, `.level`, `.size` (bytes on `file`/`document`), `.suffix`, `.slug` (`section`), 1-based `.line`/`.end_line`, direct body spans `.body_start`/`.body_end`, and parsed `.frontmatter` mappings (YAML 1.2 and TOML; invalid or non-mapping frontmatter yields `null`).
- **Lazy `.content`, `.body`, and `.links`:** Expensive fields load on demand whenever referenced in `select`, a template, CLI `-F raw`, or `-C > 0` (no separate boolean flags).
  - `.body` holds direct owned text only (document preamble or a section's body before subsections).
  - `.links` holds all links in the node's range (whole `document`, `section` plus subsections, `null` elsewhere), covering inline links, images (`![alt](path)`), and reference definitions.
  - Each `.links[]` item exposes `source`, `document`, raw `target`, `resolved` (`VfsPath` or `null`), `fragment`, `kind` (`"link"`, `"image"`, `"definition"`), `status` (`"ok"`, `"broken_file"`, `"broken_fragment"`, `"external"`, `"skipped"`), and `line`.
- **Cross-record aggregation (`slurp=True`, CLI-only):** `mdrefit query --slurp` collects matched flat records into one JSON array in memory for expressions such as `length`, `group_by(.document)`, `sort_by`, or `unique`.
- **Built-in query templates and opt-in metadata:** Both MCP and CLI provide four templates: `broken_links`, `links`, `backlinks`, and `frontmatter` (see [Built-in query templates](./architecture.md#built-in-query-templates)).
  - You can pipe an extra `select` after any template (for example filtering `broken_links` to `.kind == "image"` or excluding self-links from `backlinks`).
  - `include_meta=True` (automatic for `broken_links`; opt-in via CLI `--meta`) scans the full `root` subtree (or workspace `""` for `backlinks`) and reports `scanned`, `excluded` (top-most ignored/excluded paths), `skipped` (oversized `> 5 MiB`, unreadable, invalid-UTF-8, or symlink files as `"<vfs_path>: <reason>"`), and `total` (matches before pagination).
  - Referencing `.frontmatter` in `select` (or using `template="frontmatter"`) auto-loads leading frontmatter even when `heading_depth=0`.
  - In the CLI, `mdrefit query --meta` (or `--template broken_links`) writes metadata to stderr while keeping stdout JSON/NDJSON and exiting `0`. `mdrefit check-links` wraps `broken_links` and exits `4` when broken links exist or `5` when `skipped` is non-empty.
- **Pagination:** Queries stream one record at a time with `skip`/`limit` unless `include_meta=True` or `slurp=True`. MCP `query` exposes the 8-parameter daily subset (default `limit=100`, up to `1000`); `--slurp`, `-I`/`--no-ignore`, `-E`/`--exclude`, and manual `--meta` are CLI-only.

See [S20](./architecture-scenarios.md#s20-query-workspace-structure-aggregate-read-slices-and-check-links) for runnable examples, [CLI and MCP read tools](./cli-mcp-design.md#read-and-inspection) for flags, and [query return formats](./architecture.md#query-return-formats-and-examples) for output shapes (`tree`, `table`, `ndjson`, `json`, `raw`).

## Preview, apply, discard, and undo

Every edit runs through the same preview-first lifecycle across **5 lean MCP operations** (`move`, `copy`, `insert`, `remove`, `update`) and **6 CLI operations** (adding `patch`, `--include-ignored`, contextual `update` flags, `--max-lines`, and `-F patch`) via MCP (`prepare_edit`, `apply_edit`, `undo_edit`) or CLI (`prepare`, `apply`, `undo`, `status`, `gc`):

- **Preview (`prepare_edit` / `mdrefit prepare`):** Passing an `operation` returns a preview (`summary`, `diff`, `warnings`, `replacements`, single-bucket `stats`, `diff_stats`, and an 8-hex `edit_id`) without modifying workspace files.
  - Choose `stats`, `files` (default), `ops`, `trimmed`, or `full`. Narrow with `files` (`--file`), CLI `--max-lines`, or export untruncated via CLI `-F patch > edit.patch`.
  - Warnings appear in all modes; see [preview and diff formats](./architecture.md#preview-and-diff-formats).
- **Re-preview or undo preview (`prepare_edit(edit_id=...)` / `mdrefit prepare EDIT_ID`):** Inspect an existing `edit_id` (mutually exclusive with `operation`) at another `diff` level without creating a new ID, touching disk, or resetting `updated_at`.
  - Pending IDs revalidate live files and return `mode: "preview"` (`FILE_CHANGED` on drift).
  - Committed IDs validate the inverse and return `mode: "undo_preview"` (`UNDO_FILE_CHANGED` on drift).
  - Malformed IDs raise `InputError(INVALID_OPERATION)`; absent, expired, or wrong-workspace IDs raise `EDIT_EXPIRED`.
- **Discard:** Leave an unwanted preview to expire automatically or pass the pending `edit_id` to `undo_edit` / `mdrefit undo` to discard it immediately (deletes the stored row and cascading blobs with zero disk writes, returning `status: "discarded"`).
- **Apply and undo (`apply_edit`, `undo_edit`):** Both return only a short status (`applied`, `verified`, `undone`, `discarded`, or `noop`), single-bucket file counts (`modified`, `added`, `deleted`, `moved`, where `moved` covers relocated files even when their links rebase), `replacements`, and `warnings` (no full diffs).
  - Retrying `apply_edit` on a committed ID returns `status: "verified"` with zeroed counts and zero writes.
  - `undo_edit` reverses a committed ID (or discards a pending ID) and deletes the row and blobs immediately. On a genuinely absent valid 8-hex ID, it returns `status: "noop"` idempotently; see the [store lifecycle matrix](./architecture-contracts.md#orchestration-stores-and-preview) for malformed, wrong-workspace, and `busy=1` rules.
- **Shared global state:** Both CLI and MCP share `~/.mdrefit/` (`MDREFIT_STATE_DIR` override) with no `.mdrefit/` folder inside user workspaces. Rows expire under the default 1-day TTL except `busy=1` recovery rows, which stay until cleared via CLI `mdrefit status` / `mdrefit gc` (see [store contracts](./architecture-contracts.md#orchestration-stores-and-preview)).
- **Derived effects:** Automatic wrappers, link repairs, and separators are tagged `derived` in `files` mode and listed per file in `ops` mode. Links rebased inside a moved subtree belong to that subtree's final content without overlapping text edits.

See [S22](./architecture-scenarios.md#s22-discard-a-preview-and-retry-a-committed-apply) and [apply, undo, and maintenance commands](./cli-mcp-design.md#applying-and-undoing-edits).

## Basic section, file, and frontmatter edits

| Operation | Surface | Targets | `repair_links` | CLI `--include-ignored` |
| - | - | - | - | - |
| `move` | MCP & CLI | Section, document, directory, or opaque file | Default `True` | Yes |
| `copy` | MCP & CLI | Section only | Default `True` | Yes |
| `insert` | MCP & CLI | Section, existing/vacant `.md` document, or `@frontmatter.*` | Default `True` | Yes |
| `remove` | MCP & CLI | Any node kind (`directory`, `document`, `section`, `frontmatter`, `file`) | None (safety checks always run) | Yes |
| `update` | MCP & CLI | Section, document, or `@frontmatter.*` | Default `True` (`HEADING` only) | Yes |
| `patch` | CLI-only | One explicit section or post-frontmatter document | None | No |

### Insert, update, copy, or remove a node

- **Insert (`insert`):** Pass `content` and a concrete `destination` (parent heading, document, or vacant `.md` path for a full document with frontmatter, preamble, and zero or more root headings).
  - Pass optional `before` (a sibling heading segment such as `"### Steps"`) to insert immediately before that sibling.
  - Omit `before` to append as the last child (or at EOF of a document, inferring the enclosing parent from the last shallower heading).
  - Supports CLI `--include-ignored GLOB`. See [S23](./architecture-scenarios.md#s23-insert-sections-and-update-a-document-preamble).
- **Update body, preamble, or heading (`update`):** Matches `old` literally across direct body, preamble (`scope="body"` on the document path), or heading line without touching unrelated subsections or frontmatter.
  - Omit `old` to replace the entire direct body, heading line, or frontmatter interior without echoing existing text.
  - With `scope="heading"`, change a section's title or level within CommonMark H1--H6 (keeping children deeper than their parent): pass the full heading line in `new` (for example `"### Setup"`) when `old` is omitted, or pass the substring replacement (for example `old="Installation", new="Setup"`) when `old` is supplied.
  - Unrelated body edits survive apply and undo. Renaming a heading and updating body prose referencing the old title requires two transactions because scopes do not combine. See [S07](./architecture-scenarios.md#s07-rename-a-heading-and-repair-inbound-links) and [S23](./architecture-scenarios.md#s23-insert-sections-and-update-a-document-preamble).
- **Copy a reusable section (`copy`):** **Section scope only** -- clones a section and its descendants into an existing section, document, or vacant `.md` file (applying the global H1 / `# <receiver-stem>` wrapper rule).
  - Rejects files, directories, and frontmatter blocks. Existing inbound links stay pointed at the source, while relative links inside the copy rebase to the destination directory. Repeating `copy` clones normally (uniform with `insert`). See [S05](./architecture-scenarios.md#s05-copy-a-reusable-section).
- **Remove any node (`remove`):** Works uniformly across sections, frontmatter, Markdown documents, opaque files, and directories, including grouped multi-target removal in one transaction. `remove` has **no `repair_links` flag** -- non-modifying safety checks always run:
  - Undoing a section removal restores it to its original gap. Removing the only `## Notes` section warns about newly dangling inbound links; removing the first of two duplicate `## Notes` siblings when an inbound link would silently switch targets to the remaining sibling is rejected before writing.
  - Removing a document, opaque file, or directory warns on newly dangling links and captures original bytes and inventory for undo, subject to the [size caps under Limits and safety boundaries](#limits-and-safety-boundaries).
  - Removing a directory refuses at preview if it contains `.gitignore`d entries (naming them) unless CLI `--include-ignored GLOB` matches them, and rejects symlinks/junctions inside the directory.
  - See [S06](./architecture-scenarios.md#s06-remove-an-obsolete-section-and-restore-it), [S29](./architecture-scenarios.md#s29-refuse-silent-target-switch-and-unclosed-code-fences), and [S30](./architecture-scenarios.md#s30-uniform-and-grouped-removal-across-any-vfs-node-kind).

### Rename or move a single file

Move or rename `guide.md` to `manual.md` or `docs/manual.md` with automatic inbound and internal link repair. Pass `repair_links=False` for a metadata-only move without scanning or modifying other documents.

Case-only renames (such as `Readme.md` to `readme.md`) work even on case-insensitive filesystems, while other path aliases and collisions are rejected. For batch, split, merge, and directory moves, see [Splitting, merging, reorganizing, and moving directories](#splitting-merging-reorganizing-and-moving-directories) and [S24](./architecture-scenarios.md#s24-fast-metadata-only-rename-and-case-only-file-rename).

### Create, update, or remove frontmatter

Leading YAML (`---`, closing `---` or `...`) and TOML (`+++`) blocks expose a single `@frontmatter.yaml` or `@frontmatter.toml` leaf beneath the document:

- **Create (`insert`):** Write raw metadata interior via `content` (**without** `---` or `+++` delimiter lines) into an existing document that has neither format; the leaf name selects YAML or TOML delimiters. Targeting a missing file (`new.md/@frontmatter.yaml`) is rejected.
- **Update (`update`):** Supports `scope="body"` or `scope="all"` (both edit raw metadata interior only, never delimiters). Edit matching interior text (preserving comments, key order, and delimiters), or omit `old` to replace the entire interior.
- **Remove (`remove`):** Remove the entire frontmatter block including delimiters, leaving preamble and headings intact.

Frontmatter is excluded from link discovery and `FILE_LINK` repair. See [S25](./architecture-scenarios.md#s25-create-update-and-remove-yaml-frontmatter).

## Targeted text, link, and V4A replacements

Literal, contextual, and V4A (line-number-free diff patch format) edits update text or link destinations without churning unrelated Markdown.

### Choose the right scope

Lowercase wire values (`"prose"`, `"all"`, `"heading"`, `"body"`, `"file_link"`) correspond to the uppercase scopes documented in [Update scope](./architecture-contracts.md#update-scope):

| Task | Scope | Behavior |
| - | - | - |
| Replace prose words only | `PROSE` | Updates body text and visible link labels; skips headings, frontmatter, code blocks, inline code, and link destinations |
| Replace everywhere including code | `ALL` | Updates all eligible Markdown inside the target (body, code blocks, and inline text; preserves headings, frontmatter boundaries, and list ownership), or raw interior on an explicit `@frontmatter.*` path |
| Rename or relevel a heading | `HEADING` | Updates only the selected section's title or H1--H6 level (keeping tree hierarchy valid) and repairs inbound `#fragment` links by default; link rewrites inside a title must not alter its slug |
| Update direct body or preamble | `BODY` | Edits a section's direct body before its first subsection, a document's preamble (text after frontmatter and before the first heading), or raw interior on `@frontmatter.*` |
| Rewrite a link destination | `FILE_LINK` | Matches supported local destinations resolving to escaped **workspace-root** virtual file path `old` and rewrites to escaped path `new`, preserving `#fragment`, query strings, link titles, and relative spelling where possible (`repair_links` on `update` applies only to `HEADING`) |

### Workspace-wide, contextual, cross-section, and V4A edits

- **Workspace-wide find-and-replace:** Replace a literal term across an explicit `target` list (or CLI piped selection) with `scope="prose"` or `scope="all"` in one transaction.
  - Preview warns if `new` already appears in scope.
  - Single-target `Update(context=None)` raises `ConflictError(Reason.MISSING)` on zero matches.
  - Multi-target `Update(context=None)` (`PROSE`/`ALL`) skips individual 0-match documents and prunes them at `prepare`, failing with `MISSING` only if total matches equal `0`.
  - Any single-file conflict rejects the entire group without partial writes. See [S26](./architecture-scenarios.md#s26-workspace-wide-replacement-cli-pipeline-and-explicit-link-rewrite-mcp).
- **Contextual replacement (CLI-only `--before-context`, `--after-context`, `--unique`):** Supply `old="foo"`, `new="bar"`, and `--after-context " bar"` in `mdrefit prepare update` (or `CliUpdateOp` via `--from-json`) to change only the first word of `foo bar` to `bar`.
  - `--before-context` and `--after-context` require immediate adjacency (including whitespace) and imply a unique match. Omitting all three replaces all eligible matches; `--unique` requires exactly one match.
  - Omitting `old` cannot combine with context or `--unique`. Passing `old=""` requires non-empty context to insert into a gap (rejected on `scope="file_link"`).
  - In MCP, use `update` or the agent's built-in file-edit tool. See [S10](./architecture-scenarios.md#s10-replace-matching-text-inside-a-direct-body) and [S27](./architecture-scenarios.md#s27-contextually-disambiguate-a-match-cli-and-edit-across-a-section-boundary-mcp).
- **All-or-nothing V4A patch (CLI-only `mdrefit prepare patch`):** Apply single- or multi-hunk V4A (line-number-free diff patch format) diffs (`@@` / `@@ <anchor>` headers) against one explicit `VfsPath`.
  - Standard git `---`/`+++` unified headers are rejected with `InputError(INVALID_OPERATION)`.
  - Targets a section body (`UpdateScope.BODY`) or full post-frontmatter document (`UpdateScope.ALL`, preserving frontmatter and headings); rejects `@frontmatter.*` and does not accept `--include-ignored`.
  - Any stale hunk rejects the whole patch; unanchored bare `@@` matching multiple sites never turns into replace-all.
  - In MCP, use `update` or the agent's built-in file-edit tool. See [V4A translation](./architecture-contracts.md#update-examples-and-v4a-translation) and [S12](./architecture-scenarios.md#s12-apply-a-two-hunk-v4a-patch-cli-only).
- **Cross-section replacements:** Whole-document `ALL` literal replacements can span the boundary from one section body into the next heading, applying disjoint ranges together and reparsing to verify structure, frontmatter, and list ownership stay intact. Use `HEADING` to rename or relevel a heading, `insert` to add a section, and `remove` to remove one. See [S27](./architecture-scenarios.md#s27-contextually-disambiguate-a-match-cli-and-edit-across-a-section-boundary-mcp).

## Splitting, merging, reorganizing, and moving directories

One `move` operation covers single-file renames, sibling reorders, section extractions/splits, document/folder merges, and grouped physical relocations using mutually exclusive selectors: `source` (one path or a list of paths sharing `destination`) or `items` (paired `{source, destination, before?}` list). See [move endpoints](./architecture-contracts.md#move-endpoints) for exact pairing rules.

### Split and extract sections

In the [Atlas workspace](../tests/fixtures/workspace) (the repository's sample fixture), moving `## Move a guide` and `## Split a checklist` out of `docs/operations.md` into `docs/tutorials/move.md` and `docs/tutorials/split.md` updates the donor and creates both receiver files. Mutual cross-links and shared relative asset links rebase, separated reference definitions emit a warning (not copied or moved), and fenced code examples stay verbatim.

- Directory extraction naming: extracting a section into an existing directory derives `<slug>.md` automatically. Bare missing directories (missing paths without `.md`, unlike `docs/tutorials/move.md` which creates parent directories for a `.md` file) are rejected.
- All-or-nothing grouping: a conflicting item rejects the entire split before writing.
- Consistent extraction undo: undoing an extraction restores moved section(s) into the donor gap (adjacent siblings in source order) and deletes a created receiver file only if it holds no independent added content.
  - If deleting an empty created receiver leaves **file-level** inbound links dangling (such as `[Setup](tutorials/setup.md)`), undo succeeds with a dangling-link warning -- matching forward `remove`.
  - A late `#fragment` link targeting the moving section (such as `[Setup](tutorials/setup.md#installation)`) rejects undo with `UNDO_FILE_CHANGED` under `repair_links=True`.

See [S01](./architecture-scenarios.md#s01-move-one-section-to-another-document), [S02](./architecture-scenarios.md#s02-split-mutually-linked-sections), [S16](./architecture-scenarios.md#s16-restore-adjacent-sections-in-source-order), and [S28](./architecture-scenarios.md#s28-undo-extraction-consistently-with-forward-removal).

### Merge documents and folders

- Duplicate headings: merging sections or documents containing `## Examples` into `handbook.md` assigns final anchors in destination order (`#examples`, `#examples-1`) and routes original inbound links to their specific heading.
- Donor frontmatter: donors with frontmatter are refused by default so metadata cannot be lost; pass `drop_donor_frontmatter=True` to discard it with a preview warning (restored verbatim on undo; rejected on non-merge `move`). Receiver metadata stays intact.
- Receiver-before-donor write ordering: receiver changes publish before donor removals so an interrupted write never leaves both copies missing.
- Folder merge: merging a directory such as `docs/notes` into an existing `.md` document or section heading expands direct eligible Markdown files in ascending filename order:
  - Explicitly naming a `.gitignore`d source directory opts in its direct Markdown files while honoring deeper `.gitignore` rules inside it and excluding `.git/`.
  - Frontmatter-bearing donors still require `drop_donor_frontmatter=True`.
  - The folder, subdirectories, ignored files, and non-Markdown assets stay in place.
  - If the receiver is modified independently under the synthesized `# <receiver-stem>` wrapper, undo rejects with `UNDO_FILE_CHANGED` (keeping `S28` extraction-undo receiver retention).

See [S03](./architecture-scenarios.md#s03-merge-sections-with-duplicate-titles), [S17](./architecture-scenarios.md#s17-undo-a-folder-merge-into-an-empty-file), and [S18](./architecture-scenarios.md#s18-reject-folder-merge-undo-after-edits-under-the-wrapper).

### Reorder siblings, format safeguards, and open code fences

- Sibling reorder and reparent: moving a section before a sibling preserves the moved subtree and resolves sibling anchor positions before detachment. See [S04](./architecture-scenarios.md#s04-reorder-siblings-within-a-file).
- EOL defaults and level normalization:
  - Extracting or copying one section into a vacant `.md` file inherits the donor's line endings; multi-section extractions/copies and files created by `insert` default to UTF-8 LF (`\n`).
  - Merging places each donor root one level below the destination heading with contiguous increments, emitting ATX headings when re-leveling (including Setext headings, which parse untouched when not re-leveled). Multi-line Setext headings cannot be moved or extracted.
- Hard-break preservation: two-space hard breaks, tabs, indentation, code, and literal data stay intact; only insignificant trailing prose spaces are ignored for matching and duplicate detection.
- Open-fence refusal: inserting or moving content after an unclosed top-level code fence is rejected with `ConflictError(Reason.CONSTRAINT)` naming the unclosed fence line rather than auto-closing it. See [S29](./architecture-scenarios.md#s29-refuse-silent-target-switch-and-unclosed-code-fences).

### Move directories, grouped files, and ignored files

Moving a directory (such as `tutorials` to `learning/`) or moving several linked files together relocates every physical entry inside each source -- Markdown files, ignored entries, opaque assets, and empty directories -- in one transaction:

- Endpoints validate together against overlaps, chains, cycles, and case-folded aliases (while preserving case-only renames).
- When `repair_links=True`, pre-existing broken local links still rebase and warn. See [S08](./architecture-scenarios.md#s08-relocate-a-directory-with-assets-and-reject-unreviewed-late-links) and [S09](./architecture-scenarios.md#s09-move-several-linked-files-together).

Workspace discovery respects `.gitignore` rules (including nested directory negation):

- To refactor files inside an ignored path (such as `drafts/` or `build/`), pass CLI `--include-ignored GLOB` (or `include_ignored_glob` on `CliEditOperation`) for `move`, `copy`, `insert`, `remove`, or `update`. This also expands backlink scans to matching ignored Markdown files.
- Editing, moving, or renaming an explicitly targeted ignored operand with `repair_links=True` and no `include_ignored_glob` emits a preview warning noting that links inside `.gitignore`-excluded files were not scanned.

## Bulk query operations

- **MCP workflow:** Call `query(...)` to inspect and filter matching nodes, then pass explicit `source=[...]`, `target=[...]`, or `items=[...]` lists to `prepare_edit` (no nested edit query keeps the MCP schema lean).
- **CLI pipelines:** Built-in `purejq` needs no external `jq` binary:
  - Pipe `mdrefit query` output (including `{source, destination, before?}` objects for `move`/`copy`) into `mdrefit prepare ... --from-json -`.
  - Pipe line-delimited paths from `fd` or `rg -l` into `mdrefit prepare ... --from-lines -` (use `--path-separator /` on Windows).
  - See [S21](./architecture-scenarios.md#s21-move-queried-sections-into-a-new-file--receiver-stem-wrapper-cli-pipeline), [S26](./architecture-scenarios.md#s26-workspace-wide-replacement-cli-pipeline-and-explicit-link-rewrite-mcp), [S30](./architecture-scenarios.md#s30-uniform-and-grouped-removal-across-any-vfs-node-kind), and [composable JSON pipelines](./cli-mcp-design.md#composable-json-pipelines-and-cli-workflows).

## Concurrent edits, independent undo, and retries

Every edit applies the same strict concurrency rules across both structural transfers and physical relocations:

- Independent edits survive: two previews targeting different paragraphs, different terms in the same paragraph, or different sections in the same file apply and undo in either order without reverting each other.
  - Unrelated saves from another editor survive as long as the edited text's surrounding evidence still holds.
  - Physical relocations reject unexpected identity or subtree membership changes, and document merges reject any edit to a consumed donor. See [S11](./architecture-scenarios.md#s11-independently-preview-and-undo-changes-in-one-paragraph).
- Exact committed undo: pending apply rejects if a scoped edit's reviewed `old` match set changed externally; undo checks each committed occurrence and its local context rather than rewriting unrelated newly authored prose.
- Strict reviewed-only repairs: preview shows the exact set of files to modify. Across section moves, extractions, merges, heading renames, and physical moves, a new inbound link requiring repair after preview or commit rejects apply or undo (`FILE_CHANGED` / `UNDO_FILE_CHANGED`).
  - On apply, re-run `prepare_edit` to include the new link.
  - On a blocked relocation undo, `prepare_edit(edit_id=...)` / `mdrefit prepare EDIT_ID` surfaces the conflict before executing; remove the new link or run a forward inverse `move` to include it.
  - By contrast, `S28` extraction undo deletes an empty created receiver with a dangling-link warning on file-level inbound links (no unreviewed referrer is modified), while rejecting late `#fragment` links targeting the moving section with `UNDO_FILE_CHANGED` under `repair_links=True`.
  - See [S08](./architecture-scenarios.md#s08-relocate-a-directory-with-assets-and-reject-unreviewed-late-links), [S13](./architecture-scenarios.md#s13-apply-fails-before-publication-cli-s12), and [S14](./architecture-scenarios.md#s14-undo-fails-before-publication).
- Ambiguity after drift: if a new duplicate sibling heading makes an unindexed selection ambiguous after preview, apply refuses even when the original section text is unchanged. See [S19](./architecture-scenarios.md#s19-reject-a-newly-ambiguous-unindexed-vfspath).
- Phase error behavior: preview rejects invalid requests or immediate conflicts before creating an `edit_id`. Apply and undo report stale or conflicting workspace changes while leaving the prior transaction state intact for inspection or re-preview.
- Write-free committed retry: calling `apply_edit` again on a committed ID verifies the committed result without rewriting files and returns `status: "verified"`. See [S22](./architecture-scenarios.md#s22-discard-a-preview-and-retry-a-committed-apply).

## Failure recovery and deliberate boundaries

### Recovery

- Ordered publication and reverse-order rollback: multi-file publication is ordered rather than cross-file atomic. If staging, writing, or cancellation interrupts publication after some files changed, `mdrefit` verifies ownership, reverses completed writes, removes staging files, and deletes only empty directories it created deepest first. See [S15](./architecture-scenarios.md#s15-publication-fails-after-a-receiver-write).
- Manual recovery workflow (`MANUAL_RECOVERY`): if rollback cannot prove ownership of an affected path, `mdrefit` stops further writes, preserves the other writer's changes, blocks replay, keeps the `busy=1` row exempt from TTL sweeps, and reports `MANUAL_RECOVERY` with `uncertain_paths`. Clear it via CLI (`status` and `gc` are CLI-only; see [store contracts](./architecture-contracts.md#orchestration-stores-and-preview)):
  1. Run `mdrefit status` (or `mdrefit status --all`) to list pending, committed, and `busy=1` recovery records with their uncertain paths.
  2. Inspect and repair the reported workspace files manually.
  3. Run `mdrefit gc --include-busy` for that workspace (pass `-W PATH` if outside it; `--include-busy --all` is rejected). Without `--older-than`, `busy=1` rows clear immediately under the workspace lock while non-busy rows keep the 1-day TTL; clearing does not undo partial disk changes.

### Limits and safety boundaries

- File-size and undo-capture caps (`5 MiB` / `20 MiB`): reads, text rewrites, and undo-capture deletions enforce a `5 MiB` per-file cap, and transactions share a unified `20 MiB` undo-capture cap (see [risks and limits](./architecture.md#risks-and-limits) for exact covered payloads and exceptions).
  - Unchanged files above `5 MiB` can still be moved/renamed and listed in `heading_depth=0` queries.
  - For bulk removals, filter with `select(.kind == "file" and .size <= 5242880)` and stay within `20 MiB` per transaction, or remove oversized files outside `mdrefit` (for example with `git rm`).
- Path, symlink, and encoding safety: symlinks, junctions, and workspace-escaping paths are rejected. Text rewrites and consumed merge donors reject invalid UTF-8 and mixed line endings; unchanged mixed-EOL files relocate byte-identically, and UTF-8 BOMs are preserved.
- Preview and memory ceilings: see [preview and diff formats](./architecture.md#preview-and-diff-formats) for diff caps, `files` filtering, CLI `--max-lines`, and the `40,000`-character ceiling. `slurp=True` (read-only `query` only) buffers matched records in memory.
- CommonMark H1--H6 heading limit: moves, merges, normalizations, and heading-level updates exceeding H6 are rejected before writing; lines with 7+ `#` characters parse as ordinary paragraph text.
- CommonMark links vs. raw HTML and extensions: inline links, images (`![alt](path)`), angle-bracket destinations, and reference definitions are supported (rebasing wraps paths with spaces or parentheses in `<...>`). Raw HTML tags (`<img src="...">`, `<a href="...">`), `[[wiki-links]]`, footnotes (`[^1]`), and workspace-escaping relative links (`../outside.md`) remain untouched and are not audited by `broken_links`.
- Opaque non-Markdown files: binary assets and non-Markdown files relocate without opening or rewriting their contents. Reading their body or addressing `@frontmatter.*` beneath an opaque file is rejected.

### Deliberate non-goals

- No `fsync`, cross-file atomic visibility, or workspace-file crash recovery; `mdrefit` handles Ctrl+C, cancellation, and expected shutdowns by compensating completed writes when needed, then flushing and closing workspace files.
- No `.mdrefit/` folder or lock file inside user workspaces (state and OS kernel locks live under `~/.mdrefit/`).
- No cross-workspace transactions.
