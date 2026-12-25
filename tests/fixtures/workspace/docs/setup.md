# Setup

Prepare Project Atlas for local work.

## Requirements

- Python 3.15 or later
- A working checkout

The checkout should contain the documentation tree and the example notes. Run commands from its root so relative paths resolve consistently.

Check the environment before continuing:

```sh
python --version
```

If the command is unavailable, install Python using your usual package manager. The [environment sample](../notes/environment.txt) records the values used in this example workspace.

| Item | Expected |
| --- | --- |
| Interpreter | Python 3.15 or later |
| Directory | Project checkout |
| Network | Available for the initial sync |

> The examples describe a local workspace; no shared service is required.

## Install

Run the installation command from the repository root.

```sh
uv sync
```
