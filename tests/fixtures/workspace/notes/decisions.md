# Decisions

Use relative links so the [index](../docs/index.md) travels with the notes.

## Context

Atlas is intended to be readable as a local collection. Its pages may be copied together into another directory.

## Decision

Use relative paths for links between files. Group pages by reader task and keep a short introduction on each page.

## Consequences

- The collection can move as a unit.
- Moving one page requires checking inbound links.
- References to fragments require stable headings.

The [review checklist](../docs/reference/checklist.md) captures those checks.

## Alternatives considered

Absolute paths would depend on the location of one checkout. A flat directory would be easy to start but harder to browse as the collection grows.

## Applying the decision

1. Place a new page near related material.
2. Add a descriptive link from an index.
3. Check paths from the containing files.
4. Record any unresolved question for review.

## Revisit when

Reconsider the layout if readers repeatedly cannot find pages or if a new publishing system imposes a different navigation model.

The [old guide](../docs/archive/old-guide.md) records the earlier layout.
