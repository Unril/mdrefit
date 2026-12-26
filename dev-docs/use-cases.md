# Markdown refactoring use cases

Plain file edits break relative links, churn unrelated formatting, drift when line numbers shift, and leave partial changes behind when a multi-file edit fails halfway. `mdrefit` addresses these failure modes by modeling directories, Markdown files, frontmatter, and nested headings as one virtual tree behind a shared MCP and CLI operation model.

Companion docs cover the deeper details: [engine architecture](./architecture.md) (invariants, lifecycle, and [design decisions and non-goals](./architecture.md#design-decisions-and-deliberate-non-goals)), [architecture contracts](./architecture-contracts.md) (types and matrices), [architecture scenarios](./architecture-scenarios.md) (runnable sequences `S01`--`S30`), [CLI and MCP design](./cli-mcp-design.md) (5-tool / 5-op MCP vs. 6-op CLI schemas and pipelines), and [module layout](./module-layout.md) (package mapping).

Two global defaults govern edits across the guide:

- **Unified link-repair policy (`repair_links=True`):** Moving or renaming a directory, file, or section -- and renaming a heading via `update(..., scope="heading")` -- follows one rule: repair inbound links whenever a node's path or anchor slug changes, and rebase outbound relative links whenever content moves or is copied to a different file or directory. Opt out with `repair_links=False` (CLI `--no-repair-links`).
  - **No-op inbound scan skipping:** `copy` leaves the source and its inbound links untouched, and reordering a section within the same file without changing heading titles or duplicate-heading slugs shifts no paths or anchors -- both skip inbound link scanning automatically.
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

## Uniform node operations

All mutating operations act uniformly over `VfsPath` nodes (`directory`, `document`, `section`, `frontmatter`, `file`), differing only where a concrete physical or CommonMark invariant applies:

| Operation | Surface | Targets | `repair_links` | CLI `--include-ignored` |
| - | - | - | - | - |
| `move` | MCP & CLI | Any node kind (`directory`, `document`, `section`, `frontmatter`, `file`) | Default `True` | Yes |
| `copy` | MCP & CLI | Any node kind (`directory`, `document`, `section`, `frontmatter`, `file`) | Default `True` | Yes |
| `insert` | MCP & CLI | Section, existing/vacant `.md` document, or vacant `@frontmatter.*` | Default `True` | Yes |
| `remove` | MCP & CLI | Any node kind (`directory`, `document`, `section`, `frontmatter`, `file`) | None (safety checks always run) | Yes |
| `update` | MCP & CLI | Section, document, or `@frontmatter.*` | Default `True` (`HEADING` only) | Yes |
| `patch` | CLI-only | One explicit section or post-frontmatter document | None | No |

### Move and copy nodes (`move` / `copy`)

`move` and `copy` share one transfer model across every `VfsPath` node kind using mutually exclusive selectors: `source` (one path or a list sharing `destination` and optional `before`) or paired `items` (`{source, destination, before?}`, CLI-only on `copy`). See [move endpoints](./architecture-contracts.md#move-endpoints) for exact pairing rules.

- **`move`** relocates, renames, reorders, extracts, or merges the source, repairing inbound links whenever a path or anchor slug changes and rebasing relative outbound links inside the moved content. Pass `repair_links=False` for metadata-only moves without scanning other documents.
- **`copy`** is the non-destructive twin of `move`: it accepts the same source/destination pairings, leaves the source and existing inbound links untouched, and rebases relative outbound links in copied Markdown (keeping intra-document `#fragment` and intra-directory links local to each copy). Repeating `copy` clones normally (uniform with `insert`).

How each endpoint pairing behaves:

- **Rename or relocate files and directories (`file`, `document`, `directory` -> vacant path or existing directory):**
  - Moving `guide.md` to `manual.md` or `docs/manual.md`, or moving a directory (`tutorials` -> `learning/`) or grouped files together, relocates every physical entry inside each source (Markdown, ignored files, opaque assets, empty directories) in one transaction. Case-only renames (`Readme.md` -> `readme.md`) work even on case-insensitive filesystems; overlapping paths, chains, cycles, and other aliases are rejected.
  - Copying a Markdown document, opaque file, or directory clones discovered entries (respecting `.gitignore` / `--include-ignored GLOB`, refusing symlinks and opaque-binary-to-`.md` copies, and enforcing `5 MiB` file / `20 MiB` undo caps).
  - Pre-existing broken local links still rebase and warn under `repair_links=True`. See [S08](./architecture-scenarios.md#s08-relocate-a-directory-with-assets-and-reject-unreviewed-late-links), [S09](./architecture-scenarios.md#s09-move-several-linked-files-together), and [S24](./architecture-scenarios.md#s24-fast-metadata-only-rename-and-case-only-file-rename).
- **Reorder, reparent, split, or extract sections (`section` -> section, document, vacant `.md`, or existing directory):**
  - Moving or copying a section into an existing document or section places it at `before` (or appends as last child). Reordering a section within the same file resolves sibling positions before detachment and skips inbound link scanning when no heading or duplicate-heading slug shifts.
  - Moving or copying a section into a vacant `.md` file or existing directory extracts/clones it into a new document (existing directories derive `<slug>.md` automatically; bare missing directories without `.md` are rejected). Mutual cross-links and relative asset links rebase, separated reference definitions emit a warning, and fenced code stays verbatim.
  - See [S01](./architecture-scenarios.md#s01-move-one-section-to-another-document), [S02](./architecture-scenarios.md#s02-split-mutually-linked-sections), [S04](./architecture-scenarios.md#s04-reorder-siblings-within-a-file), [S05](./architecture-scenarios.md#s05-copy-a-reusable-section), and [S16](./architecture-scenarios.md#s16-restore-adjacent-sections-in-source-order).
- **Merge documents and folders (`document` or `directory` -> existing document or section):**
  - Merges (on `move`, removing donors) and merge-copies (on `copy`, keeping donors) place each donor root one level below the destination heading with contiguous increments, assigning duplicate-heading anchors in destination order (`#examples`, `#examples-1`) and routing original inbound links on `move`.
  - Folder merges expand direct discovered Markdown files in ascending filename order (an explicitly named `.gitignore`d source directory opts in its direct Markdown files while honoring deeper `.gitignore` rules and excluding `.git/`; subdirectories, ignored files, and non-Markdown assets stay in place).
  - Donors with frontmatter are refused by default; pass `drop_donor_frontmatter=True` to discard donor frontmatter with a preview warning (restored verbatim on `move` undo; rejected on non-merge `move`). Receiver frontmatter stays intact, and receiver writes publish before donor removals.
  - See [S03](./architecture-scenarios.md#s03-merge-sections-with-duplicate-titles), [S17](./architecture-scenarios.md#s17-undo-a-folder-merge-into-an-empty-file), and [S18](./architecture-scenarios.md#s18-reject-folder-merge-undo-after-edits-under-the-wrapper).
- **Transfer frontmatter (`@frontmatter.*` -> vacant matching `@frontmatter.*`):**
  - `move` and `copy` transfer a leading YAML (`---`) or TOML (`+++`) frontmatter block into another document that has no frontmatter (requiring matching format and no sibling anchor; `move` removes the source block, `copy` keeps it).
- **Format safeguards, `.gitignore`, and transfer undo:**
  - Single-section extraction/copy into a vacant `.md` inherits donor line endings (and document clones preserve BOM/CRLF); multi-section extractions/copies and `insert` new files default to UTF-8 LF (`\n`). Re-leveling emits ATX headings (multi-line Setext headings cannot be moved or extracted). Hard breaks, tabs, indentation, and code stay intact; unclosed top-level code fences reject placement with `ConflictError(Reason.CONSTRAINT)`.
  - Pass CLI `--include-ignored GLOB` to include matching `.gitignore`d files in discovery and backlink scans; targeting an ignored operand with `repair_links=True` and no `include_ignored_glob` warns that ignored referrers were not scanned.
  - Undoing an extraction or physical copy deletes a created file only when its bytes/content remain unchanged (no independent edits, including BOM/EOL edits); deleting an empty created receiver warns on remaining file-level inbound links while rejecting late `#fragment` links targeting a moving section (`UNDO_FILE_CHANGED` under `repair_links=True`).
  - See [S28](./architecture-scenarios.md#s28-undo-extraction-consistently-with-forward-removal) and [S29](./architecture-scenarios.md#s29-refuse-silent-target-switch-and-unclosed-code-fences).

### Insert and remove nodes (`insert` / `remove`)

- **Insert (`insert`):** Create new content at a concrete `destination`:
  - **Section or document:** Pass `content` targeting an existing parent heading, document, or vacant `.md` path (which accepts a full document with frontmatter, preamble, and zero or more root headings). Pass optional `before` to insert before a sibling heading, or omit `before` to append.
  - **Frontmatter (`@frontmatter.yaml` / `@frontmatter.toml`):** Write raw metadata interior (**without** `---` or `+++` delimiter lines) into an existing document that has neither format; targeting a missing file (`new.md/@frontmatter.yaml`) is rejected.
  - Supports CLI `--include-ignored GLOB`. See [S23](./architecture-scenarios.md#s23-insert-sections-and-update-a-document-preamble) and [S25](./architecture-scenarios.md#s25-create-update-and-remove-yaml-frontmatter).
- **Remove (`remove`):** Delete any node kind (`section`, `frontmatter`, `document`, `file`, `directory`), including grouped multi-target removal in one transaction. `remove` has **no `repair_links` flag** -- non-modifying safety checks always run:
  - Removing a section warns on newly dangling inbound links and rejects before writing if removing one of two duplicate siblings would silently switch an inbound link to the remaining sibling. Undo restores the section into its original gap.
  - Removing frontmatter deletes the entire block including delimiters, leaving preamble and headings intact.
  - Removing a document, opaque file, or directory warns on newly dangling links and captures original bytes and inventory for undo within the [size caps under Limits and safety boundaries](#limits-and-safety-boundaries).
  - Removing a directory refuses at preview if it contains `.gitignore`d entries (naming them) unless CLI `--include-ignored GLOB` matches them, and rejects symlinks/junctions inside the directory.
  - See [S06](./architecture-scenarios.md#s06-remove-an-obsolete-section-and-restore-it), [S29](./architecture-scenarios.md#s29-refuse-silent-target-switch-and-unclosed-code-fences), and [S30](./architecture-scenarios.md#s30-uniform-and-grouped-removal-across-any-vfs-node-kind).

### Update content, headings, links, and V4A patches (`update` / `patch`)

Literal, contextual, and V4A (line-number-free diff patch format) edits update text, headings, frontmatter interior, or link destinations without churning unrelated Markdown. Lowercase wire values (`"prose"`, `"all"`, `"heading"`, `"body"`, `"file_link"`) map to [Update scope](./architecture-contracts.md#update-scope):

| Task | Scope | Behavior |
| - | - | - |
| Replace prose words only | `PROSE` | Updates body text and visible link labels; skips headings, frontmatter, code blocks, inline code, and link destinations |
| Replace everywhere including code | `ALL` | Updates all eligible Markdown inside the target (body, code blocks, and inline text; preserves headings, frontmatter boundaries, and list ownership), or raw interior on an explicit `@frontmatter.*` path |
| Rename or relevel a heading | `HEADING` | Updates only the selected section's title or H1--H6 level (keeping tree hierarchy valid) and repairs inbound `#fragment` links by default -- following the same link-repair rule as `move`; link rewrites inside a title must not alter its slug |
| Update direct body, preamble, or frontmatter | `BODY` | Edits a section's direct body before its first subsection, a document's preamble (text after frontmatter and before the first heading), or raw interior on `@frontmatter.*` (preserving comments, key order, and delimiters; frontmatter is excluded from link discovery and `FILE_LINK` repair) |
| Rewrite a link destination | `FILE_LINK` | Matches supported local destinations resolving to escaped **workspace-root** virtual file path `old` and rewrites to escaped path `new`, preserving `#fragment`, query strings, link titles, and relative spelling where possible (`repair_links` on `update` applies only to `HEADING`) |

Key update modes:

- **Whole-fragment or substring update:** Supply `old` to replace literal matches, or omit `old` to replace the entire direct body, preamble, heading line (e.g., `"### Setup"`), or frontmatter interior without echoing existing text. Unrelated body edits survive apply and undo. Renaming a heading and updating prose referencing the old title requires two transactions because scopes do not combine. See [S07](./architecture-scenarios.md#s07-rename-a-heading-and-repair-inbound-links), [S23](./architecture-scenarios.md#s23-insert-sections-and-update-a-document-preamble), and [S25](./architecture-scenarios.md#s25-create-update-and-remove-yaml-frontmatter).
- **Workspace-wide find-and-replace:** Pass an explicit `target` list (or CLI piped selection) with `scope="prose"` or `scope="all"` in one transaction. Preview warns if `new` already appears in scope; single-target `Update(context=None)` raises `ConflictError(Reason.MISSING)` on zero matches, while multi-target `Update(context=None)` skips 0-match documents and fails with `MISSING` only if total matches equal `0`. Any single-file conflict rejects the entire group. See [S26](./architecture-scenarios.md#s26-workspace-wide-replacement-cli-pipeline-and-explicit-link-rewrite-mcp).
- **Contextual replacement (CLI-only `--before-context`, `--after-context`, `--unique`):** Supply immediate adjacency context (`--before-context`, `--after-context`, implying a unique match) or `--unique` on `mdrefit prepare update`. Omitting `old` cannot combine with context or `--unique`; passing `old=""` requires non-empty context (rejected on `scope="file_link"`). See [S10](./architecture-scenarios.md#s10-replace-matching-text-inside-a-direct-body) and [S27](./architecture-scenarios.md#s27-contextually-disambiguate-a-match-cli-and-edit-across-a-section-boundary-mcp).
- **All-or-nothing V4A patch (CLI-only `mdrefit prepare patch`):** Apply single- or multi-hunk V4A diffs (`@@` / `@@ <anchor>` headers; standard git `---`/`+++` unified headers are rejected with `InputError(INVALID_OPERATION)`) against one explicit section body (`BODY`) or full post-frontmatter document (`ALL`); rejects `@frontmatter.*` and `--include-ignored`. Stale or ambiguous unanchored hunks reject the whole patch. See [V4A translation](./architecture-contracts.md#update-examples-and-v4a-translation) and [S12](./architecture-scenarios.md#s12-apply-a-two-hunk-v4a-patch-cli-only).
- **Cross-section replacements:** Whole-document `ALL` literal replacements can span a section body into the next heading, applying disjoint ranges together and reparsing to verify structure, frontmatter, and list ownership stay intact. See [S27](./architecture-scenarios.md#s27-contextually-disambiguate-a-match-cli-and-edit-across-a-section-boundary-mcp).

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
