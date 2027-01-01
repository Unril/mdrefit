---
title: Advanced Workflows
description: Review and undo a rename, catch broken links before applying a move, and refresh a generated contents section.
---

Start each workflow in a fresh, disposable copy of [Project Atlas](/mdrefit/guides/getting-started/#example-workspace). Run its steps in order in the same workspace. Multiline commands use POSIX shell syntax.

Run each workflow separately. `-1` selects the latest edit. Stop if `prepare` fails or returns `noop`, since an older edit may still be available. If you prepare another edit, use the original ID instead of `-1`. The examples use `a1b2c3d4` for illustration and show stdout and stderr separately. Commands exit with code 0 unless stated otherwise.

## Rename a file and heading

<!-- {example.rename} -->

## Catch broken links before applying

<!-- {example.audit} -->

## Create and refresh a contents section

In `docs/setup.md`, the Setup heading has two subsections, Requirements and Install. The example adds Contents ahead of both.

<!-- {example.contents} -->
