# mdrefit jq reference

Use `mdrefit query ROOT -s 'EXPR'` or MCP `query(root=..., select=...)`. A path selects a node. A bare ID selects a review. `ID/path` reads the draft, `ID/.` its workspace. Use `-1` for the latest edit and `./abc` to force a live path.

Use `keys` for names or `describe` for types. Whole records show only the summary fields below. Select other fields by name, such as `.title`. Missing keys read as `null`.

With CLI access, use `mdrefit help jq .backlinks` or `mdrefit help jq toc` for details and examples. With MCP alone, use the field groups and helpers below and the [link queries](links.md), [frontmatter](frontmatter.md) and [generation](generation.md) references.

- Node → `path`, `kind`
- Code Block → `path`, `lang`, `line`, `end_line`
- Edit → `edit_id`, `status`, `mode`, `warnings`
- Change → `path`, `action`, `old_path` for moves

Emit records separately for paging. Use `[EXPR]` to collect a stream into one array result.

## Common queries

Start at the workspace or a directory.

Filter with `select(...)` before collecting. `unique` and `group_by(...)` take arrays. Use `[]` to emit individual results again.

What is directly under this directory? `.children[]`

Which files are in the subtree? `traverse_fs | files | .path`

Where are the headings? `traverse | sections | {path, level, slug, line}`

Which sibling headings repeat? `traverse | sections | select(.occurrence != null) | .path`

## Helpers

- `describe` Nodes, edits and changes return their summary plus `fields`, a map of available names to declared types. Other objects return a type map, arrays return `{type, length}` and scalars return a type name.
- `traverse_fs` Emit the input and descend through directories in child order. Stop at files and documents without reading their contents.
- `traverse_fs($depth)` Limit filesystem traversal to `$depth` steps from the input. Depth zero emits only the input.
- `traverse` Emit the input and every descendant in child order, including headings and metadata blocks. Use `traverse_fs` to stop at files.
- `traverse($depth)` Start at depth zero and stop after `$depth` parent-child steps. Each directory, document or heading adds one step, even across skipped heading levels.
- `tree` Print the input and its descendants as an outline. Section labels use canonical path segments with heading markers, escapes and occurrence indexes in every format. Skip metadata blocks.
- `tree($depth)` Limit the outline to `$depth` steps from the selected root. `tree(0)` prints the root alone. `tree(1)` adds its immediate children.
- `files` Keep `file` and `document` nodes.
- `documents` Keep Markdown documents. Only the `.md` extension counts, case-insensitively. Other files have `.kind == "file"`.
- `sections` Keep heading sections. `traverse | sections` includes the input if it is a section.

## Nodes

- **All nodes** `.path` `.kind` `.name` `.parent` `.depth_fs` `.depth_h` `.depth` `.children` `.backlinks` `.audit`
- **document, frontmatter, references, section** `.document` `.line` `.end_line` `.body_start` `.body_end` `.content` `.body` `.links` `.resolved_links`
- **document, file, frontmatter, references, section** `.raw`
- **document, file** `.stem` `.suffix` `.n_bytes` `.n_chars` `.n_lines` `.bom` `.newline` `.final_newline`
- **document, section** `.heading_style` `.code_blocks`
- **section** `.title` `.level` `.occurrence` `.slug`
- **document, frontmatter** `.frontmatter`
- **document** `.all_code_blocks`

`.kind` is `directory`, `document`, `file` (non-Markdown), `section`, `frontmatter` or `references`. Use `.path` as returned. `.parent` is a path, absent at the workspace root. `.document` is the owning file path.

`.depth` = `.depth_fs` + `.depth_h`. Siblings with the same level and title get a one-based `.occurrence` in paths and distinct slugs in links. Unique headings omit `.occurrence`.

`.raw` preserves line endings and, for whole files, the BOM. `.content` includes descendants. `.body` is the document preamble, direct section text or block interior. Both use LF without BOM. To locate original body lines in the file, use `.body_start` through `.body_end` (one-based, inclusive, null or absent if empty). `.newline` is `lf`, `crlf`, `cr`, `mixed` or null for no breaks.

- **Code Block** `.path` `.lang` `.line` `.end_line` `.info` `.code` `.body` `.frontmatter`

Use `.all_code_blocks[]` once per document or `.code_blocks[]` for direct ownership. Select `.code` to include YAML or `.body` to skip recognized frontmatter. For example, `first(.all_code_blocks[] | select(.lang == "mermaid") | .code)` exports the first diagram with `-F raw`.

## Edit reviews

- **Edit** `.edit_id` `.status` `.mode` `.warnings` `.operations` `.stats` `.changes` `.diff` `.trimmed`

A bare ID previews apply for pending or undone edits and undo for committed edits. `.operations` always lists forward steps. Use `.trimmed` for excerpts and `.diff` for full text changes. Only CLI `-F patch` checks that the entire edit can be exported.

- **Stats** `.modified` `.added` `.deleted` `.moved`

`.stats` counts files in the review direction. Empty directories do not count.

- **Change** `.path` `.old_path` `.action` `.derived` `.added` `.removed` `.operations` `.before` `.after` `.diff` `.trimmed`

Each `.changes[]` entry covers one file or empty directory (trailing `/`). Paths can repeat. `.old_path` appears on moves. `.derived` means entirely automatic. Check `.operations[]` for individual effects including repairs, in review order. Counts are lines before clipping. `.before` and `.after` are text or null for absent sides, binary files and directories.
