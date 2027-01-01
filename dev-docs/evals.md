# Evaluating mdrefit

Use Atlas to check whether an agent can finish a Markdown task with the shipped skill and tools. Start with offline tests. Use direct Responses trials to compare specific guidance and Codex CLI trials to check behavior in a real agent session. Obtain approval before spending quota or API credits.

## Choose a check

- `just test-evals` tests the harness offline, including real local MCP calls with scripted model turns. It runs in `just check-all`.
- `just eval -k preflight` checks the Codex setup without a model call. Sign in with file-based credential storage first.
- `just eval -k noop` spends Codex quota to check the initial context, CLI version, MCP tools and workspace access. The shell writes and deletes a probe. MCP must read it. The grader validates the JSON report and the unchanged workspace.
- `just eval -k rename` runs one live task. `just eval` runs preflight and all live cases. The [runner](../tests/evals/codex/runner.py) copies only `auth.json` into a temporary Codex home. It retains stock instructions, personality, shell and editing tools so we can observe tool choice. It asks Codex to avoid implementation lookups.
- `just eval-responses --case resources --mode full --repeat 5 --budget 0.20` runs Luna Max directly with local MCP tools. Set `OPENAI_PRO_API_KEY` in the environment. This bypasses Codex discovery, shell access and tool competition. The Codex-only environment probe is excluded.

Both runners use disposable copies of [Atlas](../tests/fixtures/workspace/) under `work/tmp/evals/` and temporary history. For manual reproduction set `MDREFIT_STATE_DIR` to an empty temporary directory **before** starting mdrefit. Copying the workspace alone leaves shared history exposed to schema resets.

## Find the eval code

| What to change | Files in [tests/evals](../tests/evals/) |
| - | - |
| Atlas prompts and expected results | [cases.py](../tests/evals/cases.py) |
| Shared grading and workspace checks | [checks.py](../tests/evals/checks.py) |
| Trace accounting and offline reports | [trace.py](../tests/evals/trace.py) |
| Codex launch, preflight and discovery comparisons | [runner.py](../tests/evals/codex/runner.py), [preflight.py](../tests/evals/codex/preflight.py), [discovery.py](../tests/evals/codex/discovery.py) |
| Workspace and Codex home fixtures | [conftest.py](../tests/evals/conftest.py) |
| Direct API trials and budget | [responses.py](../tests/evals/responses.py) |
| Offline tests of the harness | [test_checks.py](../tests/evals/unit/test_checks.py), [test_trace.py](../tests/evals/unit/test_trace.py), [test_responses.py](../tests/evals/unit/test_responses.py) |

Only offline tests use `test_*.py` filenames. The live Codex recipes name their files explicitly so ordinary pytest discovery stays offline.

## Compare skill discovery in Codex

Run `just eval-discovery` for 18 paid Codex trials. Each of the six [query cases](../tests/evals/cases.py) runs once per condition. Use `just eval-discovery -k frontmatter` for a three-run comparison or `just eval -k frontmatter` for the ordinary single case. Each discovery trial launches `mdrefit mcp --skill` on a fresh Atlas copy. Only the prompt hint changes within each case.

- `local` points to the local `SKILL.md`.
- `resource` asks Codex to read `skill://mdrefit/SKILL.md` through MCP.
- `automatic` is the control. Codex receives the same server instructions and tools without a skill hint in the task.

Inspect `work/evals/discovery/<case>/<condition>/trace.jsonl` for local reads, MCP resource calls, selectors and retries. Compare answers and `stats.json` separately. A correct answer can come from the tool schema alone. The runner suppresses the host skill catalog in every condition, so this measures whether Codex finds and uses the server guidance during a task. Native host activation requires a separate client check.

## What counts as success

The [cases](../tests/evals/cases.py) declare a task, expected operation and answer or file changes. The [graders](../tests/evals/checks.py) compare the entire workspace byte for byte. Omit `changes` to require an unchanged tree. Each replacement must match once. Use `None` on the old or new side for creation or deletion.

| Cases | Evidence |
| - | - |
| `backlinks`, `dependencies` | Exact heading links versus incoming links to a document and its descendants |
| `frontmatter`, `repeated_headings` | Real metadata outside fences and duplicate headings distinguished by parent and slug |
| `resources` | Returned jq runs on four roots and an unseen probe. An existing image with a broken fragment must still match. Missing files, external links and Markdown targets must stay out. |
| `draft_audit` | Complete audit of a saved move with repair disabled and no apply |
| `rename`, `retarget` | Repaired incoming links or a changed closing definition with uses preserved |
| `generated_index` | Applied edit derives links from a query that also works on changed repeated headings |
| `insert`, `merge`, `extract` | Sibling placement, source removal, new files, relative links and whitespace |
| `recovery` | One oversized preview fails as intended. A smaller query recovers the saved ID |
| `pagination` | Consecutive four-item pages through the final cursor and all slugs in order |
| `undo` | Apply, inspect the reverse heading diff and undo the same ID, restoring every file |

Register shared discovery cases in `QUERY_CASES`. The [Responses runner](../tests/evals/responses.py) includes those cases and registers its other supported cases separately. Only editing cases get apply. Undo is exposed for the undo case. Use trace checks when the final answer or tree alone could hide a skipped step.

## Compare runs

Run `just eval-report work/evals/rename` offline for one case. Pass a `trace.jsonl` file or a directory such as `work/evals/responses/` to get one line per trace. Each line shows the case, outcome, total and uncached tokens, tool calls, separate exec wrappers, failed calls, the first failure with its line number and the trace path. A trial can recover from a tool error and pass. A question mark means usage was unavailable.

Codex and discovery runs save the pytest case grade in `stats.json` after the case finishes all its checks. An empty `error` means `PASS`. A failed case saves a short diagnostic. Older or interrupted runs with a clean process exit and no grade appear as `ungraded`.

Keep the model, effort, prompts, MCP schemas, cases and repetition counts fixed. Compare `--mode none main full` for no skill, inline `SKILL.md` and optional reference reads respectively. Pair `full` with `omit-resources` or `omit-frontmatter` on the corresponding case to remove only its worked example.

The Responses budget applies per invocation. The runner reserves $0.05 per request in flight and uses returned usage and [Luna pricing](https://developers.openai.com/api/docs/models/gpt-6-luna) to estimate spend. Verify rates before running. Include failed trials. A failed grade produces a nonzero suite exit.

Codex times out after 120 seconds. Check recorded actions and outer exec calls separately against the 15-call limit. Built-in file changes fail grading. Inspect shell commands for direct writes. The default allowance of 30,000 uncached input plus output tokens is twice a fixed noop measurement rounded up to 15,000. Investigate outliers before increasing a case limit.

Inspect the prompt, answer, `trace.jsonl`, `stats.json` and Codex stderr under `work/evals/<case>/` or `work/evals/responses/<case>/<mode>/<repeat>/`. Reruns overwrite matching files. Save a baseline first and summarize experiments in `work/evals/log.md`. Compare pass counts, failed calls, retries, reference reads, total and uncached tokens and estimated cost. Separate intentional recovery errors from avoidable retries. A reference read alone cannot establish that the example helped.

## NVIDIA SkillEvaluator

Run these optional commands with a separately installed `skillevaluator`. Reports go under `work/evals/nvidia/`. The Responses budget does not cover NVIDIA commands.

For OpenAI, the Tier 2 and Tier 3 recipes use `OPENAI_API_KEY` if set and fall back to `OPENAI_PRO_API_KEY`. With just one provider configured, run `just nvidia-tier2` directly. If several providers are configured, set `SKILL_EVAL_LLM_PROVIDER` and `SKILL_EVAL_EMBEDDING_PROVIDER` explicitly.

To keep settings in the ignored `.env` file, run `just --dotenv-path .env nvidia-tier2` or `just --dotenv-path .env nvidia-tier3`. You can put only provider choices there if your key is already in the shell.

- `just nvidia-tier1` runs static checks with model checks off. Install Gitleaks and check that `gitleaks version` works in the same shell. After a WinGet install, reopen the shell if needed. Check `overall_status` and `incomplete_scans` in `skillevaluator-tier1.json` before comparing quality scores. A missing scanner can leave a report incomplete even with zero errors.
- `just nvidia-tier2` checks for duplication. It needs the Tier 2 extras and can charge for both embeddings and model judgments on similar passages.
- `just nvidia-tier3` compares live agents using NVIDIA's dataset workflow. It needs the Tier 3 extras, a sandbox and provider access. Model and sandbox charges can apply.
