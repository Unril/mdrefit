# Security Policy

## Supported versions

`mdrefit` is currently in pre-release development (ahead of `0.1.0`). Security fixes are applied to the `main` branch.

## Reporting a vulnerability

Report suspected vulnerabilities privately through [GitHub Private Vulnerability Reporting](https://github.com/Unril/mdrefit/security/advisories/new) instead of opening a public issue.

Include a minimal reproduction, affected version or commit, OS, and Python version.

## Scope and operating model

`mdrefit` is designed primarily for a single user operating on trusted local Markdown workspaces:

- Write targets and move sources are constrained to the configured workspace root, and symlinks/junctions are refused during edits (including link repairs and undo). Read-only `query`, link audits, generated content, and `copy` sources can read any path readable by the user and follow readable symlinks/junctions. Check `.audit.skipped` for incomplete coverage, including unreadable or oversized files, invalid UTF-8 and directory cycles.
- Runtime transaction state and OS kernel locks live under `~/.mdrefit/` (overridable via `MDREFIT_STATE_DIR`), not inside user workspaces.
- `purejq` and `ruamel.yaml` run in-process without sandboxing under the trusted local workspace assumption.

Do not pass untrusted remote directories or adversarial YAML/jq inputs without external isolation.
