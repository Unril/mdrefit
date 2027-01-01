---
title: mdrefit
head:
  - tag: title
    content: Refactor Markdown with the CLI or MCP | mdrefit
description: Move sections, split Markdown files and repair local links. Preview, apply and undo edits with the CLI or MCP server.
tableOfContents: false
hero:
  tagline: Query Markdown headings and links with jq. Move sections or files, preview link repairs, and apply or undo changes from the CLI or MCP.
  image:
    file: ../../assets/logo.svg
    alt: mdrefit logo
  actions:
    - text: Get started
      link: /mdrefit/guides/getting-started/
      icon: right-arrow
    - text: Set up MCP
      link: /mdrefit/guides/mcp-setup/
      variant: secondary
---

## Common queries

Run `mdrefit query` in your project to list its top-level entries. These examples use [Project Atlas](/mdrefit/guides/getting-started/#example-workspace). Substitute your own paths or [learn how to adapt the filters](/mdrefit/guides/querying-with-jq/#how-to-read-a-query).

<!-- {example.list-sections} -->

<!-- {example.incoming-pages} -->

## Preview a rename

<!-- {example.rename-file} -->

The preview shows the move and two automatic link repairs marked `derived`. Your files stay unchanged until you apply the edit.

[Try the full edit and undo workflow](/mdrefit/guides/getting-started/#preview-apply-and-undo-an-edit) or [review an agent’s edit in your terminal](/mdrefit/guides/mcp-setup/#review-an-agents-edit-in-the-cli).

## What mdrefit supports (and leaves alone)

| Area | Behavior |
| - | - |
| [Markdown paths](/mdrefit/concepts/virtual-paths/) | Address files, headings (H1-H6), YAML or TOML frontmatter and closing reference definitions. |
| [Queries](/mdrefit/guides/querying-with-jq/) | Use jq to filter [fields](/mdrefit/reference/query-fields/) such as heading levels, incoming links and preview diffs. |
| [Formatting](/mdrefit/concepts/safety-and-transactions/#formatting-fidelity-and-link-repair-guarantees) | Preserve untouched text, fenced code, indentation, the UTF-8 BOM and uniform line endings. |
| [Link repair](/mdrefit/guides/cli-workflows/#rename-a-file-or-directory) | Update local links, images and reference definitions, including heading anchors. Leave web URLs, `[[wikilinks]]` and site paths such as `/docs/...` alone. |
| [Safety limits](/mdrefit/concepts/safety-and-transactions/#size-limits) | Respect `.gitignore` during scans. Reads can follow links outside the workspace. Writes stay inside it. Allow about 5 MiB per file and 20 MiB of undo data per edit. |
