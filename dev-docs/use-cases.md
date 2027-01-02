# Markdown refactoring use cases

Authors and AI assistants use mdrefit to reorganize Markdown, keep links working and protect unrelated edits. See [generated CLI help](../docs/src/content/docs/reference/cli.md) for available commands.

## User stories

### Find and assess content

- **Check the project.** I work in several repositories. Before my assistant edits a guide, I want to confirm which project it has open and switch if needed.
- **Plan a rewrite.** I want to compare the setup sections across our guides, read just those sections and see which pages link to each one.
- **Check file conventions.** I want to find unusually long pages, mixed line endings, missing final line breaks and UTF-8 byte order marks before editing a collection.
- **Collect links.** I want to list the destinations an author wrote without opening every target. When I check those links, show me where they lead and which ones fail.
- **Collect related material.** I want to find every FAQ section across the guides and move the ones I select into a single page without copying each one by hand.
- **Audit a release.** I want our automated checks to tell me which links and images are broken and which files went unchecked. A partial scan should be easy to spot.

### Organize pages and sections

- **Split a guide.** I want to turn two sections into separate pages, keeping their subsections, images and links to each other intact.
- **Keep my outline.** When I collect sections in a file, keep their heading levels, including gaps. Let me choose a title. When I name a parent or sibling, fit the incoming sections there without reformatting the rest of the page.
- **Improve the reading order.** I want to insert prerequisites before installation and move troubleshooting to the end without rewriting either section.
- **Reuse material.** I want to copy a troubleshooting checklist into another guide. Its screenshots should still load, and readers following old links should reach the original.
- **Build a handbook.** I want to combine several pages in order, see what happens to their metadata and keep links to identically named sections pointing to the right place.
- **Combine two pages.** I want to move a draft into an existing guide, keep the guide's text first and append the draft. Merge their frontmatter and show me which settings the draft will replace. If I only want the text, let me remove the draft's settings in the same edit. If any step fails, keep both pages intact.
- **Move a folder.** I want to move tutorials and their assets under a new parent. Links into the tutorials and links back out to shared guides should still work.
- **Archive and replace.** I want to move a page or folder to an archive and start a replacement at its old path in one edit. Undo should restore the original.
- **Retire old instructions.** Before removing a section, I want to see which pages would link to a missing heading or accidentally send readers to a different one.
- **Keep shared references.** When I replace or move the last section, keep the page's closing link definitions available to earlier sections. Let me transfer those definitions separately and warn me about references left behind.
- **Maintain navigation.** I want to add a contents list, refresh it after reorganizing sections in the same edit and generate an index with links relative to its new home.

### Make precise edits

- **Rename a heading.** I want to rename "Setup" to "Installation" and update links to that heading without changing every mention of "Setup" in the text.
- **Update terminology.** I want to rename a product in selected pages or sections while leaving other sections, code samples and URLs alone. I want to review all replacements together.
- **Edit a section like a file.** I want my coding assistant to read one section and patch two passages in it without rewriting the surrounding guide. I want to review both changes together.
- **Publish a draft.** I want to find pages marked as drafts and change the publication status of one page without disturbing its other metadata, comments or body.
- **Fix one example.** The same command appears in several places. I want to change only the one under Windows, even if an earlier edit shifted the line numbers.

### Review and recover

- **Review an assistant's work.** I want to inspect the proposed changes and automatic link repairs in my terminal. If a new link needs repair after my review, I want a fresh preview before any files change.
- **Spot surprises quickly.** Before I apply an edit, highlight unexpected deletions, merges, heading shifts and repairs. After apply or undo, confirm the outcome in one line and report any warnings separately.
- **Test a proposed move.** I want to read the page at its new location and check links from pages the move leaves untouched, all before I apply it.
- **Undo one change.** I want to undo a wording change while keeping a later correction in the same paragraph. If the two changes can no longer be distinguished, tell me why undo stopped.
- **Resume after an interruption.** I lost the response to an undo request. I want to check the same edit after restarting, retry safely and reapply it if I undid it by mistake.
- **Check an incomplete move.** A move stopped halfway through. I want to know which files to inspect so I can check that the section appears exactly once before continuing.

## Functional requirements

### Find and select content

- Choose and verify one workspace per edit.
- Read a file or section directly, or query one object and choose exactly which descendants to visit. Find links to one specific target and include its descendants only on request.
- Browse folders, files, headings and frontmatter. Distinguish repeated headings without relying on line numbers.
- Search text and metadata, compare sections across files and read selected excerpts. Report a failure when required content cannot be read. Link audits should continue and identify unchecked files.
- Select a group of targets from search results for one review.

### Change content and structure

- Move, copy, rename and remove files, folders and sections. Reorder sections, insert new material and split or merge documents.
- Add, edit, move, copy or remove YAML and TOML frontmatter without disturbing the document body.
- Edit closing reference definitions independently. Keep their order and spelling, skip equivalent incoming definitions and reject conflicting ones. Warn when edits leave unresolved uses.
- Generate Markdown from the current draft. Keep a single result verbatim, allow intentional clearing and protect existing text when a filter matches nothing. Require another review if the generated content changes before publication.
- When combining pages, retain destination-only keys and show which incoming values replace existing ones. Restore overwritten values and consumed pages on undo.
- Combine changes in order under one ID. Naming several paths must give the same result as repeating the operation for each path in order. If any step fails during preparation, leave the workspace and history untouched.
- Tell me which steps were already satisfied, such as removing an absent file. Continue with the remaining changes. If nothing needed changing, leave history untouched.
- Edit headings, introductions, section bodies or link destinations. Limit replacements to prose or include code. Support contextual edits in the CLI and targeted patches through MCP.
- Repair local links by default when paths or headings change. Adjust relative links in moved or copied content. Allow users to disable repairs. Warn about dangling links and prevent silent changes to link targets.

### Review and reverse edits

- Show whether a review will apply or reverse an edit. Identify renames, merges, removals, heading shifts and automatic repairs. Label automatic truncation and keep whole-edit totals available regardless of selection.
- Let users inspect totals, one file, a short excerpt or the full diff. Show the edges of long changes, clip long lines and label omissions in excerpts and refuse incomplete patch exports.
- Browse the proposed workspace just like the live project. Include unchanged pages in link audits. After applying an edit, keep the resulting pages visible and label the changes that undo would make.
- Keep each review independent. Filtering changes only the display. Prepare revisions separately. Apply and undo always cover the whole edit.
- Share history across CLI and MCP. Select an edit by ID, unique prefix or position. Keep entries in creation order across apply and undo.
- Undo a pending edit without changing files. Allow independent undo when the affected content, ownership and placement can be verified. Otherwise explain the conflict. Preview and reapply a retained edit under its original ID.
- Let users retry with the full ID of a retained edit without duplicating changes or undoing another edit. Positions can shift when edits enter or leave history. Require a new review if targets, matches or necessary repairs change.

## Non-functional requirements

- **Fidelity.** Preserve unrelated text, formatting, line endings, encoding markers and asset bytes. Reject changes that would corrupt document structure.
- **Shared sources.** Inspect or copy a shared guide, section or folder without moving it into the project first. Read direct paths and links, even outside the workspace.
- **Safety.** Respect ignore rules. Keep writes inside the workspace and refuse writes through symlinks or junctions. Check the entire group before writing. Preserve independent edits even in the same file.
- **Failure handling.** Other readers may see a multi-file edit in progress. On failure or cancellation, restore what is safe to restore. If the outcome is uncertain, block retries of that edit and [identify what to inspect](../docs/src/content/docs/concepts/safety-and-transactions.md#incomplete-edits).
- **Resource use.** Keep inspection read-only and avoid unnecessary scans. Page large results and limit history growth. Keep history outside the project and let users clear it without changing their files.
- **Usability.** Suggest alternatives for ambiguous targets. Give automation structured results that distinguish success, conflict and incomplete work.

See [worked scenarios](./architecture-scenarios.md) for examples, [CLI and MCP design](./cli-mcp-design.md) for interface choices and [architecture contracts](./architecture-contracts.md) for exact rules.
