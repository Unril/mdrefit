# Security Policy

## Supported versions

`mdrefit` is currently in pre-release development (ahead of `0.1.0`). Security fixes are applied to the `main` branch.

## Reporting a vulnerability

Report suspected vulnerabilities privately through [GitHub Private Vulnerability Reporting](https://github.com/Unril/mdrefit/security/advisories/new) instead of opening a public issue.

Include a minimal reproduction, affected version or commit, OS, and Python version.

## Scope and operating model

`mdrefit` is designed primarily for a single user operating on trusted local Markdown workspaces:

- All file operations are constrained to the configured workspace root, and symlinks/junctions are refused during file edits (read-only `query` reports them as skipped).
- Runtime transaction state and OS kernel locks live under `~/.mdrefit/` (overridable via `MDREFIT_STATE_DIR`), not inside user workspaces.
- `purejq` and `ruamel.yaml` run in-process without sandboxing under the trusted local workspace assumption.

Do not pass untrusted remote directories or adversarial YAML/jq inputs without external isolation.
