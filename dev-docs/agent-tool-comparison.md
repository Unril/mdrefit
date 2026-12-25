# Markdown editing and refactoring tools

> **Note:** Archived pre-release background notes retained for historical comparison, not active product guidance.

**Scope** Source and documentation comparison for the `mdrefit` release plan. "Original Markdown MCP" refers to an earlier internal prototype (not a separate public package).

Moving a file changes the base directory for its relative links. Moving a section can also change heading anchors and where its links resolve. Test these operations separately.

## Editing and refactoring

| Project | Interface and addressing | Section operations | Link maintenance | Best reason to choose it |
| - | - | - | - | - |
| **Original Markdown MCP** _(internal prototype)_ | Four MCP tools. Heading, ancestry, line pin, or both. | Insert, update, delete, move, and copy subtrees, including across files. | File and folder renames rewrite supported incoming references and rebase relative links and images in moved files. Skips fenced examples and inline code. | Refactor documentation across files with a preview and guarded apply. |
| [md-splice 0.6.1](https://github.com/ngirard/md-splice/blob/2d41f75d3db1a4be3ff623a92285256601f989cf/README.md) | Rust CLI and library with [Python bindings](https://github.com/ngirard/md-splice/releases/tag/v0.6.1). Select headings, paragraphs, or list items by text, regex, ordinal, scope, or range. | Read, insert, replace, or delete blocks and sections within one document. Supports ordered batches and YAML/TOML front matter edits. | Rewrite Obsidian wikilinks in the selected document. Workspace-wide link repair: Unverified. | Make precise block edits within a single file. |
| [Patchloom](https://github.com/patchloom/patchloom) · [move-section](https://github.com/patchloom/patchloom/blob/main/CHANGELOG.md) | CLI and MCP. Addresses headings and other Markdown structures. | Includes cross-file section moves, table rows, and bullet updates. | Equivalent two-way folder link repair: Unverified. | Batch operations across Markdown files. |
| [ptdgrp/obsidian-vault-mcp](https://github.com/ptdgrp/obsidian-vault-mcp/blob/main/docs/tools.md) | MCP and CLI; headings, block IDs, Markdown frontmatter. Some tools also work outside a vault. | Append, replace, delete, rename; supports unified patches. | Renames update uniquely resolved Obsidian wikilinks to notes and headings. | Obsidian semantics, link validation and undo history. |
| [markdown-vault-mcp](https://pvliesdonk.github.io/markdown-vault-mcp/latest/reference/tools/writer/) | MCP; exact text or line ranges, plus vault search and Git. | Text and range edits; no dedicated subtree move verified. | Optional incoming link updates for note renames; folder moves rewrite links into the folder and report failures. | A searchable, Git-backed knowledge base with multiple writers. |
| [OpenMarkdown](https://openmarkdown.dev/docs/reference/mcp-tools/) | MCP connected to editor; heading path or occurrence, exact text. | Append, prepend, replace body including children. Up to 50 edits per note. | File-tree refactoring: Unverified. | Work against the user's live unsaved buffer. |
| [Quantalogic 0.2.0](https://pypi.org/project/quantalogic-markdown-mcp/0.2.0/) | MCP; section IDs in a loaded document. | Reorder, update, insert or delete sections within a document. | Cross-document repair: Unverified. | An in-memory document editing session. |
| [markdown-toolkit](https://github.com/rogerlew/markdown-toolkit) | CLI; heading patterns. | Replace, delete, insert, append, prepend; guard duplicate matches. | Two-way folder repair: Unverified. | Scriptable heading edits without an MCP host. |
| [markdown-patch](https://github.com/coddingtonbear/markdown-patch) | Library and CLI; heading paths, blocks, frontmatter. | Nested edits with relative heading levels adjusted on insertion. | Workspace-wide repair: Unverified. | Place a subtree at the right depth without manually rewriting its headings. |
| [markymark](https://github.com/sethyanow/markymark) | Language server with MCP. | Symbol navigation, diagnostics, heading rename. | Heading-reference updates. | Interactive refactoring and diagnostics via MCP. |
| [VS Code Markdown](https://github.com/microsoft/vscode-docs/blob/main/docs/languages/markdown.md) | Editor commands. | Symbol navigation, diagnostics, heading rename. | Heading-reference updates and link updates on file moves. | Interactive refactoring and diagnostics inside VS Code. |

## Preview, concurrency, and recovery

| Tool | Preview and apply | Concurrent edits | Recovery |
| - | - | - | - |
| **Original Markdown MCP** | Preview returns an edit ID for apply and retry. | Apply and undo check tracked paths for drift. A new preview overlapping those paths expires the ID. | Atomic per file. An interrupted section move can leave a duplicate. An interrupted file or folder rename can require manual recovery. Undo lasts until an overlapping preview or server restart. |
| [md-splice 0.6.1](https://github.com/ngirard/md-splice/blob/2d41f75d3db1a4be3ff623a92285256601f989cf/md-splice/src/app.rs#L157-L217) | Runs an ordered batch in memory. `--dry-run` shows the rendered result and `--diff` shows a unified diff. | Drift check between preview and write: Unverified. | A successful batch can atomically replace one file. Undo: Unverified. |
| [Patchloom](https://github.com/patchloom/patchloom) | Dry run, apply and multi-operation plans. | Stale detection is documented for patch application. | Backup undo. Strict transactions can revert files when validation fails. |
| [ptdgrp](https://github.com/ptdgrp/obsidian-vault-mcp) · [contracts](https://github.com/ptdgrp/obsidian-vault-mcp/blob/main/docs/tools.md) | Several writes preview by default; apply by changing the dry-run flag. | Checks references and validates undo/redo conflicts. | Up to 100 operations in process memory with a size budget. Rolls back in-process multi-file failures; no crash journal. |
| [markdown-vault-mcp](https://github.com/pvliesdonk/markdown-vault-mcp) | Workspace text replacement uses a preview plan. | ETags on supported operations; [rules vary by tool](https://pvliesdonk.github.io/markdown-vault-mcp/latest/reference/tools/writer/). | Optional Git history and previous revisions. |
| [OpenMarkdown](https://openmarkdown.dev/docs/reference/mcp-tools/) | Applies one batch to a single note, all or nothing. | Section body replacement requires a base hash. Exact-match edits can tolerate unrelated changes. | One editor change when open; no cross-file transaction claimed. |
| [Quantalogic 0.2.0](https://pypi.org/project/quantalogic-markdown-mcp/0.2.0/) | Document operations. | Equivalent persisted preview ID: Unverified. | Undo last document operation. |
| [markdown-toolkit](https://github.com/rogerlew/markdown-toolkit) | Optional CLI diff. | Equivalent persisted preview ID: Unverified. | Optional file backups. |

## Implications for mdrefit

- **Preserve the original engine's byte-slice fidelity.** The redesigned `VfsDraft`/`Transaction` engine preserves hand-wrapped paragraphs, CRLF, and BOM bytes just as the original round-trip tests check, whereas `md-splice`'s rendering tests expect hand-wrapped paragraphs to reflow. [md-splice rendering tests](https://github.com/ngirard/md-splice/blob/2d41f75d3db1a4be3ff623a92285256601f989cf/md-splice-lib/tests/api.rs#L119)
- **Show the file and folder repair the original MCP supports.** Move a folder one level deeper. Verify an outside link into it, a link from inside it to a sibling folder, an image, a reference-style definition, and an identical-looking example inside a code fence. Make a conflicting or unreviewed-link edit to a tracked file after preview and confirm apply rejects it (while unrelated edits elsewhere in the file survive). Preview again, apply twice with the same ID, then undo and compare the bytes with the second preview's baseline.
- **Demonstrate default-on section link repair.** Structural, heading, insert, copy, and file-move edits default to `repair_links=True` (opt out with `repair_links=False` in MCP or `--no-repair-links` in the CLI). Show both rebasing inside moved sections and updating incoming heading links in a runnable example. [mdrefit use cases](./use-cases.md)
