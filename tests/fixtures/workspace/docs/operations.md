---
status: reviewed
owners:
  - documentation
  - operations
---

# Operations

Review the [checklist](reference/checklist.md) before a release.

## Prepare a review

1. Identify the notes that changed.
2. Read each note in context.
3. Follow links to moved or renamed files.
4. Record outstanding questions in the review.

## Triage

| Observation | Action |
| --- | --- |
| Missing target | Restore it or update the link |
| Unclear title | Rename it to describe the content |
| Duplicate detail | Keep one source and link to it |

The [sample review](../notes/review.txt) shows a concise handoff.

> Stop the review if the source of a decision cannot be found; ask its owner for context.

## Review handoff

Record the scope of the review and the checks completed. A reader should be able to tell which pages still need attention.

- List each unresolved question separately.
- Name an owner when one is known.
- Give the next action rather than only describing the problem.

## Routine maintenance

During a normal update, compare the affected page with its index entry. Check headings referenced by other pages before renaming them.

When a page is retired, explain where its readers should go next. The [archive](archive/old-guide.md) contains an example.

Keep the handoff short enough to scan, but retain the evidence needed to continue the work.

## Move a guide

The April review moved a guide one directory deeper. Readers could still open it from the index, but the inventory link inside the guide pointed to a missing file.

### Before

- [x] Record the [current guide](guide.md) and its incoming links.
  - [x] Find links in the [release notes](../releases/v1.md).
  - [x] Check the [first tutorial](tutorials/first-note.md).
- [ ] Save the inventory entry for comparison.

### After

Open the moved page and follow its [inventory link][inventory]. The example below shows how the destination changes when the guide moves into the archive. Keep both examples intact during a rename.

```md
## Inventory

Before the move: [Sample](../notes/inventory.txt)
After the move: [Sample](../../notes/inventory.txt)
```

> **Review note**
>
> A working inbound link proves the guide exists. It says nothing about the links inside it.

## Split a checklist

The next review separated release tasks from routine checks. The two pages share a heading name, so record the parent heading as well.

### Before

Use the [release checklist](reference/checklist.md) to identify the steps that need an owner. Leave general instructions in [Routine maintenance](#routine-maintenance).

### After

Compare the handoff with the [review record](../notes/review.txt). Record missing evidence separately from unfinished work.

| Review path | Expected result | Owner |
| --- | --- | --- |
| Index -> checklist | Opens the release steps | Editor |
| Guide -> inventory | Opens the plain text sample | Reviewer |
| Example -> literal `[Sample](path)` | Remains unchanged | Author |

[inventory]: ../notes/inventory.txt
